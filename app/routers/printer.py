import logging
from fastapi import APIRouter, Request, Form, Depends, HTTPException, status
from fastapi.responses import RedirectResponse

from app.config import templates
from app.utils import normalize_text
from app.validators import validate_printer
import re

from app.database import supabase_admin
from app.routers.permissions import require_permission

_require_printer_view = require_permission("library_printer_view")
_require_printer_create = require_permission("library_printer_create")
_require_printer_edit = require_permission("library_printer_edit")
_require_printer_delete = require_permission("library_printer_delete")

logger = logging.getLogger(__name__)

# Tự động gắn tiền tố /admin/printer cho toàn bộ route trong file này
router = APIRouter(prefix="/admin/printer", tags=["Printer Admin"])


# 1. Danh sách máy in (GET /admin/printer)
@router.get("")
def list_printer(
    request: Request,
    search: str = "",
    brand: str = "",
    current_user: dict = Depends(_require_printer_view),
):
    search = search.strip()
    brand = brand.strip()
    safe_search = re.sub(r'[,()."\'\\*%]', "", search).strip()

    try:
        query = supabase_admin.table("printer_model").select("id, brand, model, description")

        if safe_search:
            query = query.or_(f"brand.ilike.%{safe_search}%,model.ilike.%{safe_search}%")

        if brand:
            query = query.eq("brand", brand)

        result = query.order("brand").order("model").execute()
        printers = result.data or []

        if not safe_search and not brand:
            brand_source = printers
        else:
            brand_source = supabase_admin.table("printer_model").select("brand").execute().data or []

        brands_list = sorted({item["brand"] for item in brand_source if item.get("brand")})
    except Exception as e:
        logger.error("Lỗi khi tải danh sách printer_model: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể tải danh sách model máy in.",
        )

    return templates.TemplateResponse(
        "printer.html",
        {
            "request": request,
            "title": "Model máy in",
            "printers": result.data or [],
            "brands": brands_list,
            "search": search,
            "selected_brand": brand,
            "current_user": current_user,
            "admin": current_user,
        },
    )


# 2. Trang tạo mới (GET /admin/printer/create)
@router.get("/create")
def printer_create(
    request: Request,
    current_user: dict = Depends(_require_printer_create),
):
    return templates.TemplateResponse(
        "printer_create.html",
        {
            "request": request,
            "title": "Thêm Model",
            "errors": {},
            "brand": "",
            "model": "",
            "description": "",
            "current_user": current_user,
            "admin": current_user,
        },
    )


# 3. Xử lý tạo mới (POST /admin/printer/create)
@router.post("/create")
def printer_create_post(
    request: Request,
    brand: str = Form(...),
    model: str = Form(...),
    description: str = Form(""),
    current_user: dict = Depends(_require_printer_create),
):
    brand = normalize_text(brand)
    model = normalize_text(model)
    description = description.strip()

    errors = validate_printer(brand, model)
    if errors:
        return templates.TemplateResponse(
            "printer_create.html",
            {
                "request": request,
                "title": "Thêm Model",
                "errors": errors,
                "brand": brand,
                "model": model,
                "description": description,
                "current_user": current_user,
                "admin": current_user,
            },
        )

    # Kiểm tra trùng lặp model
    existing = (
        supabase_admin.table("printer_model")
        .select("id")
        .eq("brand", brand)
        .eq("model", model)
        .execute()
    )

    if existing.data:
        return templates.TemplateResponse(
            "printer_create.html",
            {
                "request": request,
                "title": "Thêm Model",
                "errors": {"duplicate": "Model này đã tồn tại trong hệ thống."},
                "brand": brand,
                "model": model,
                "description": description,
                "current_user": current_user,
                "admin": current_user,
            },
        )

    try:
        supabase_admin.table("printer_model").insert(
            {
                "brand": brand,
                "model": model,
                "description": description,
            }
        ).execute()
    except Exception as e:
        logger.error("Lỗi tạo printer_model (%s %s): %s", brand, model, e, exc_info=True)
        if "23505" in str(e) or "duplicate" in str(e).lower():
            return templates.TemplateResponse(
                "printer_create.html",
                {
                    "request": request,
                    "title": "Thêm Model",
                    "errors": {"duplicate": "Model này đã tồn tại trong hệ thống."},
                    "brand": brand,
                    "model": model,
                    "description": description,
                    "current_user": current_user,
                    "admin": current_user,
                },
                status_code=status.HTTP_409_CONFLICT,
            )
        raise HTTPException(status_code=500, detail="Không thể tạo model máy in.")

    return RedirectResponse(
        url="/admin/printer", status_code=status.HTTP_303_SEE_OTHER
    )


# 4. Trang chỉnh sửa (GET /admin/printer/edit/{id})
@router.get("/edit/{id}")
def update_printer(
    request: Request,
    id: int,
    current_user: dict = Depends(_require_printer_edit),
):
    result = supabase_admin.table("printer_model").select("*").eq("id", id).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Không tìm thấy model máy in")

    return templates.TemplateResponse(
        "printer_edit.html",
        {
            "request": request,
            "title": "Sửa Model",
            "printer": result.data[0],
            "errors": {},
            "current_user": current_user,
            "admin": current_user,
        },
    )


# 5. Xử lý chỉnh sửa (POST /admin/printer/edit/{id})
@router.post("/edit/{id}")
def printer_edit_post(
    request: Request,
    id: int,
    brand: str = Form(...),
    model: str = Form(...),
    description: str = Form(""),
    current_user: dict = Depends(_require_printer_edit),
):
    brand = normalize_text(brand)
    model = normalize_text(model)
    description = description.strip()

    errors = validate_printer(brand, model) or {}

    existing = (
        supabase_admin.table("printer_model")
        .select("id")
        .eq("brand", brand)
        .eq("model", model)
        .neq("id", id)
        .execute()
    )

    if existing.data:
        errors["duplicate"] = "Model này đã tồn tại ở một bản ghi khác."

    if errors:
        return templates.TemplateResponse(
            "printer_edit.html",
            {
                "request": request,
                "title": "Sửa Model",
                "printer": {
                    "id": id,
                    "brand": brand,
                    "model": model,
                    "description": description,
                },
                "errors": errors,
                "current_user": current_user,
                "admin": current_user,
            },
        )

    try:
        res = (
            supabase_admin.table("printer_model")
            .update(
                {
                    "brand": brand,
                    "model": model,
                    "description": description,
                }
            )
            .eq("id", id)
            .execute()
        )
        if not res.data:
            raise HTTPException(status_code=404, detail="Không tìm thấy model máy in")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Lỗi cập nhật printer_model #%s: %s", id, e, exc_info=True)
        if "23505" in str(e) or "duplicate" in str(e).lower():
            raise HTTPException(status_code=409, detail="Model này đã tồn tại.")
        raise HTTPException(status_code=500, detail="Không thể cập nhật model máy in.")

    return RedirectResponse(
        url="/admin/printer", status_code=status.HTTP_303_SEE_OTHER
    )


# 6. Xử lý xóa (POST /admin/printer/delete/{id})
@router.post("/delete/{id}")
def printer_delete_post(
    id: int,
    current_user: dict = Depends(_require_printer_delete),
):
    try:
        used_res = (
            supabase_admin.table("guide")
            .select("id")
            .eq("printer_model_id", id)
            .limit(1)
            .execute()
        )
        if used_res.data:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Không thể xóa model đang có bài hướng dẫn liên kết.",
            )

        res = supabase_admin.table("printer_model").delete().eq("id", id).execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="Không tìm thấy model máy in")

        logger.info("User %s đã xóa printer_model #%s", current_user.get("username", "unknown"), id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Lỗi xóa printer_model #%s: %s", id, e, exc_info=True)
        raise HTTPException(status_code=500, detail="Không thể xóa model máy in.")

    return RedirectResponse(
        url="/admin/printer", status_code=status.HTTP_303_SEE_OTHER
    )