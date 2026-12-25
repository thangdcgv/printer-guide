import os
from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import RedirectResponse, JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from app.utils import track_user_visit, get_online_stats

from fastapi import Depends

from app.config import templates
from app.routers import (
    admin,
    auth,
    dashboard,
    guide,
    guide_step,
    home,
    library,
    permissions,
    printer,
    seo,
    chat,
)
from app.routers.auth import (
    AdminUnauthenticatedException,
    SESSION_COOKIE_NAME,
    REFRESH_COOKIE_NAME,
    authenticate_session,
    set_auth_cookies,
)
from app.routers.permissions import (
    PermissionDeniedException,
    can_access,
    can_modify_guide,
    is_admin_role,
    require_permission,
)

from app.slug import build_guide_path

# Gắn Jinja globals 1 lần duy nhất (đọc từ RAM cache 300s -> không tốn query DB)
templates.env.globals["can_access"] = can_access
templates.env.globals["can_modify_guide"] = can_modify_guide
templates.env.globals["is_admin_user"] = is_admin_role
templates.env.globals["guide_path"] = build_guide_path

SKIP_AUTH_PATHS = (
    "/static/",
    "/sw.js",
    "/manifest.json",
    "/favicon",
    "/apple-touch-icon",
    "/robots.txt",
    "/sitemap.xml",
)

# =========================================================
# APPLICATION (PHẢI KHỞI TẠO ĐẦU TIÊN)
# =========================================================

ENV = os.getenv("ENV", "development").lower()
IS_DEVELOPMENT = ENV == "development"

app = FastAPI(
    title="Thư viện hướng dẫn sử dụng máy in",
    version="1.0.0",
    docs_url="/docs" if IS_DEVELOPMENT else None,
    redoc_url="/redoc" if IS_DEVELOPMENT else None,
)

# =========================================================
# TRUSTED HOST & CORS
# =========================================================

allowed_hosts = [
    "printer-guide.onrender.com",
    "*.onrender.com",
    "localhost",
    "127.0.0.1",
    "192.168.100.40",
    "[::1]",
]

app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=allowed_hosts,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "https://printer-guide.onrender.com",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# =========================================================
# MIDDLEWARES (CHỦ Ý THỨ TỰ CHẠY)
# =========================================================

# 1. Middleware đếm Online Users (Khai báo trước -> Chạy SAU middleware Auth bên dưới)
@app.middleware("http")
async def count_online_users_middleware(request: Request, call_next):
    # Lấy user_id từ request.state (được gán bởi auth_session_middleware)
    user_id = getattr(request.state, "auth_id", None)
    
    # Ghi nhận thời gian active
    track_user_visit(request, user_id=user_id)
    
    response = await call_next(request)
    return response


# 2. Middleware Authenticate Session (Khai báo sau -> Chạy TRƯỚC để lấy user_id)
@app.middleware("http")
async def auth_session_middleware(request: Request, call_next):
    """Bỏ qua static assets; dùng chung 1 lần resolve/refresh session và gắn cookie lên cả RedirectResponse."""
    if request.url.path.startswith(SKIP_AUTH_PATHS):
        return await call_next(request)

    user_profile = authenticate_session(request)
    request.state.user_profile = user_profile
    request.state.auth_id = user_profile.get("auth_id") if user_profile else None

    response: Response = await call_next(request)

    new_tokens = getattr(request.state, "_new_auth_tokens", None)
    if new_tokens:
        set_auth_cookies(response, new_tokens[0], new_tokens[1])

    return response

# =========================================================
# API & EXCEPTION HANDLERS
# =========================================================

@app.get("/api/admin/online-stats")
def api_online_stats(current_user: dict = Depends(require_permission("library_online_stats"))):
    return get_online_stats()


@app.exception_handler(PermissionDeniedException)
async def permission_denied_handler(
    request: Request,
    exc: PermissionDeniedException,
):
    accept_header = request.headers.get("accept", "")
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    is_api_route = request.url.path.startswith("/api/") or "/api/" in request.url.path or "application/json" in accept_header

    if is_ajax or is_api_route:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"success": False, "message": exc.message},
        )

    user_profile = getattr(request.state, "user_profile", None)
    return templates.TemplateResponse(
        "access_denied.html",
        {
            "request": request,
            "current_user": user_profile,
            "user": user_profile,
            "admin": user_profile,
            "message": exc.message,
        },
        status_code=status.HTTP_403_FORBIDDEN,
    )


@app.exception_handler(AdminUnauthenticatedException)
async def admin_unauthenticated_handler(
    request: Request,
    exc: AdminUnauthenticatedException,
):
    accept_header = request.headers.get("accept", "")
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    is_api_route = request.url.path.startswith("/api/") or "application/json" in accept_header

    if is_ajax or is_api_route:
        response = JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={
                "success": False,
                "message": "Phiên làm việc đã hết hạn. Vui lòng đăng nhập lại ở tab khác.",
            },
        )
    else:
        response = RedirectResponse(
            url="/admin/login",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    response.delete_cookie(key=REFRESH_COOKIE_NAME, path="/")
    return response

# =========================================================
# STATIC & PWA FILES
# =========================================================

@app.get("/sw.js", include_in_schema=False)
async def get_service_worker():
    return FileResponse(
        "app/static/sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/manifest.json", include_in_schema=False)
async def get_manifest():
    return FileResponse("app/static/manifest.json", media_type="application/manifest+json")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon_ico_fallback():
    favicon_path = "app/static/icons/favicon.ico"
    if os.path.exists(favicon_path):
        return FileResponse(favicon_path, media_type="image/x-icon")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.get("/favicon.png", include_in_schema=False)
async def favicon_png_fallback():
    favicon_path = "app/static/favicon.png"
    if os.path.exists(favicon_path):
        return FileResponse(favicon_path, media_type="image/png")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
async def apple_touch_icon_fallback():
    favicon_path = "app/static/icons/apple-touch-icon.png"
    if os.path.exists(favicon_path):
        return FileResponse(favicon_path, media_type="image/png")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


app.mount(
    "/static",
    StaticFiles(directory="app/static"),
    name="static",
)

# =========================================================
# ROUTERS
# =========================================================

app.include_router(home.router)
app.include_router(admin.router)
app.include_router(guide.router)
app.include_router(guide_step.router)
app.include_router(auth.router)
app.include_router(dashboard.router)
app.include_router(library.router)
app.include_router(printer.router)
app.include_router(seo.router)
app.include_router(chat.router)
app.include_router(permissions.router)