import logging
from typing import Optional
from urllib.parse import urlparse
from pydantic import BaseModel, Field

from fastapi import APIRouter, Depends, Request, HTTPException, status
from fastapi.responses import HTMLResponse

ALLOWED_FEEDBACK_CATEGORIES = {"bug", "ui", "other"}


def _sanitize_page_url(raw_url: Optional[str]) -> Optional[str]:
    if not raw_url:
        return None
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        return cleaned
    parsed = urlparse(cleaned)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return cleaned
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Đường dẫn trang không hợp lệ.",
    )

from app.config import templates
from app.database import supabase, supabase_admin
from app.routers.permissions import can_access, require_permission

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Dashboard"])


# =========================================================
# SCHEMAS (PYDANTIC MODEL)
# =========================================================

class FeedbackCreateSchema(BaseModel):
    category: str = Field(..., max_length=50, description="Phân loại: bug | ui | other")
    rating: int = Field(..., ge=1, le=5, description="Đánh giá từ 1 đến 5 sao")
    content: str = Field(..., min_length=1, max_length=2000, description="Nội dung phản hồi")
    page_url: Optional[str] = Field(None, max_length=500, description="Đường dẫn URL trang người dùng gửi góp ý")


# =========================================================
# HELPER: LẤY DỮ LIỆU THỐNG KÊ (SYNCHRONOUS)
# =========================================================
def fetch_dashboard_stats(include_internal: bool = True):
    """
    Hàm lấy dữ liệu thống kê máy in, chi tiết bài viết và thống kê theo tác giả.
    Khi include_internal=False (trang công khai): chỉ lấy bài đang bật, bỏ join QTV và feedback.
    """
    try:
        # 1. Chỉ lấy cột cần thiết của printer_model
        models_res = supabase.table("printer_model").select("id, brand, model").execute()
        printer_models = models_res.data or []

        # 2. Chỉ lấy cột cần thiết của guide (lọc bài active nếu xem công khai)
        guide_select = (
            "id, title, printer_model_id, is_active, is_pinned, created_at, created_by, quan_tri_vien!created_by(ho_ten, username)"
            if include_internal
            else "id, title, printer_model_id, is_active, is_pinned, created_at"
        )
        guide_query = supabase.table("guide").select(guide_select)
        if not include_internal:
            guide_query = guide_query.eq("is_active", True)

        guides_res = (
            guide_query
            .order("is_pinned", desc=True)
            .order("id", desc=True)
            .execute()
        )
        guides = guides_res.data or []

        # 3. Chỉ truy vấn feedback khi có quyền xem nội bộ
        unread_feedbacks_count = 0
        recent_feedbacks = []
        if include_internal:
            try:
                fb_res = (
                    supabase.table("feedbacks")
                    .select("id, category, rating, content, page_url, is_processed, created_at")
                    .order("created_at", desc=True)
                    .limit(10)
                    .execute()
                )
                recent_feedbacks = fb_res.data or []

                unread_res = (
                    supabase.table("feedbacks")
                    .select("id", count="exact")
                    .eq("is_processed", False)
                    .limit(1)
                    .execute()
                )
                unread_feedbacks_count = unread_res.count if unread_res.count is not None else 0
            except Exception as fb_err:
                logger.warning("Không thể lấy dữ liệu feedback: %s", fb_err)
        total_guides = len(guides)
        total_models = len(printer_models)

        # Map thống kê theo model
        model_map = {}
        for m in printer_models:
            m_id = m.get("id")
            if m_id is not None:
                key_id = str(m_id)
                brand = m.get("brand", "") or ""
                model = m.get("model", "") or ""
                model_map[key_id] = {
                    "printer_model_id": key_id,
                    "brand": brand,
                    "model": model,
                    "display_name": f"{brand} {model}".strip() or f"Model #{key_id}",
                    "count": 0,
                    "guides": [],
                }

        # Map gom nhóm bài viết theo Tác giả
        author_map = {}
        other_guides = []

        for g in guides:
            raw_m_id = g.get("printer_model_id")
            created_at_val = g.get("created_at")
            created_at_str = str(created_at_val) if created_at_val else ""

            author_name = ""
            if include_internal:
                author_name = "Chưa rõ"
                qtv_info = g.get("quan_tri_vien")
                if isinstance(qtv_info, dict):
                    author_name = qtv_info.get("ho_ten") or qtv_info.get("username") or author_name
                elif isinstance(qtv_info, list) and len(qtv_info) > 0:
                    author_name = qtv_info[0].get("ho_ten") or qtv_info[0].get("username") or author_name
                elif g.get("created_by"):
                    author_name = f"QTV #{g.get('created_by')}"

            is_active = g.get("is_active", True)
            is_pinned = g.get("is_pinned", False)

            guide_item = {
                "id": g.get("id"),
                "title": g.get("title", ""),
                "is_active": is_active,
                "is_pinned": is_pinned,
                "created_at": created_at_str,
                "author_name": author_name,
            }

            # Gom nhóm bài viết theo danh mục máy in
            if raw_m_id is not None and str(raw_m_id) in model_map:
                target_key = str(raw_m_id)
                model_map[target_key]["count"] += 1
                model_map[target_key]["guides"].append(guide_item)
            else:
                other_guides.append(guide_item)

            if include_internal:
                if author_name not in author_map:
                    author_map[author_name] = {
                        "author_name": author_name,
                        "total_guides": 0,
                        "pinned_count": 0,
                        "active_count": 0,
                    }
                author_map[author_name]["total_guides"] += 1
                if is_pinned:
                    author_map[author_name]["pinned_count"] += 1
                if is_active:
                    author_map[author_name]["active_count"] += 1

        category_stats = list(model_map.values())

        if other_guides:
            category_stats.append({
                "printer_model_id": "other",
                "brand": "Chung",
                "model": "Khác",
                "display_name": "Tài liệu chung / Khác",
                "count": len(other_guides),
                "guides": other_guides,
            })

        # Sắp xếp danh sách tác giả theo số bài viết giảm dần
        author_stats = sorted(list(author_map.values()), key=lambda x: x["total_guides"], reverse=True)

        return total_guides, total_models, category_stats, unread_feedbacks_count, recent_feedbacks, author_stats

    except Exception as e:
        logger.error("❌ Lỗi lấy dữ liệu dashboard: %s", e, exc_info=True)
        return 0, 0, [], 0, [], []


# =========================================================
# 1. PUBLIC DASHBOARD
# =========================================================

@router.get("/dashboard", response_class=HTMLResponse)
def public_dashboard(request: Request):
    """Trang thống kê công khai: chỉ hiển thị số liệu bài hướng dẫn/model, ẩn dữ liệu nội bộ nếu chưa có quyền."""
    user = getattr(request.state, "user_profile", None)
    can_view_internal = can_access("library_dashboard", user)
    (
        total_guides,
        total_models,
        category_stats,
        unread_count,
        feedbacks,
        author_stats,
    ) = fetch_dashboard_stats(include_internal=can_view_internal)

    return templates.TemplateResponse(
        "admin_dashboard.html",
        {
            "request": request,
            "total_guides": total_guides,
            "total_models": total_models,
            "category_stats": category_stats,
            "unread_feedbacks_count": unread_count if can_view_internal else 0,
            "recent_feedbacks": feedbacks if can_view_internal else [],
            "author_stats": author_stats if can_view_internal else [],
            "current_user": user,
            "user": user,
            "admin": user if can_view_internal else None,
            "is_public_view": not can_view_internal,
        },
    )


@router.get("/admin/dashboard", response_class=HTMLResponse)
def admin_dashboard(
    request: Request,
    current_user: dict = Depends(require_permission("library_dashboard")),
):
    """Trang Dashboard quản trị (Dùng 'def' để tránh block event loop khi truy vấn DB)."""
    (
        total_guides,
        total_models,
        category_stats,
        unread_count,
        feedbacks,
        author_stats,
    ) = fetch_dashboard_stats()

    return templates.TemplateResponse(
        "admin_dashboard.html",
        {
            "request": request,
            "current_user": current_user,
            "user": current_user,
            "admin": current_user,
            "total_guides": total_guides,
            "total_models": total_models,
            "category_stats": category_stats,
            "unread_feedbacks_count": unread_count,
            "recent_feedbacks": feedbacks,
            "author_stats": author_stats,
            "is_public_view": False,
        },
    )


# =========================================================
# 4. API TẠO PHẢN HỒI MỚI (PUBLIC USER)
# =========================================================

@router.post("/api/feedback")
def create_user_feedback(payload: FeedbackCreateSchema):
    """Lưu phản hồi mới từ người dùng vào bảng `feedbacks`."""
    clean_category = payload.category.strip().lower()
    if clean_category not in ALLOWED_FEEDBACK_CATEGORIES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Phân loại phản hồi không hợp lệ.",
        )

    clean_content = payload.content.strip()
    if not clean_content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nội dung phản hồi không được để trống.",
        )

    clean_page_url = _sanitize_page_url(payload.page_url)

    try:
        new_feedback = {
            "category": clean_category,
            "rating": payload.rating,
            "content": clean_content,
            "page_url": clean_page_url,
            "is_processed": False,
        }

        res = supabase_admin.table("feedbacks").insert(new_feedback).execute()

        if not res.data:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Không thể lưu phản hồi vào cơ sở dữ liệu.",
            )

        return {
            "success": True,
            "message": "Cảm ơn bạn đã gửi phản hồi!",
            "id": res.data[0].get("id"),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Lỗi khi tạo phản hồi mới: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể gửi phản hồi lúc này. Vui lòng thử lại sau.",
        )