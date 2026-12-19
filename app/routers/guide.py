import re
import logging
from typing import Optional

from app.services.storage_service import upload_image_to_supabase, delete_image_from_supabase
# ✅ FIX LỖI: Xóa trùng lặp 'status' trong FastAPI import
from fastapi import APIRouter, Request, Form, status, HTTPException, Depends, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse
from app.config import templates
from app.database import supabase
from app.routers.auth import require_login
from app.routers.permissions import can_modify_guide, require_permission

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin/guide",
    tags=["guide"],
    dependencies=[Depends(require_login)],
)

UPLOAD_DIR = "app/static/images"
ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
KNOWN_BRANDS = ["brother", "canon", "epson", "hp"]

TECHNICAL_KEYWORDS = [
    "Driver", "Reset", "Mã lỗi", "Hộp bảo trì", "Đầu phun", 
    "Kẹt giấy", "Bơm mực", "Nạp mực", "Firmware", "Cài đặt", 
    "Sửa lỗi", "Tháo lắp", "Cáp in", "Mainboard", "Lắp mực", 
    "Mực in", "In qua Wifi", "In mạng", "Cổng USB"
]


# =====================================================
# HELPER FUNCTIONS
# =====================================================

def _get_brand_class(brand_name: str) -> str:
    """Xác định class CSS hiển thị theo hãng máy in."""
    brand_lower = (brand_name or "").strip().lower()
    for kb in KNOWN_BRANDS:
        if kb in brand_lower:
            return f"brand-{kb}"
    return "brand-other"


# ✅ FIX LỖI: Chuyển về hàm synchronous 'def' để tránh block Event Loop
def auto_generate_and_link_tags(guide_id: int, printer_model_id: Optional[int], title: str) -> None:
    """Tự động sinh tag chuẩn xác từ Model máy in và Whitelist từ khóa kỹ thuật."""
    tag_names_to_add = set()

    if printer_model_id:
        try:
            printer_res = supabase.table("printer_model").select("brand, model").eq("id", printer_model_id).execute()
            if printer_res.data:
                p = printer_res.data[0]
                brand = (p.get("brand") or "").strip()
                model = (p.get("model") or "").strip()
                
                if brand:
                    tag_names_to_add.add(brand)
                if model:
                    tag_names_to_add.add(model)
                if brand and model:
                    tag_names_to_add.add(f"{brand} {model}")
        except Exception as e:
            logger.error(f"❌ Lỗi khi lấy printer_model #{printer_model_id}: {e}")

    if title:
        title_lower = title.lower()
        for kw in TECHNICAL_KEYWORDS:
            if re.search(r'\b' + re.escape(kw.lower()) + r'\b', title_lower):
                tag_names_to_add.add(kw)

    if not tag_names_to_add:
        supabase.table("guide_tags").delete().eq("guide_id", guide_id).execute()
        return

    try:
        tag_names_list = list(tag_names_to_add)
        existing_tags_res = supabase.table("tags").select("id, name").execute()
        all_existing_tags = existing_tags_res.data or []
        
        existing_map = {t["name"].strip().lower(): t["id"] for t in all_existing_tags}
        
        tag_ids = []
        missing_payload = []

        for name in tag_names_list:
            clean_name_lower = name.strip().lower()
            if clean_name_lower in existing_map:
                tag_ids.append(existing_map[clean_name_lower])
            else:
                missing_payload.append({"name": name, "color": "blue"})

        if missing_payload:
            new_tags_res = supabase.table("tags").insert(missing_payload).execute()
            if new_tags_res.data:
                for nt in new_tags_res.data:
                    tag_ids.append(nt["id"])

        supabase.table("guide_tags").delete().eq("guide_id", guide_id).execute()
        if tag_ids:
            unique_tag_ids = list(set(tag_ids))
            tag_links = [{"guide_id": guide_id, "tag_id": tid} for tid in unique_tag_ids]
            supabase.table("guide_tags").insert(tag_links).execute()

    except Exception as e:
        logger.error(f"❌ Lỗi khi đồng bộ tags cho guide #{guide_id}: {e}")


def _is_guide_owner(guide_created_by, current_user: dict) -> bool:
    """Kiểm tra người dùng hiện tại có phải tác giả tạo bài viết hay không."""
    admin_id = _get_admin_id(current_user)
    if admin_id is None or guide_created_by is None:
        return False
    return str(guide_created_by) == str(admin_id)


def _can_delete_guide_record(guide_created_by, current_user: dict) -> bool:
    """
    Chỉ cho xóa khi:
    - Là chính chủ bài viết (created_by == admin_id), VÀ
    - Vượt qua can_modify_guide(..., action="delete") (tức vẫn nằm trong phòng ban/quyền được phép).
    Không bypass cho Admin / Super Admin.
    """
    if not _is_guide_owner(guide_created_by, current_user):
        return False
    return bool(can_modify_guide(guide_created_by, current_user, action="delete"))


def _check_guide_permission(guide_id: int, current_user: dict, action: str = "edit") -> dict:
    """Kiểm tra quyền chỉnh sửa/ghim/xóa bài viết theo RBAC + chính chủ."""
    res = supabase.table("guide").select("id, title, created_by").eq("id", guide_id).execute()
    if not res.data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bài viết không tồn tại trên hệ thống.",
        )

    guide = res.data[0]

    if action == "delete":
        if not _can_delete_guide_record(guide.get("created_by"), current_user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="⛔ Bạn chỉ có thể xóa bài viết do chính mình tạo và thuộc phạm vi được cấp quyền.",
            )
        return guide

    if can_modify_guide(guide.get("created_by"), current_user, action=action):
        return guide

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="⛔ Bạn không có quyền thao tác với bài viết này!",
    )


def _get_admin_id(current_user: dict) -> Optional[int]:
    """Helper tối ưu lấy ID (integer) của quản trị viên từ session."""
    if not current_user or not isinstance(current_user, dict):
        return None
    
    # Ưu tiên lấy trực tiếp ID nếu đã có trong dict session
    for key in ("id", "admin_id", "quan_tri_vien_id"):
        val = current_user.get(key)
        if val is not None and str(val).isdigit():
            return int(val)

    # Tra cứu dự phòng theo auth_id hoặc email
    auth_id = current_user.get("auth_id") or current_user.get("user_id")
    if auth_id:
        try:
            res = supabase.table("quan_tri_vien").select("id").eq("auth_id", auth_id).limit(1).execute()
            if res.data:
                return res.data[0]["id"]
        except Exception as e:
            logger.error(f"Lỗi tra cứu quan_tri_vien theo auth_id ({auth_id}): {e}")

    return None


# =====================================================
# LIST BÀI VIẾT HƯỚNG DẪN
# =====================================================

# ✅ FIX LỖI: Dùng 'def' thay cho 'async def'
@router.get("/", response_class=HTMLResponse)
def list_guides(
    request: Request,
    search: Optional[str] = None,
    printer_model_id: Optional[str] = None,
    created_by: Optional[str] = None,
    author_id: Optional[str] = None,
    guide_status: Optional[str] = None,
    tag_id: Optional[str] = None,
    page: int = 1,
    current_user: dict = Depends(require_permission("library_guide_view"))
):
    PER_PAGE = 10
    page = max(1, page)

    raw_author_id = created_by or author_id
    parsed_tag_id = int(tag_id) if tag_id and tag_id.isdigit() else None
    parsed_author_id = int(raw_author_id) if raw_author_id and raw_author_id.isdigit() else None

    def build_query(select_fields: str):
        query = supabase.table("guide").select(select_fields, count="exact")
        if search and search.strip():
            query = query.ilike("title", f"%{search.strip()}%")
        if printer_model_id and printer_model_id.isdigit():
            query = query.eq("printer_model_id", int(printer_model_id))
        if parsed_author_id:
            query = query.eq("created_by", parsed_author_id)
        if guide_status in ["0", "1"]:
            query = query.eq("is_active", guide_status == "1")
        if parsed_tag_id:
            query = query.eq("guide_tags.tag_id", parsed_tag_id)
            
        return query.order("is_pinned", desc=True).order("sort_order").order("id", desc=True)

    tag_relation = "guide_tags!inner(tag_id, tags(*))" if parsed_tag_id else "guide_tags(tag_id, tags(*))"
    select_query = f"*, printer_model(*), {tag_relation}, quan_tri_vien!created_by(ho_ten, username)"

    try:
        start_idx = (page - 1) * PER_PAGE
        end_idx = start_idx + PER_PAGE - 1
        guides_res = build_query(select_query).range(start_idx, end_idx).execute()
        guides = guides_res.data or []
        total_count = guides_res.count if guides_res.count is not None else len(guides)
        
    except Exception as e:
        logger.warning(f"Lỗi query JOIN nâng cao, chuyển sang fallback query cơ bản: {e}")
        try:
            fallback_select = f"*, {tag_relation}" if parsed_tag_id else "*"
            start_idx = (page - 1) * PER_PAGE
            end_idx = start_idx + PER_PAGE - 1
            guides_res = build_query(fallback_select).range(start_idx, end_idx).execute()
            guides = guides_res.data or []
            total_count = guides_res.count if guides_res.count is not None else len(guides)
        except Exception as fb_err:
            logger.error(f"Fallback query thất bại: {fb_err}")
            guides = []
            total_count = 0

    total_pages = (total_count + PER_PAGE - 1) // PER_PAGE if total_count > 0 else 1

    if page > total_pages and total_count > 0:
        page = 1
        start_idx = 0
        end_idx = PER_PAGE - 1
        try:
            guides_res = build_query(select_query).range(start_idx, end_idx).execute()
            guides = guides_res.data or []
        except Exception:
            fallback_select = f"*, {tag_relation}" if parsed_tag_id else "*"
            guides_res = build_query(fallback_select).range(start_idx, end_idx).execute()
            guides = guides_res.data or []

    try:
        tags_res = supabase.table("tags").select("*").order("name").execute()
        all_tags = tags_res.data or []
    except Exception as e:
        logger.warning(f"Chưa thể lấy danh sách tags: {e}")
        all_tags = []

    try:
        printers_res = (
            supabase
            .table("printer_model")
            .select("id, brand, model")
            .order("brand")
            .order("model")
            .execute()
        )
        printers = printers_res.data or []
    except Exception as e:
        logger.warning(f"Không thể lấy danh sách printer_model: {e}")
        printers = []

    printer_map = {str(p["id"]): p for p in printers}

    authors = []
    admin_map = {}
    try:
        guide_authors_res = (
            supabase
            .table("guide")
            .select("created_by")
            .not_.is_("created_by", "null")
            .execute()
        )
        active_author_ids = list({
            item["created_by"] 
            for item in (guide_authors_res.data or []) 
            if item.get("created_by") is not None
        })

        if active_author_ids:
            admins_res = (
                supabase
                .table("quan_tri_vien")
                .select("id, ho_ten, username")
                .in_("id", active_author_ids)
                .order("ho_ten")
                .execute()
            )
            authors = admins_res.data or []
            admin_map = {str(a["id"]): a for a in authors}
            
    except Exception as e:
        logger.warning(f"Không thể tải danh sách tác giả có bài viết: {e}")

    is_admin_user = bool(current_user.get("is_admin")) if isinstance(current_user, dict) else False
    for g in guides:
        if not g.get("printer_model") and g.get("printer_model_id") is not None:
            pm_key = str(g["printer_model_id"])
            if pm_key in printer_map:
                g["printer_model"] = printer_map[pm_key].copy()

        if g.get("printer_model") and isinstance(g["printer_model"], dict):
            brand_name = g["printer_model"].get("brand", "")
            g["printer_model"]["brand_class"] = _get_brand_class(brand_name)

        if not g.get("quan_tri_vien") and g.get("created_by") is not None:
            admin_key = str(g["created_by"])
            if admin_key in admin_map:
                g["quan_tri_vien"] = admin_map[admin_key]

        g["can_delete"] = _can_delete_guide_record(g.get("created_by"), current_user)

    selected_pm_id = int(printer_model_id) if printer_model_id and printer_model_id.isdigit() else None

    return templates.TemplateResponse(
        "guide.html",
        {
            "request": request,
            "user": current_user,
            "guides": guides,
            "printers": printers,
            "printer_models": printers,
            "authors": authors,
            "selected_created_by": raw_author_id or "",
            "selected_author_id": raw_author_id or "",
            "all_tags": all_tags,
            "selected_tag_id": parsed_tag_id,
            "search": search or "",
            "search_query": search or "",
            "selected_printer_id": selected_pm_id,
            "selected_model": selected_pm_id,
            "status": guide_status,
            "page": page,
            "total_pages": total_pages,
            "total_count": total_count,
            "total_guides": total_count,
            "total_items": total_count,
            "per_page": PER_PAGE
        }
    )


# =====================================================
# PIN & CREATE FORM
# =====================================================

@router.post("/toggle-pin/{guide_id}")
def toggle_pin_guide(
    guide_id: int,
    current_user: dict = Depends(require_permission("library_guide_edit"))
):
    _check_guide_permission(guide_id, current_user, action="edit")
    try:
        res = supabase.table("guide").select("is_pinned").eq("id", guide_id).execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")

        current_pinned = res.data[0].get("is_pinned") or False
        supabase.table("guide").update({
            "is_pinned": not current_pinned,
            "updated_by": _get_admin_id(current_user),
        }).eq("id", guide_id).execute()

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Lỗi khi cập nhật ghim bài viết #{guide_id}: {e}")
        raise HTTPException(status_code=500, detail="Không thể cập nhật trạng thái ghim")

    return RedirectResponse(url="/admin/guide", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/create", response_class=HTMLResponse)
def create_form(
    request: Request,
    current_user: dict = Depends(require_permission("library_guide_create"))
):
    printers = (
        supabase
        .table("printer_model")
        .select("id, brand, model")
        .order("brand")
        .order("model")
        .execute()
        .data or []
    )

    return templates.TemplateResponse(
        "guide_create.html",
        {
            "request": request,
            "user": current_user,
            "printers": printers
        }
    )

# =====================================================
# CREATE SUBMIT
# =====================================================

@router.post("/create")
async def create_submit(
    title: str = Form(...),
    printer_model_id: int = Form(...),
    description: Optional[str] = Form(""),
    image_file: Optional[UploadFile] = File(None),  # File ảnh upload từ máy
    image_url: Optional[str] = Form(None),          # Fallback URL nhập tay
    video_url: Optional[str] = Form(None),
    is_active: Optional[str] = Form(None),
    sort_order: Optional[str] = Form("1"),
    current_user: dict = Depends(require_permission("library_guide_create"))
):
    try:
        sort = int(sort_order) if sort_order and sort_order.isdigit() else 1
    except ValueError:
        sort = 1

    # 1. Ưu tiên upload file ảnh lên Supabase Storage
    clean_image_url = None
    if image_file and image_file.filename:
        clean_image_url = await upload_image_to_supabase(image_file, folder="guides")
    elif image_url and image_url.strip():
        clean_image_url = _validate_optional_url(image_url, "Đường dẫn ảnh")

    clean_video_url = _validate_optional_url(video_url, "Đường dẫn Video")
    admin_id = _get_admin_id(current_user)

    data = {
        "title": title.strip(),
        "printer_model_id": printer_model_id,
        "description": description.strip() if description else "",
        "image_url": clean_image_url,
        "video_url": clean_video_url,
        "is_active": is_active in ["true", "on", "1"],
        "sort_order": sort,
        "created_by": admin_id
    }

    try:
        res = supabase.table("guide").insert(data).execute()
        if res.data:
            new_guide_id = res.data[0]["id"]
            # Gọi helper auto_generate_and_link_tags (Synchronous)
            auto_generate_and_link_tags(new_guide_id, printer_model_id, title.strip())
        else:
            raise HTTPException(status_code=500, detail="Không thể tạo bài viết mới trong database.")
    except Exception as e:
        logger.error(f"❌ Lỗi khi tạo mới bài hướng dẫn: {e}")
        raise HTTPException(status_code=500, detail=f"Lỗi hệ thống khi tạo bài viết: {str(e)}")

    return RedirectResponse("/admin/guide", status_code=status.HTTP_303_SEE_OTHER)


# =====================================================
# EDIT
# =====================================================

@router.get("/edit/{guide_id}", response_class=HTMLResponse)
def edit_form(
    request: Request, 
    guide_id: int,
    current_user: dict = Depends(require_permission("library_guide_edit"))
):
    _check_guide_permission(guide_id, current_user, action="edit")

    guide_res = supabase.table("guide").select("*").eq("id", guide_id).execute()
    if not guide_res.data:
        return RedirectResponse("/admin/guide", status_code=status.HTTP_303_SEE_OTHER)

    printers = (
        supabase
        .table("printer_model")
        .select("id, brand, model")
        .order("brand")
        .order("model")
        .execute()
        .data or []
    )

    return templates.TemplateResponse(
        "guide_edit.html",
        {
            "request": request,
            "user": current_user,
            "guide": guide_res.data[0],
            "printers": printers
        }
    )


@router.post("/edit/{guide_id}")
async def edit_submit(
    guide_id: int,
    title: str = Form(...),
    printer_model_id: int = Form(...),
    description: Optional[str] = Form(""),
    image_file: Optional[UploadFile] = File(None),
    image_url: Optional[str] = Form(None),
    video_url: Optional[str] = Form(None),
    is_active: Optional[str] = Form(None),
    sort_order: Optional[str] = Form("1"),
    current_user: dict = Depends(require_permission("library_guide_edit"))
):
    _check_guide_permission(guide_id, current_user, action="edit")

    # 1. Lấy thông tin bài viết cũ để phục vụ dọn dẹp Storage nếu đổi ảnh
    old_guide_res = supabase.table("guide").select("image_url").eq("id", guide_id).execute()
    old_image_url = old_guide_res.data[0].get("image_url") if old_guide_res.data else None

    clean_image_url = _validate_optional_url(image_url, "Đường dẫn ảnh")
    if image_file and image_file.filename:
        clean_image_url = await upload_image_to_supabase(image_file, folder="guides")

    clean_video_url = _validate_optional_url(video_url, "Đường dẫn Video")

    update = {
        "title": title.strip(),
        "printer_model_id": printer_model_id,
        "description": description.strip() if description else "",
        "image_url": clean_image_url,
        "video_url": clean_video_url,
        "is_active": is_active in ["true", "on", "1"],
        "sort_order": int(sort_order) if sort_order and sort_order.isdigit() else 1,
        "updated_by": _get_admin_id(current_user),
    }

    try:
        if old_image_url and old_image_url != clean_image_url:
            delete_image_from_supabase(old_image_url)
        res = supabase.table("guide").update(update).eq("id", guide_id).execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="Không tìm thấy bài viết để cập nhật")
        
        auto_generate_and_link_tags(guide_id, printer_model_id, title.strip())
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Lỗi khi cập nhật bài hướng dẫn #{guide_id}: {e}")
        raise HTTPException(status_code=500, detail="Không thể cập nhật bài viết")

    return RedirectResponse("/admin/guide", status_code=status.HTTP_303_SEE_OTHER)


# =====================================================
# DELETE
# =====================================================

@router.post("/delete/{guide_id}")
def delete_guide(
    guide_id: int,
    current_user: dict = Depends(require_permission("library_guide_delete"))
):
    _check_guide_permission(guide_id, current_user, action="delete")

    try:
        # 1. Quét thông tin bài viết gốc để lấy link ảnh đại diện
        guide_res = supabase.table("guide").select("image_url").eq("id", guide_id).execute()
        main_image_url = guide_res.data[0].get("image_url") if guide_res.data else None

        # 2. Quét danh sách các bước lớn (guide_step) & lấy ID + link ảnh
        steps_res = supabase.table("guide_step").select("id, image_urls").eq("guide_id", guide_id).execute()
        steps_data = steps_res.data or []
        step_ids = [s["id"] for s in steps_data]
        
        step_images = []
        for step in steps_data:
            img = step.get("image_urls")
            if isinstance(img, list):
                step_images.extend(img)
            elif isinstance(img, str) and img:
                step_images.append(img)

        # 3. Quét danh sách các bước nhỏ (guide_sub_steps) lấy link ảnh
        sub_step_images = []
        if step_ids:
            sub_res = supabase.table("guide_sub_steps").select("image_url").in_("step_id", step_ids).execute()
            sub_step_images = [sub["image_url"] for sub in (sub_res.data or []) if sub.get("image_url")]

        # 4. Xóa dữ liệu trong Database (Thứ tự: con -> mẹ)
        if step_ids:
            supabase.table("guide_sub_steps").delete().in_("step_id", step_ids).execute()
        
        supabase.table("guide_tags").delete().eq("guide_id", guide_id).execute()
        supabase.table("guide_step").delete().eq("guide_id", guide_id).execute()
        supabase.table("guide").delete().eq("id", guide_id).execute()

        # 5. Dọn dẹp tất cả các file ảnh liên quan trên Storage
        if main_image_url:
            delete_image_from_supabase(main_image_url)
        for img_url in set(step_images + sub_step_images):
            delete_image_from_supabase(img_url)

    except Exception as e:
        logger.error(f"❌ Lỗi khi xóa bài hướng dẫn #{guide_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Không thể xóa bài viết: {str(e)}")
        
    return RedirectResponse("/admin/guide", status_code=status.HTTP_303_SEE_OTHER)


# =====================================================
# COPY
# =====================================================

@router.post("/copy/{guide_id}")
def copy_guide(
    guide_id: int,
    current_user: dict = Depends(require_permission("library_guide_create"))
):
    try:
        admin_id = _get_admin_id(current_user)
        
        # 1. Lấy thông tin bài viết gốc
        guide_res = (
            supabase.table("guide")
            .select("*")
            .eq("id", guide_id)
            .execute()
        )
        if not guide_res.data:
            raise HTTPException(status_code=404, detail="Không tìm thấy bài viết gốc!")
        
        original_guide = guide_res.data[0]
        
        # 2. Chuẩn bị dữ liệu bài viết mới
        new_guide_data = {
            "printer_model_id": original_guide.get("printer_model_id"),
            "title": f"{original_guide['title']} (Bản sao)",
            "description": original_guide.get("description"),
            "image_url": original_guide.get("image_url"),
            "video_url": original_guide.get("video_url"),
            "sort_order": (original_guide.get("sort_order") or 1) + 1,
            "is_active": False,
            "is_pinned": False,
            "created_by": admin_id
        }
        
        # 3. Thêm bản ghi Guide mới
        insert_guide_res = supabase.table("guide").insert(new_guide_data).execute()
        if not insert_guide_res.data:
            raise HTTPException(status_code=500, detail="Không thể tạo bản sao bài viết.")
            
        new_guide = insert_guide_res.data[0]
        new_guide_id = new_guide["id"]
        
        # 4. Sao chép các bước lớn (public.guide_step)
        steps_res = (
            supabase.table("guide_step")
            .select("*")
            .eq("guide_id", guide_id)
            .order("step_number")
            .execute()
        )
        
        if steps_res.data:
            old_steps = steps_res.data
            new_steps_payload = [
                {
                    "guide_id": new_guide_id,
                    "step_number": step.get("step_number"),
                    "title": step.get("title"),
                    "content": step.get("content"),
                    "image_urls": step.get("image_urls"),
                    "note": step.get("note"),
                    "is_active": step.get("is_active", True),
                    "video_url": step.get("video_url"),
                    "download_url": step.get("download_url"),
                }
                for step in old_steps
            ]
            
            insert_steps_res = supabase.table("guide_step").insert(new_steps_payload).execute()
            new_steps = insert_steps_res.data or []

            step_id_map = {
                old_step["id"]: new_step["id"]
                for old_step, new_step in zip(old_steps, new_steps)
            }

            # 5. Sao chép các bước nhỏ (public.guide_sub_steps)
            old_step_ids = list(step_id_map.keys())
            if old_step_ids:
                sub_steps_res = (
                    supabase.table("guide_sub_steps")
                    .select("*")
                    .in_("step_id", old_step_ids)
                    .order("sub_order")
                    .execute()
                )

                if sub_steps_res.data:
                    new_sub_steps_payload = [
                        {
                            "step_id": step_id_map[sub_step["step_id"]],
                            "sub_order": sub_step.get("sub_order", 1),
                            "content": sub_step.get("content", ""),
                            "image_url": sub_step.get("image_url"),
                            "note": sub_step.get("note"),
                        }
                        for sub_step in sub_steps_res.data
                    ]
                    supabase.table("guide_sub_steps").insert(new_sub_steps_payload).execute()

        # 6. Tự động đồng bộ Tags cho bài viết mới
        if new_guide_data["printer_model_id"]:
            auto_generate_and_link_tags(
                new_guide_id, 
                new_guide_data["printer_model_id"], 
                new_guide_data["title"]
            )

        return {
            "success": True,
            "message": "Sao chép bài viết và đầy đủ các bước thành công!",
            "new_guide_id": new_guide_id
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Lỗi khi sao chép bài viết #{guide_id}: {e}")
        raise HTTPException(
            status_code=500, 
            detail=f"Lỗi hệ thống khi sao chép bài viết: {str(e)}"
        )


# =====================================================
# DETAIL
# =====================================================

@router.get("/{guide_id}", response_class=HTMLResponse)
def view_guide(
    request: Request, 
    guide_id: int,
    current_user: dict = Depends(require_permission("library_guide_view"))
):
    # 1. Query bài viết cơ bản
    res = (
        supabase
        .table("guide")
        .select("*, guide_tags(tag_id, tags(*))")
        .eq("id", guide_id)
        .execute()
    )

    if not res.data:
        return RedirectResponse("/admin/guide")

    guide = res.data[0]

    # 2. Lấy thông tin Tác giả
    created_by_id = guide.get("created_by")
    if created_by_id:
        try:
            author_res = (
                supabase
                .table("quan_tri_vien")
                .select("ho_ten, username")
                .eq("id", created_by_id)
                .execute()
            )
            guide["quan_tri_vien"] = author_res.data[0] if author_res.data else None
        except Exception as e:
            logger.warning(f"Lỗi khi lấy tác giả cho guide #{guide_id}: {e}")
            guide["quan_tri_vien"] = None
    else:
        guide["quan_tri_vien"] = None

    # 3. Lấy thông tin máy in
    guide["printer_name"] = "Không rõ máy"
    if guide.get("printer_model_id") is not None:
        printer = (
            supabase
            .table("printer_model")
            .select("brand, model")
            .eq("id", guide["printer_model_id"])
            .execute()
        )
        if printer.data:
            p = printer.data[0]
            guide["printer_name"] = f"{p['brand']} {p['model']}"

    return templates.TemplateResponse(
        "guide_detail.html",
        {
            "request": request,
            "user": current_user,
            "guide": guide
        }
    )