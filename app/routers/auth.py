import os
import re
import logging
import hashlib
from typing import Optional

from fastapi import APIRouter, Form, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse

from supabase import Client, create_client

from app.config import SUPABASE_KEY, SUPABASE_URL, templates
from app.database import supabase, supabase_admin
from app.routers.permissions import can_access, is_admin_role


def _get_auth_client() -> Client:
    """Tạo Supabase Auth client riêng cho mỗi lần login/refresh/logout để tránh xung đột session giữa các thread."""
    return create_client(SUPABASE_URL, SUPABASE_KEY)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin",
    tags=["Authentication"],
)

# Mã định danh riêng cho App Thư viện
APP_CODE = "LIBRARY"

ENV = os.getenv("ENV", "development").lower()
IS_PRODUCTION = ENV == "production" or bool(os.getenv("RENDER"))

SESSION_COOKIE_NAME = "admin_session"
REFRESH_COOKIE_NAME = "admin_refresh"
SESSION_MAX_AGE = 60 * 60 * 24 * 7

class AdminUnauthenticatedException(Exception):
    pass


# =========================================================
# SESSION TRACKING HELPERS
# =========================================================

def _hash_token(token: str) -> str:
    """Băm token để lưu trữ và tra cứu an toàn trong DB."""
    return hashlib.sha256(token.encode()).hexdigest()


def register_user_session(auth_id: str, access_token: str, request: Request) -> bool:
    """Ghi nhận phiên làm việc mới cho APP_CODE hiện tại. Trả về False nếu lỗi DB."""
    try:
        token_hash = _hash_token(access_token)
        user_agent = request.headers.get("user-agent", "Unknown")[:255]
        forwarded = request.headers.get("x-forwarded-for", "")
        client_ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "Unknown")

        supabase_admin.table("user_sessions").insert({
            "user_id": auth_id,
            "auth_id": auth_id,
            "access_token_hash": token_hash,
            "user_agent": user_agent,
            "ip_address": client_ip[:64],
            "app_code": APP_CODE,
        }).execute()
        return True
    except Exception as exc:
        logger.error(f"❌ Lỗi ghi nhận user session: {exc}")
        return False


def revoke_app_sessions(auth_id: str, exclude_token_hash: Optional[str] = None):
    """Xóa tất cả phiên cũ của tài khoản thuộc riêng APP_CODE này (Giữ nguyên các app_code khác)."""
    try:
        query = (
            supabase_admin.table("user_sessions")
            .delete()
            .eq("app_code", APP_CODE)
            .or_(f"user_id.eq.{auth_id},auth_id.eq.{auth_id}")
        )
        if exclude_token_hash:
            query = query.neq("access_token_hash", exclude_token_hash)
        query.execute()
    except Exception as exc:
        logger.error(f"❌ Lỗi xoá session cũ của app {APP_CODE}: {exc}")


def revoke_current_session(access_token: str):
    """Xóa session cụ thể khi user bấm Logout."""
    try:
        token_hash = _hash_token(access_token)
        supabase_admin.table("user_sessions").delete().eq("app_code", APP_CODE).eq("access_token_hash", token_hash).execute()
    except Exception as exc:
        logger.error(f"❌ Lỗi xoá session hiện tại: {exc}")


# =========================================================
# COOKIE HELPERS
# =========================================================

def set_auth_cookies(response: Response, access_token: str, refresh_token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=access_token,
        httponly=True,
        secure=IS_PRODUCTION,
        samesite="lax",
        path="/",
        max_age=SESSION_MAX_AGE,
    )
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=refresh_token,
        httponly=True,
        secure=IS_PRODUCTION,
        samesite="lax",
        path="/",
        max_age=SESSION_MAX_AGE,
    )


def clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=IS_PRODUCTION,
        samesite="lax",
    )
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=IS_PRODUCTION,
        samesite="lax",
    )


def render_login_error(
    request: Request,
    message: str = "Số điện thoại, tên đăng nhập hoặc mật khẩu không chính xác.",
    status_code: int = status.HTTP_400_BAD_REQUEST,
):
    return templates.TemplateResponse(
        "admin_login.html",
        {
            "request": request,
            "error": message,
        },
        status_code=status_code,
    )


def get_admin_profile(auth_id: str) -> Optional[dict]:
    try:
        result = (
            supabase_admin
            .table("quan_tri_vien")
            .select("id, auth_id, username, email, ho_ten, role, department")
            .eq("auth_id", auth_id)
            .limit(1)
            .execute()
        )
        if not result.data:
            return None
        profile = result.data[0]
        profile["role"] = str(profile.get("role") or "user").strip().lower()
        profile["department"] = str(profile.get("department") or "").strip().upper()
        profile["is_admin"] = is_admin_role(profile)
        return profile
    except Exception as exc:
        logger.error(f"❌ Lỗi khi lấy thông tin admin profile (auth_id={auth_id}): {exc}")
        return None


# =========================================================
# AUTHENTICATION DEPENDENCY
# =========================================================

def resolve_session_tokens(request: Request) -> Optional[str]:
    """Xác thực hoặc refresh token ĐÚNG 1 LẦN mỗi request, lưu trạng thái vào request.state."""
    if getattr(request.state, "_auth_resolved", False):
        return getattr(request.state, "auth_id", None)

    request.state._auth_resolved = True
    access_token = request.cookies.get(SESSION_COOKIE_NAME)
    refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)

    if not access_token and not refresh_token:
        request.state.auth_id = None
        request.state.active_access_token = None
        return None

    user_id_from_jwt = None
    active_token = access_token

    if access_token:
        try:
            user_resp = supabase.auth.get_user(access_token)
            if user_resp and user_resp.user:
                user_id_from_jwt = user_resp.user.id
        except Exception as exc:
            logger.info(f"⚠️ Access token hết hạn hoặc lỗi, chuẩn bị refresh: {exc}")

    if not user_id_from_jwt and refresh_token and access_token:
        try:
            old_hash = _hash_token(access_token)
            existing_res = (
                supabase_admin.table("user_sessions")
                .select("id, user_id, auth_id")
                .eq("app_code", APP_CODE)
                .eq("access_token_hash", old_hash)
                .limit(1)
                .execute()
            )
            if existing_res.data:
                existing_session = existing_res.data[0]
                expected_owner = existing_session.get("auth_id") or existing_session.get("user_id")

                auth_client = _get_auth_client()
                session_resp = auth_client.auth.refresh_session(refresh_token)
                if (
                    session_resp
                    and session_resp.session
                    and session_resp.user
                    and expected_owner
                    and session_resp.user.id == expected_owner
                ):
                    new_access_token = session_resp.session.access_token
                    new_refresh_token = session_resp.session.refresh_token
                    new_hash = _hash_token(new_access_token)

                    update_res = (
                        supabase_admin.table("user_sessions")
                        .update({"access_token_hash": new_hash})
                        .eq("id", existing_session["id"])
                        .eq("app_code", APP_CODE)
                        .eq("access_token_hash", old_hash)
                        .execute()
                    )
                    if update_res.data:
                        user_id_from_jwt = session_resp.user.id
                        active_token = new_access_token
                        request.state._new_auth_tokens = (new_access_token, new_refresh_token)
                        request.state._session_verified = True
        except Exception as exc:
            logger.warning(f"❌ Refresh token thất bại (có thể đã hết hạn): {exc}")
            user_id_from_jwt = None

    request.state.auth_id = user_id_from_jwt
    request.state.active_access_token = active_token
    return user_id_from_jwt


def authenticate_session(request: Request, response: Optional[Response] = None) -> Optional[dict]:
    """Xác thực session (dùng lại kết quả middleware) và kiểm tra tính hợp lệ trong user_sessions."""
    if getattr(request.state, "user_profile", None):
        return request.state.user_profile

    user_id_from_jwt = resolve_session_tokens(request)
    access_token = getattr(request.state, "active_access_token", None)
    if not user_id_from_jwt or not access_token:
        return None

    if not getattr(request.state, "_session_verified", False):
        try:
            token_hash = _hash_token(access_token)
            session_check = (
                supabase_admin.table("user_sessions")
                .select("id, user_id, auth_id")
                .eq("app_code", APP_CODE)
                .eq("access_token_hash", token_hash)
                .limit(1)
                .execute()
            )
            if not session_check.data:
                return None

            session_data = session_check.data[0]
            session_owner = session_data.get("auth_id") or session_data.get("user_id")
            if not session_owner or session_owner != user_id_from_jwt:
                return None
        except Exception as exc:
            logger.error(f"❌ Lỗi truy vấn session DB: {exc}")
            return None

    user_profile = get_admin_profile(user_id_from_jwt)
    if not user_profile:
        return None

    new_tokens = getattr(request.state, "_new_auth_tokens", None)
    if new_tokens and response is not None:
        set_auth_cookies(response, new_tokens[0], new_tokens[1])

    request.state.user_profile = user_profile
    return user_profile


def authenticate_admin_session(request: Request, response: Optional[Response] = None) -> Optional[dict]:
    """Giữ tương thích ngược: cho phép user đã được cấp quyền library_admin_hub."""
    user_profile = authenticate_session(request, response)
    if not user_profile:
        return None
    if not can_access("library_admin_hub", user_profile):
        return None
    return user_profile

def _get_post_login_redirect(user_profile: dict) -> str:
    """Xác định trang đích mặc định sau khi đăng nhập theo quyền."""
    if can_access("library_guide_view", user_profile):
        return "/admin/guide"
    if can_access("library_admin_hub", user_profile):
        return "/admin"
    return "/"

def normalize_phone(raw_value: str) -> Optional[str]:
    """Chuẩn hóa SĐT Việt Nam về dạng 0xxxxxxxxx. Trả về None nếu không phải chuỗi SĐT."""
    cleaned = (raw_value or "").strip()
    if not cleaned or not re.fullmatch(r"[\d\s+\-.()]+", cleaned):
        return None
    digits = re.sub(r"\D", "", cleaned)
    if digits.startswith("84") and len(digits) in (11, 12):
        digits = "0" + digits[2:]
    if re.fullmatch(r"0\d{9,10}", digits):
        return digits
    return None


def resolve_login_email(identifier: str) -> Optional[str]:
    """Ánh xạ email, số điện thoại (so_dien_thoai) hoặc username sang email Supabase Auth."""
    cleaned = (identifier or "").strip()
    if not cleaned:
        return None

    # 1. Email
    if "@" in cleaned:
        if len(cleaned) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", cleaned):
            return None
        return cleaned.lower()

    # 2. Số điện thoại Việt Nam
    norm_phone = normalize_phone(cleaned)
    if norm_phone:
        candidates = list(dict.fromkeys([
            norm_phone,
            f"84{norm_phone[1:]}",
            f"+84{norm_phone[1:]}",
        ]))
        res = (
            supabase_admin.table("quan_tri_vien")
            .select("email")
            .in_("so_dien_thoai", candidates)
            .limit(2)
            .execute()
        )
        rows = res.data or []
        if len(rows) > 1:
            logger.error(
                "❌ Phát hiện trùng so_dien_thoai trong quan_tri_vien (đuôi %s)",
                norm_phone[-3:],
            )
            return None
        if len(rows) == 1 and rows[0].get("email"):
            return str(rows[0]["email"]).strip().lower()
        return None

    # 3. Username
    res = (
        supabase_admin.table("quan_tri_vien")
        .select("email")
        .eq("username", cleaned)
        .limit(2)
        .execute()
    )
    rows = res.data or []
    if len(rows) > 1:
        logger.error("❌ Phát hiện trùng username trong quan_tri_vien")
        return None
    if len(rows) == 1 and rows[0].get("email"):
        return str(rows[0]["email"]).strip().lower()
    return None

# =========================================================
# ROUTES
# =========================================================

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, response: Response, error: Optional[str] = None):
    current_user = authenticate_session(request, response)
    if current_user and (
        can_access("library_guide_view", current_user)
        or can_access("library_admin_hub", current_user)
    ):
        redirect = RedirectResponse(
            url=_get_post_login_redirect(current_user),
            status_code=status.HTTP_303_SEE_OTHER,
        )
        new_tokens = getattr(request.state, "_new_auth_tokens", None)
        if new_tokens:
            set_auth_cookies(redirect, new_tokens[0], new_tokens[1])
        return redirect

    return templates.TemplateResponse("admin_login.html", {"request": request, "error": error})


@router.post("/login")
def handle_login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    """Xử lý đăng nhập bằng SĐT / username / email, tách riêng phiên theo APP_CODE."""
    clean_username = username.strip()
    clean_password = password

    if not clean_username or not clean_password:
        return render_login_error(request, "Vui lòng nhập đầy đủ số điện thoại (hoặc email/username) và mật khẩu.")

    if len(clean_password) > 128:
        return render_login_error(request)

    # 1. Ánh xạ SĐT / username / email -> email Supabase Auth
    try:
        target_email = resolve_login_email(clean_username)
    except Exception as exc:
        logger.error("❌ Lỗi tra cứu tài khoản đăng nhập: %s", exc, exc_info=True)
        return render_login_error(
            request,
            "Hệ thống đăng nhập đang tạm gián đoạn. Vui lòng thử lại sau.",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    if not target_email:
        return render_login_error(request)

    # 2. Xác thực với Supabase Auth
    try:
        auth_client = _get_auth_client()
        auth_response = auth_client.auth.sign_in_with_password(
            {"email": target_email, "password": clean_password}
        )

        if not auth_response or not auth_response.user or not auth_response.session:
            return render_login_error(request)

        user = auth_response.user
        session = auth_response.session
        user_profile = get_admin_profile(user.id)

        if not user_profile:
            return render_login_error(request, "Tài khoản chưa được cấp quyền.", status.HTTP_403_FORBIDDEN)

        # 3. Đăng ký phiên mới trước; thành công mới xóa các phiên cũ của APP_CODE này
        if not register_user_session(user.id, session.access_token, request):
            return render_login_error(
                request,
                "Không thể khởi tạo phiên đăng nhập. Vui lòng thử lại.",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        revoke_app_sessions(user.id, exclude_token_hash=_hash_token(session.access_token))

        target_url = _get_post_login_redirect(user_profile)
        response = RedirectResponse(url=target_url, status_code=status.HTTP_303_SEE_OTHER)
        set_auth_cookies(response, session.access_token, session.refresh_token)
        return response

    except Exception as exc:
        logger.warning("❌ Đăng nhập thất bại: %s", exc)
        return render_login_error(request)

@router.api_route("/logout", methods=["GET", "POST"])
def logout(request: Request):
    access_token = request.cookies.get(SESSION_COOKIE_NAME)

    if access_token:
        revoke_current_session(access_token)
        try:
            supabase_admin.auth.admin.sign_out(access_token)
        except Exception as exc:
            logger.warning(f"⚠️ Không thể thu hồi token phía Supabase Auth: {exc}")

    response = RedirectResponse(url="/admin/login", status_code=status.HTTP_303_SEE_OTHER)
    clear_auth_cookies(response)
    return response


def require_login(request: Request, response: Response) -> dict:
    user = authenticate_session(request, response)
    if not user:
        raise AdminUnauthenticatedException()
    return user


def require_admin(request: Request, response: Response) -> dict:
    admin = authenticate_admin_session(request, response)
    if not admin:
        raise AdminUnauthenticatedException()
    return admin