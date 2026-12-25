import logging
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Request, HTTPException, Form, Depends, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import templates
from app.database import supabase_admin
from app.routers.permissions import require_permission

logger = logging.getLogger(__name__)


def _validate_resource_url(raw_url: str) -> str:
    cleaned = (raw_url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="URL tài nguyên không hợp lệ (chỉ chấp nhận http:// hoặc https://).",
        )
    return cleaned


def _require_non_empty(value: str, field_label: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_label} không được để trống.",
        )
    return cleaned


def _parse_optional_int(raw: Optional[str], field_label: str) -> Optional[int]:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        parsed = int(cleaned)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_label} không hợp lệ.",
        )
    if parsed <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_label} không hợp lệ.",
        )
    return parsed

router = APIRouter(prefix="/admin/library", tags=["Library Management"])


# 1. Trang chủ thư viện (Hiển thị thư mục và tài nguyên)
@router.get("", response_class=HTMLResponse)
def library_home(
    request: Request,
    folder_id: Optional[int] = None,
    current_user: dict = Depends(require_permission("library_files_view")),
):
    current_folder = None
    sub_folders = []
    resources = []

    try:
        if folder_id is not None:
            if folder_id <= 0:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="folder_id không hợp lệ.")

            # Gộp lấy thư mục hiện tại và thư mục con trong 1 query
            f_res = (
                supabase_admin.table("library_folder")
                .select("*")
                .or_(f"id.eq.{folder_id},parent_id.eq.{folder_id}")
                .order("sort_order")
                .execute()
            )
            for row in (f_res.data or []):
                if row["id"] == folder_id:
                    current_folder = row
                else:
                    sub_folders.append(row)

            if not current_folder:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Không tìm thấy thư mục.")

            # CHỈ lấy tài nguyên nằm TRONG thư mục này (cố định thứ tự)
            r_res = (
                supabase_admin.table("library_resource")
                .select("*")
                .eq("folder_id", folder_id)
                .order("title")
                .execute()
            )
            resources = r_res.data or []
        else:
            # Ở thư mục gốc (Root): lấy các thư mục có parent_id là NULL
            sf_res = (
                supabase_admin.table("library_folder")
                .select("*")
                .is_("parent_id", None)
                .order("sort_order")
                .execute()
            )
            sub_folders = sf_res.data or []

            # CHỈ lấy tài nguyên nằm ở gốc (folder_id là NULL)
            r_res = (
                supabase_admin.table("library_resource")
                .select("*")
                .is_("folder_id", None)
                .order("title")
                .execute()
            )
            resources = r_res.data or []

    except Exception as e:
        logger.error("Lỗi khi tải danh sách thư viện: %s", e, exc_info=True)
        sub_folders, resources = [], []

    return templates.TemplateResponse(
        "admin/library.html",
        {
            "request": request,
            "current_folder": current_folder,
            "sub_folders": sub_folders,
            "resources": resources,
            "folder_id": folder_id,
            "current_user": current_user,
            "admin": current_user,
        },
    )


# 2. Trang form thêm thư mục mới
@router.get("/folder/create", response_class=HTMLResponse)
def create_folder_page(
    request: Request,
    parent_id: Optional[int] = None,
    current_user: dict = Depends(require_permission("library_files_create")),
):
    return templates.TemplateResponse(
        "admin/library_folder_form.html",
        {
            "request": request,
            "parent_id": parent_id,
            "current_user": current_user,
            "admin": current_user,
        },
    )


@router.post("/folder/create")
def create_folder_submit(
    name: str = Form(...),
    parent_id: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    current_user: dict = Depends(require_permission("library_files_create")),
):
    clean_name = _require_non_empty(name, "Tên thư mục")
    parsed_parent_id = _parse_optional_int(parent_id, "Thư mục cha")

    try:
        supabase_admin.table("library_folder").insert({
            "name": clean_name,
            "parent_id": parsed_parent_id,
            "description": description.strip() if description and description.strip() else None,
        }).execute()
    except Exception as e:
        logger.error("Lỗi khi tạo thư mục mới: %s", e, exc_info=True)
        err_msg = str(e)
        if "23503" in err_msg or "foreign key" in err_msg.lower():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Thư mục cha không tồn tại.")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể tạo thư mục mới.")

    redirect_url = f"/admin/library?folder_id={parsed_parent_id}" if parsed_parent_id else "/admin/library"
    return RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)


# 3. Trang form thêm tài nguyên / OneDrive
@router.get("/upload", response_class=HTMLResponse)
@router.get("/resource/create", response_class=HTMLResponse)
def create_resource_page(
    request: Request,
    folder_id: Optional[int] = None,
    current_user: dict = Depends(require_permission("library_files_create")),
):
    try:
        folders_res = supabase_admin.table("library_folder").select("id, name").order("name").execute()
        folders = folders_res.data or []
    except Exception as e:
        logger.error("Lỗi khi lấy danh sách thư mục: %s", e, exc_info=True)
        folders = []

    return templates.TemplateResponse(
        "admin/library_resource_form.html",
        {
            "request": request,
            "folder_id": folder_id,
            "folders": folders,
            "current_user": current_user,
            "admin": current_user,
        },
    )


@router.post("/resource/create")
def create_resource_submit(
    title: str = Form(...),
    resource_type: str = Form(...),
    url: str = Form(...),
    folder_id: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    current_user: dict = Depends(require_permission("library_files_create")),
):
    clean_title = _require_non_empty(title, "Tiêu đề tài nguyên")
    clean_type = _require_non_empty(resource_type, "Loại tài nguyên")
    clean_url = _validate_resource_url(url)
    parsed_folder_id = _parse_optional_int(folder_id, "Thư mục")

    try:
        supabase_admin.table("library_resource").insert({
            "title": clean_title,
            "folder_id": parsed_folder_id,
            "resource_type": clean_type,
            "url": clean_url,
            "description": description.strip() if description and description.strip() else None,
        }).execute()
    except Exception as e:
        logger.error("Lỗi khi tạo tài nguyên mới: %s", e, exc_info=True)
        err_msg = str(e)
        if "23503" in err_msg or "foreign key" in err_msg.lower():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Thư mục không tồn tại.")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể tạo tài nguyên mới.")

    redirect_url = f"/admin/library?folder_id={parsed_folder_id}" if parsed_folder_id else "/admin/library"
    return RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)


# --- XỬ LÝ THƯ MỤC (FOLDER) ---

@router.get("/folder/edit/{folder_id}", response_class=HTMLResponse)
def edit_folder_page(
    request: Request,
    folder_id: int,
    current_user: dict = Depends(require_permission("library_files_edit")),
):
    f_res = supabase_admin.table("library_folder").select("*").eq("id", folder_id).execute()
    if not f_res.data:
        raise HTTPException(status_code=404, detail="Không tìm thấy thư mục")

    return templates.TemplateResponse(
        "admin/library_folder_edit.html",
        {
            "request": request,
            "folder": f_res.data[0],
            "current_user": current_user,
            "admin": current_user,
        },
    )


@router.post("/folder/edit/{folder_id}")
def edit_folder_submit(
    folder_id: int,
    name: str = Form(...),
    description: Optional[str] = Form(None),
    current_user: dict = Depends(require_permission("library_files_edit")),
):
    clean_name = _require_non_empty(name, "Tên thư mục")

    try:
        f_res = supabase_admin.table("library_folder").update({
            "name": clean_name,
            "description": description.strip() if description and description.strip() else None,
        }).eq("id", folder_id).execute()
        if not f_res.data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Không tìm thấy thư mục.")
        parent_id = f_res.data[0].get("parent_id")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Lỗi khi cập nhật thư mục #%s: %s", folder_id, e, exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể cập nhật thư mục.")

    redirect_url = f"/admin/library?folder_id={parent_id}" if parent_id else "/admin/library"
    return RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)


@router.post("/folder/delete/{folder_id}")
def delete_folder(
    folder_id: int,
    current_user: dict = Depends(require_permission("library_files_delete")),
):
    try:
        f_res = supabase_admin.table("library_folder").delete().eq("id", folder_id).execute()
        if not f_res.data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Không tìm thấy thư mục.")
        parent_id = f_res.data[0].get("parent_id")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Lỗi khi xóa thư mục #%s: %s", folder_id, e, exc_info=True)
        err_msg = str(e)
        if "23503" in err_msg or "foreign key" in err_msg.lower():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Không thể xóa thư mục đang chứa thư mục con hoặc tài nguyên.",
            )
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể xóa thư mục.")

    redirect_url = f"/admin/library?folder_id={parent_id}" if parent_id else "/admin/library"
    return RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)


# --- XỬ LÝ TÀI NGUYÊN (RESOURCE) ---

@router.get("/resource/edit/{resource_id}", response_class=HTMLResponse)
def edit_resource_page(
    request: Request,
    resource_id: int,
    current_user: dict = Depends(require_permission("library_files_edit")),
):
    r_res = supabase_admin.table("library_resource").select("*").eq("id", resource_id).execute()
    if not r_res.data:
        raise HTTPException(status_code=404, detail="Không tìm thấy tài nguyên")

    folders_res = supabase_admin.table("library_folder").select("id, name").order("name").execute()
    folders = folders_res.data or []

    return templates.TemplateResponse(
        "admin/library_resource_edit.html",
        {
            "request": request,
            "resource": r_res.data[0],
            "folders": folders,
            "current_user": current_user,
            "admin": current_user,
        },
    )


@router.post("/resource/edit/{resource_id}")
def edit_resource_submit(
    resource_id: int,
    title: str = Form(...),
    resource_type: str = Form(...),
    url: str = Form(...),
    folder_id: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    current_user: dict = Depends(require_permission("library_files_edit")),
):
    clean_title = _require_non_empty(title, "Tiêu đề tài nguyên")
    clean_type = _require_non_empty(resource_type, "Loại tài nguyên")
    clean_url = _validate_resource_url(url)
    parsed_folder_id = _parse_optional_int(folder_id, "Thư mục")

    try:
        res = supabase_admin.table("library_resource").update({
            "title": clean_title,
            "folder_id": parsed_folder_id,
            "resource_type": clean_type,
            "url": clean_url,
            "description": description.strip() if description and description.strip() else None,
        }).eq("id", resource_id).execute()
        if not res.data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Không tìm thấy tài nguyên.")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Lỗi khi cập nhật tài nguyên #%s: %s", resource_id, e, exc_info=True)
        err_msg = str(e)
        if "23503" in err_msg or "foreign key" in err_msg.lower():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Thư mục không tồn tại.")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể cập nhật tài nguyên.")

    redirect_url = f"/admin/library?folder_id={parsed_folder_id}" if parsed_folder_id else "/admin/library"
    return RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)


@router.post("/resource/delete/{resource_id}")
def delete_resource(
    resource_id: int,
    current_user: dict = Depends(require_permission("library_files_delete")),
):
    try:
        r_res = supabase_admin.table("library_resource").delete().eq("id", resource_id).execute()
        if not r_res.data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Không tìm thấy tài nguyên.")
        folder_id = r_res.data[0].get("folder_id")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Lỗi khi xóa tài nguyên #%s: %s", resource_id, e, exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể xóa tài nguyên.")

    redirect_url = f"/admin/library?folder_id={folder_id}" if folder_id else "/admin/library"
    return RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)