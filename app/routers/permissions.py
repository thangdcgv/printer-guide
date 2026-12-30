import hmac
import logging
import os
import threading
import time
from typing import Callable, Dict, List, Optional, Set

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status

from app.database import supabase_admin

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Permissions"])

CACHE_TTL_SECONDS = 300
VALID_DEPARTMENTS: Set[str] = {
    "KTSC", "KTLD", "KTDM", "KD", "GN", "CSKH", "KT", "ALL"
}
ROLE_HIERARCHY: Dict[str, int] = {
    "user": 1,
    "admin": 2,
    "super admin": 3,
    "system admin": 4,
}

_cache_lock = threading.Lock()
_permissions_cache: Dict[str, Dict[str, List[str]]] = {}
_cache_expires_at: float = 0.0


class PermissionDeniedException(Exception):
    def __init__(self, page_key: str = "", message: str = "Bạn không có quyền truy cập chức năng này."):
        self.page_key = page_key
        self.message = message
        super().__init__(message)


def normalize_role(role: Optional[str]) -> str:
    cleaned = str(role or "").strip().lower().replace("_", " ").replace("-", " ")
    return " ".join(cleaned.split())


def normalize_department(department: Optional[str]) -> str:
    return str(department or "").strip().upper()


def get_role_level(user: Optional[dict]) -> int:
    if not user or not isinstance(user, dict):
        return 0
    return ROLE_HIERARCHY.get(normalize_role(user.get("role")), 0)


def is_admin_role(user: Optional[dict]) -> bool:
    return get_role_level(user) >= ROLE_HIERARCHY["admin"]


def is_system_admin(user: Optional[dict]) -> bool:
    return normalize_role(user.get("role") if user else "") == "system admin"


def _load_permissions_map(force_refresh: bool = False) -> Dict[str, Dict[str, List[str]]]:
    """Tải toàn bộ bảng page_permissions 1 lần vào RAM cache (TTL 300s, thread-safe)."""
    global _permissions_cache, _cache_expires_at
    now = time.monotonic()

    with _cache_lock:
        if not force_refresh and _permissions_cache and now < _cache_expires_at:
            return _permissions_cache

    try:
        # Bắt buộc dùng supabase_admin vì page_permissions bật RLS
        res = (
            supabase_admin.table("page_permissions")
            .select("page_key, allowed_roles, allowed_departments")
            .execute()
        )
        new_map: Dict[str, Dict[str, List[str]]] = {}
        for row in res.data or []:
            key = str(row.get("page_key") or "").strip()
            if not key:
                continue
            raw_roles = row.get("allowed_roles") or []
            raw_depts = row.get("allowed_departments") or []
            norm_roles = [normalize_role(r) for r in raw_roles if r]
            norm_depts = [
                normalize_department(d)
                for d in raw_depts
                if d and normalize_department(d) in VALID_DEPARTMENTS
            ]
            new_map[key] = {
                "allowed_roles": norm_roles,
                "allowed_departments": norm_depts,
            }

        with _cache_lock:
            _permissions_cache = new_map
            _cache_expires_at = time.monotonic() + CACHE_TTL_SECONDS
            return _permissions_cache
    except Exception as exc:
        logger.error("❌ Không thể tải bảng page_permissions: %s", exc)
        # Fail-closed nếu chưa có cache; nếu đã có cache cũ thì dùng tạm kèm thời gian ngắn
        with _cache_lock:
            return _permissions_cache if _permissions_cache else {}


def invalidate_permissions_cache() -> None:
    """Xóa cache phân quyền ngay lập tức để nạp lại từ DB ở request kế tiếp."""
    global _cache_expires_at
    with _cache_lock:
        _cache_expires_at = 0.0
    logger.info("♻️ Đã làm mới cache phân quyền (page_permissions).")


clear_permissions_cache = invalidate_permissions_cache


def can_access(page_key: str, user: Optional[dict]) -> bool:
    """Kiểm tra quyền 2 lớp: RBAC (cấp bậc role) + Data Scope (phòng ban)."""
    if not user or not isinstance(user, dict):
        return False

    user_role = normalize_role(user.get("role"))
    user_level = ROLE_HIERARCHY.get(user_role, 0)
    if user_level == 0:
        return False

    # system admin luôn có quyền tối cao (tránh tự khóa mình khi thiếu cấu hình)
    if user_role == "system admin":
        return True

    clean_key = str(page_key or "").strip()
    if not clean_key:
        return False

    perm_map = _load_permissions_map()
    rule = perm_map.get(clean_key)
    if not rule:
        # Fail-closed: chưa khai báo page_key trong page_permissions -> từ chối
        logger.warning("⚠️ Thiếu cấu hình page_permissions cho key='%s'", clean_key)
        return False

    allowed_roles = rule.get("allowed_roles") or []
    allowed_depts = rule.get("allowed_departments") or []
    if not allowed_roles or not allowed_depts:
        return False

    # Lớp 1: Kiểm tra cấp bậc vai trò (user=1 .. system admin=4)
    role_levels = [ROLE_HIERARCHY[r] for r in allowed_roles if r in ROLE_HIERARCHY]
    if not role_levels:
        return False
    min_required_level = min(role_levels)
    if user_level < min_required_level:
        return False

    # Lớp 2: Kiểm tra phạm vi phòng ban
    if "ALL" in allowed_depts:
        return True

    # Super Admin được phép bỏ qua giới hạn phòng ban (vẫn chịu Lớp 1: allowed_roles)
    if user_role == "super admin":
        return True

    user_dept = normalize_department(user.get("department"))
    if not user_dept or user_dept not in VALID_DEPARTMENTS:
        return False
    if user_dept == "ALL":
        return True
    return user_dept in allowed_depts

def can_delete_guide(user: dict, guide: dict) -> bool:
    """
    Admin được xóa mọi bài.
    User thường chỉ được xóa bài do chính mình tạo (created_by == user.id).
    """
    if not user or not guide:
        return False
    if user.get("is_admin"):
        return True

    user_id = user.get("id")
    owner_id = guide.get("created_by")
    if user_id is None or owner_id is None:
        return False

    return str(owner_id) == str(user_id)

def can_modify_guide(
    guide_created_by: Optional[object],
    user: Optional[dict],
    action: str = "edit",
) -> bool:
    """
    Kiểm tra quyền sửa/ghim/xóa 1 bài viết cụ thể:
    - Sửa/ghim: chỉ cần có quyền 'library_guide_edit'; phạm vi phòng ban do can_access quyết định.
    - Xóa: giữ nguyên quy tắc chính chủ hoặc quyền manage_all.
    """
    if not user or not isinstance(user, dict):
        return False

    action_key = "library_guide_delete" if action == "delete" else "library_guide_edit"
    if action != "delete":
        return can_access(action_key, user)

    if can_access("library_guide_manage_all", user):
        return True

    if not can_access(action_key, user):
        return False

    user_id = user.get("id")
    if guide_created_by is None or user_id is None:
        return False
    return str(guide_created_by) == str(user_id)


def require_permission(page_key: str) -> Callable:
    """FastAPI Dependency kiểm tra đăng nhập + quyền RBAC/Data Scope theo page_key."""
    from app.routers.auth import require_login

    def _dependency(
        request: Request,
        response: Response,
        current_user: dict = Depends(require_login),
    ) -> dict:
        if not can_access(page_key, current_user):
            logger.warning(
                "⛔ Từ chối truy cập key='%s' | user='%s' role='%s' dept='%s'",
                page_key,
                current_user.get("username"),
                current_user.get("role"),
                current_user.get("department"),
            )
            raise PermissionDeniedException(
                page_key=page_key,
                message="Bạn không có quyền truy cập chức năng này. Vui lòng liên hệ quản trị viên.",
            )
        return current_user

    return _dependency


@router.post("/api/webhooks/clear-permission-cache", include_in_schema=False)
def webhook_clear_permission_cache(
    x_webhook_secret: Optional[str] = Header(default=None, alias="X-Webhook-Secret"),
):
    """Webhook để Center Hub gọi khi cập nhật page_permissions (fail-closed nếu chưa cấu hình secret)."""
    expected_secret = os.getenv("INTERNAL_WEBHOOK_SECRET", "").strip()
    if not expected_secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook secret chưa được cấu hình.",
        )
    if not x_webhook_secret or not hmac.compare_digest(x_webhook_secret, expected_secret):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Chữ ký webhook không hợp lệ.",
        )
    invalidate_permissions_cache()
    return {"success": True, "message": "Đã làm mới cache phân quyền."}