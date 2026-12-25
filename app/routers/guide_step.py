import html
import logging
import re
from typing import List, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from app.config import templates
from app.database import supabase_admin
from app.routers.permissions import can_modify_guide, require_permission
from app.services.storage_service import delete_image_from_supabase, upload_image_to_supabase

_require_guide_edit = require_permission("library_guide_edit")

logger = logging.getLogger(__name__)

MAX_STEP_IMAGES = 20
MAX_REORDER_STEPS = 500
URL_PATTERN = re.compile(r'(https?://[^\s<>"\']+)', re.IGNORECASE)
CONTROL_OR_SPACE_RE = re.compile(r"[\s\x00-\x1f\x7f]")
DOWNLOAD_EXTS = (".exe", ".zip", ".rar", ".7z", ".pdf", ".msi", ".dmg", ".pkg", ".iso", ".bin", ".apk")
GENERIC_FILENAMES = {"view", "edit", "open", "download", "file", "d", "uc", "index", "watch"}
YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}


class ReorderRequest(BaseModel):
    guide_id: Optional[int] = None
    ordered_ids: List[int]


router = APIRouter(
    prefix="/admin",
    tags=["Guide Steps"],
    dependencies=[Depends(_require_guide_edit)],
)


def _is_active_flag(raw: Optional[str]) -> bool:
    return (raw or "").strip().lower() in ("true", "on", "1")


def _normalize_image_urls(raw_imgs) -> List[str]:
    if isinstance(raw_imgs, list):
        return [str(u).strip() for u in raw_imgs if u and str(u).strip()]
    if isinstance(raw_imgs, str) and raw_imgs.strip():
        return [u.strip() for u in raw_imgs.split(",") if u.strip()]
    return []


def _safe_delete_image(url: str):
    if not url:
        return
    try:
        delete_image_from_supabase(url)
    except Exception as e:
        logger.warning(f"Không thể xóa ảnh trên Storage ({url}): {e}")


def _check_guide_permission(
    guide_id: int,
    user: dict,
    select_fields: str = "created_by",
    action: str = "edit",
) -> dict:
    """Kiểm tra quyền chỉnh sửa/xóa các bước của bài viết theo RBAC + chính chủ."""
    res = supabase_admin.table("guide").select(select_fields).eq("id", guide_id).limit(1).execute()
    if not res.data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Không tìm thấy bài viết.")

    guide_row = res.data[0]

    # CHỐT BẢO MẬT: Không cho user thường xóa bước lớn/bước con của bài người khác
    if action == "delete":
        user_id = user.get("id") if isinstance(user, dict) else None
        owner_id = guide_row.get("created_by")
        is_owner = user_id is not None and owner_id is not None and str(owner_id) == str(user_id)
        if not is_owner:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bạn chỉ có quyền xóa bước trong bài viết do chính mình tạo.",
            )

    if not can_modify_guide(guide_row.get("created_by"), user, action=action):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bạn không có quyền thao tác với bài viết này.")
    return guide_row


def _verify_step_belongs_to_guide(step_id: int, guide_id: int) -> dict:
    res = (
        supabase_admin.table("guide_step")
        .select("*")
        .eq("id", step_id)
        .eq("guide_id", guide_id)
        .limit(1)
        .execute()
    )
    if not res.data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bước hướng dẫn không thuộc bài viết này.")
    return res.data[0]


def _verify_sub_step_belongs_to_guide(sub_step_id: int, guide_id: int) -> dict:
    res = supabase_admin.table("guide_sub_steps").select("*").eq("id", sub_step_id).limit(1).execute()
    if not res.data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Không tìm thấy bước con.")
    sub = res.data[0]
    _verify_step_belongs_to_guide(sub["step_id"], guide_id)
    return sub


def auto_linkify(text):
    """Escape HTML toàn bộ text thường và URL trước khi sinh thẻ <a> (chống Stored XSS)."""
    if not text:
        return ""

    text = str(text)
    parts = URL_PATTERN.split(text)
    result = []

    for part in parts:
        if not part:
            continue
        if URL_PATTERN.fullmatch(part):
            trailing = ""
            url_body = part
            while url_body and url_body[-1] in ".,;:!?)":
                if url_body[-1] == ")" and url_body.count("(") >= url_body.count(")"):
                    break
                trailing = url_body[-1] + trailing
                url_body = url_body[:-1]

            try:
                parsed = urlparse(url_body)
                host_lower = (parsed.hostname or "").lower()
            except ValueError:
                parsed = None
                host_lower = ""

            if parsed and parsed.scheme in ("http", "https") and host_lower:
                path_lower = parsed.path.lower()
                filename = parsed.path.rstrip("/").split("/")[-1]
                is_download = (
                    path_lower.endswith(DOWNLOAD_EXTS)
                    or "drive.google.com" in host_lower
                    or "mediafire.com" in host_lower
                )

                if is_download:
                    name = filename.rsplit(".", 1)[0] if "." in filename else filename
                    if path_lower.endswith(DOWNLOAD_EXTS) and name and name.lower() not in GENERIC_FILENAMES:
                        match_model = re.match(r"^(PX[^\s_]+|[A-Z0-9\-]+)", name, re.I)
                        label = match_model.group(1).upper() if match_model else "File tải"
                    else:
                        label = "File tải"
                    link_title = "Tải xuống"
                elif host_lower in YOUTUBE_HOSTS:
                    label = "YouTube"
                    link_title = "Xem video"
                else:
                    label = "Mở liên kết"
                    link_title = "Mở liên kết"

                safe_url = html.escape(url_body, quote=True)
                safe_label = html.escape(label)
                result.append(
                    f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer" '
                    'style="display: inline-flex; max-width: 100%; align-items: center; gap: 6px; background: #f8fafc; '
                    'border: 1px solid #cbd5e1; padding: 4px 10px; border-radius: 6px; font-size: 0.78rem; '
                    'color: #2563eb; text-decoration: none; margin: 2px 0; font-weight: 500; word-break: break-all;" '
                    f'title="{link_title}">'
                    '<svg width="13" height="13" style="flex-shrink:0;" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">'
                    '<path stroke-linecap="round" stroke-linejoin="round" d="M13.828 10.172a4 4 0 00-5.656 0l-4 4a4 4 0 105.656 5.656l1.102-1.101m-.758-4.899a4 4 0 005.656 0l4-4a4 4 0 00-5.656-5.656l-1.1 1.1"/></svg>'
                    f'<span>{safe_url}</span>'
                    f'<span style="color: #64748b; font-weight: 600; flex-shrink:0;">({safe_label})</span></a>'
                )
                if trailing:
                    result.append(html.escape(trailing))
            else:
                result.append(html.escape(part))
        else:
            result.append(html.escape(part))

    return "".join(result)


def validate_url(url: Optional[str], field_name: str) -> Optional[str]:
    """Kiểm tra tính hợp lệ của 1 URL đơn."""
    if not url:
        return None
    cleaned_url = str(url).strip()
    if not cleaned_url:
        return None
    if len(cleaned_url) > 2048 or CONTROL_OR_SPACE_RE.search(cleaned_url):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Trường '{field_name}' không hợp lệ (quá dài hoặc chứa ký tự không hợp lệ).",
        )
    try:
        parsed = urlparse(cleaned_url)
        host = parsed.hostname or ""
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Trường '{field_name}' không hợp lệ. URL phải bắt đầu bằng http:// hoặc https://",
        )
    if (
        parsed.scheme not in ("http", "https")
        or not host
        or host == "..."
        or ("." not in host and host != "localhost")
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Trường '{field_name}' không hợp lệ. URL phải bắt đầu bằng http:// hoặc https://",
        )
    return cleaned_url


def validate_url_list(urls: List[str], field_name: str = "Đường dẫn ảnh") -> List[str]:
    """Kiểm tra tính hợp lệ của danh sách URL và loại bỏ trùng lặp."""
    validated_urls = []
    seen = set()
    for url in urls:
        if not isinstance(url, str):
            continue
        cleaned = validate_url(url, field_name)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            validated_urls.append(cleaned)
    return validated_urls


def get_sub_steps_batch(step_ids: List[int]) -> dict:
    """Lấy tất cả sub-steps cho danh sách step_ids trong 1 truy vấn duy nhất."""
    if not step_ids:
        return {}
    try:
        response = (
            supabase_admin.table("guide_sub_steps")
            .select("*")
            .in_("step_id", step_ids)
            .order("sub_order", desc=False)
            .order("id")
            .execute()
        )
        sub_steps_map = {sid: [] for sid in step_ids}
        for sub in (response.data or []):
            sub_steps_map.setdefault(sub["step_id"], []).append(sub)
        return sub_steps_map
    except Exception as e:
        logger.error(f"Lỗi lấy danh sách bước con batch: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể tải danh sách bước con.",
        )


# =====================================================
# BƯỚC LỚN (GUIDE STEPS)
# =====================================================

@router.get("/guide-step", response_class=HTMLResponse)
def list_guide_steps(
    request: Request,
    guide_id: Optional[int] = None,
    current_user: dict = Depends(_require_guide_edit),
):
    if not guide_id or guide_id <= 0:
        return RedirectResponse(url="/admin/guide", status_code=status.HTTP_303_SEE_OTHER)

    # 1. Kiểm tra quyền và lấy thông tin bài hướng dẫn trong 1 truy vấn duy nhất
    guide = _check_guide_permission(guide_id, current_user, select_fields="*")

    # 2. Lấy danh sách các bước thuộc bài hướng dẫn (ổn định thứ tự bằng id khi trùng step_number)
    steps_res = (
        supabase_admin.table("guide_step")
        .select("*")
        .eq("guide_id", guide_id)
        .order("step_number")
        .order("id")
        .execute()
    )
    steps = steps_res.data or []

    # 3. Lấy tập trung sub_steps cho toàn bộ các steps trong 1 truy vấn duy nhất
    step_ids = [step["id"] for step in steps]
    sub_steps_map = get_sub_steps_batch(step_ids)

    for step in steps:
        step["sub_steps"] = sub_steps_map.get(step["id"], [])
        # Giữ nguyên content/note thô cho form sửa và data-step; chỉ xuất HTML sang trường riêng
        step["content_html"] = auto_linkify(step.get("content"))
        step["note_html"] = auto_linkify(step.get("note"))

        for sub in step["sub_steps"]:
            sub["content_html"] = auto_linkify(sub.get("content"))
            sub["note_html"] = auto_linkify(sub.get("note"))

    return templates.TemplateResponse(
        "guide_steps.html",
        {
            "request": request,
            "user": current_user,
            "guide": guide,
            "steps": steps,
            "perms": {
                "edit_steps": True,
                "delete_steps": bool(
                    current_user.get("id") is not None
                    and guide.get("created_by") is not None
                    and str(guide.get("created_by")) == str(current_user.get("id"))
                ),
            },
        },
    )


@router.post("/guide-step/reorder")
def reorder_guide_steps(
    payload: ReorderRequest,
    current_user: dict = Depends(_require_guide_edit),
):
    if not payload.ordered_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Danh sách bước trống.")
    if len(payload.ordered_ids) > MAX_REORDER_STEPS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Số lượng bước vượt quá giới hạn ({MAX_REORDER_STEPS}).",
        )
    if len(payload.ordered_ids) != len(set(payload.ordered_ids)):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Danh sách bước có ID bị trùng lặp.")

    try:
        rows = (
            supabase_admin.table("guide_step")
            .select("id, guide_id")
            .in_("id", payload.ordered_ids)
            .execute()
            .data
            or []
        )
        if len(rows) != len(payload.ordered_ids):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tồn tại bước hướng dẫn không hợp lệ.")

        guide_ids = {r["guide_id"] for r in rows}
        if len(guide_ids) != 1:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Các bước không thuộc cùng một bài viết.")

        resolved_guide_id = next(iter(guide_ids))
        if payload.guide_id is not None and payload.guide_id != resolved_guide_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="guide_id không khớp với dữ liệu bước.")

        _check_guide_permission(resolved_guide_id, current_user)

        all_steps = (
            supabase_admin.table("guide_step")
            .select("id")
            .eq("guide_id", resolved_guide_id)
            .execute()
            .data
            or []
        )
        all_step_ids = {r["id"] for r in all_steps}
        if all_step_ids != set(payload.ordered_ids):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Danh sách bước đã thay đổi, vui lòng tải lại trang trước khi sắp xếp.",
            )

        for index, step_id in enumerate(payload.ordered_ids, start=1):
            supabase_admin.table("guide_step").update(
                {"step_number": index}
            ).eq("id", step_id).eq("guide_id", resolved_guide_id).execute()

        return {"success": True, "message": "Cập nhật thứ tự thành công"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Lỗi sắp xếp các bước: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể sắp xếp các bước.")


@router.post("/guide-step/add/{guide_id}")
async def add_guide_step(
    request: Request,
    guide_id: int,
    step_number: int = Form(..., ge=1),
    title: str = Form(..., min_length=2, max_length=255),
    content: Optional[str] = Form(None),
    note: Optional[str] = Form(None),
    video_url: Optional[str] = Form(None),
    download_url: Optional[str] = Form(None),
    is_active: Optional[str] = Form(None),
    image_files: List[UploadFile] = File(None),
    current_user: dict = Depends(_require_guide_edit),
):
    _check_guide_permission(guide_id, current_user)

    form_data = await request.form()
    manual_image_urls = form_data.getlist("image_url")

    clean_title = title.strip()
    if len(clean_title) < 2:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tiêu đề không hợp lệ.")

    # 1. Validate toàn bộ URL và số lượng ảnh TRƯỚC khi upload
    validated_manual_urls = validate_url_list(manual_image_urls, "Đường dẫn ảnh")
    validated_video_url = validate_url(video_url, "Đường dẫn Video")
    validated_download_url = validate_url(download_url, "Đường dẫn Tải xuống")

    valid_files = [f for f in (image_files or []) if f and f.filename]
    if len(validated_manual_urls) + len(valid_files) > MAX_STEP_IMAGES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Mỗi bước chỉ được lưu tối đa {MAX_STEP_IMAGES} ảnh.",
        )

    # 2. Upload ảnh mới lên Supabase Storage (dọn file đã upload nếu có lỗi giữa chừng)
    uploaded_urls = []
    try:
        for file in valid_files:
            url = await upload_image_to_supabase(file, folder="steps")
            uploaded_urls.append(url)
    except Exception as e:
        for u in uploaded_urls:
            _safe_delete_image(u)
        logger.error(f"Lỗi upload ảnh bước lớn (guide_id={guide_id}): {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể tải ảnh lên hệ thống.",
        )

    # 3. Gom và loại trùng URL (giữ nguyên thứ tự)
    final_image_urls = list(dict.fromkeys(validated_manual_urls + uploaded_urls))

    try:
        # Tự động đẩy lùi các bước cũ nếu trùng hoặc lớn hơn step_number
        existing_steps = (
            supabase_admin.table("guide_step")
            .select("id, step_number")
            .eq("guide_id", guide_id)
            .gte("step_number", step_number)
            .order("step_number", desc=True)
            .execute()
        )
        if existing_steps.data:
            for s in existing_steps.data:
                supabase_admin.table("guide_step").update(
                    {"step_number": s["step_number"] + 1}
                ).eq("id", s["id"]).eq("guide_id", guide_id).execute()

        step_data = {
            "guide_id": guide_id,
            "step_number": step_number,
            "title": clean_title,
            "content": content.strip() if content and content.strip() else None,
            "note": note.strip() if note and note.strip() else None,
            "image_urls": final_image_urls,
            "video_url": validated_video_url,
            "download_url": validated_download_url,
            "is_active": _is_active_flag(is_active),
        }

        supabase_admin.table("guide_step").insert(step_data).execute()
        return RedirectResponse(url=f"/admin/guide-step?guide_id={guide_id}", status_code=status.HTTP_303_SEE_OTHER)
    except Exception as e:
        for u in uploaded_urls:
            _safe_delete_image(u)
        logger.error(f"Lỗi thêm bước lớn (guide_id={guide_id}): {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể thêm bước lớn.")


@router.post("/guide-step/add")
async def add_guide_step_fallback(
    request: Request,
    guide_id: int = Form(...),
    step_number: int = Form(..., ge=1),
    title: str = Form(..., min_length=2, max_length=255),
    content: Optional[str] = Form(None),
    note: Optional[str] = Form(None),
    video_url: Optional[str] = Form(None),
    download_url: Optional[str] = Form(None),
    is_active: Optional[str] = Form(None),
    image_files: List[UploadFile] = File(None),
    current_user: dict = Depends(_require_guide_edit),
):
    return await add_guide_step(
        request=request,
        guide_id=guide_id,
        step_number=step_number,
        title=title,
        content=content,
        note=note,
        video_url=video_url,
        download_url=download_url,
        is_active=is_active,
        image_files=image_files,
        current_user=current_user,
    )


@router.post("/guide-step/{step_id}/update/{guide_id}")
async def update_guide_step(
    request: Request,
    step_id: int,
    guide_id: int,
    step_number: int = Form(..., ge=1),
    title: str = Form(..., min_length=2, max_length=255),
    content: Optional[str] = Form(None),
    note: Optional[str] = Form(None),
    video_url: Optional[str] = Form(None),
    download_url: Optional[str] = Form(None),
    is_active: Optional[str] = Form(None),
    image_files: List[UploadFile] = File(None),
    current_user: dict = Depends(_require_guide_edit),
):
    _check_guide_permission(guide_id, current_user)

    form_data = await request.form()
    manual_image_urls = form_data.getlist("image_url")

    clean_title = title.strip()
    if len(clean_title) < 2:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tiêu đề không hợp lệ.")

    # 1. Xác minh step thuộc đúng guide_id & lấy danh sách ảnh cũ
    old_step = _verify_step_belongs_to_guide(step_id, guide_id)
    old_image_urls = _normalize_image_urls(old_step.get("image_urls"))

    # 2. Validate toàn bộ URL và số lượng ảnh TRƯỚC khi upload
    validated_manual_urls = validate_url_list(manual_image_urls, "Đường dẫn ảnh")
    validated_video_url = validate_url(video_url, "Đường dẫn Video")
    validated_download_url = validate_url(download_url, "Đường dẫn Tải xuống")

    valid_files = [f for f in (image_files or []) if f and f.filename]
    if len(validated_manual_urls) + len(valid_files) > MAX_STEP_IMAGES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Mỗi bước chỉ được lưu tối đa {MAX_STEP_IMAGES} ảnh.",
        )

    # 3. Upload các file ảnh mới (rollback nếu lỗi giữa chừng)
    uploaded_urls = []
    try:
        for file in valid_files:
            url = await upload_image_to_supabase(file, folder="steps")
            uploaded_urls.append(url)
    except Exception as e:
        for u in uploaded_urls:
            _safe_delete_image(u)
        logger.error(f"Lỗi upload ảnh khi cập nhật bước lớn #{step_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể tải ảnh lên hệ thống.",
        )

    final_image_urls = list(dict.fromkeys(validated_manual_urls + uploaded_urls))

    step_data = {
        "step_number": step_number,
        "title": clean_title,
        "content": content.strip() if content and content.strip() else None,
        "note": note.strip() if note and note.strip() else None,
        "image_urls": final_image_urls,
        "video_url": validated_video_url,
        "download_url": validated_download_url,
        "is_active": _is_active_flag(is_active),
    }

    try:
        supabase_admin.table("guide_step").update(step_data).eq("id", step_id).eq("guide_id", guide_id).execute()
        for img_url in set(old_image_urls) - set(final_image_urls):
            _safe_delete_image(img_url)
        return RedirectResponse(url=f"/admin/guide-step?guide_id={guide_id}", status_code=status.HTTP_303_SEE_OTHER)
    except Exception as e:
        for u in uploaded_urls:
            _safe_delete_image(u)
        logger.error(f"Lỗi cập nhật bước lớn #{step_id}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể cập nhật bước lớn.")


@router.post("/guide-step/{step_id}/delete")
def delete_guide_step(
    step_id: int,
    guide_id: int = Form(...),
    current_user: dict = Depends(_require_guide_edit),
):
    _check_guide_permission(guide_id, current_user, action="delete")
    old_step = _verify_step_belongs_to_guide(step_id, guide_id)
    step_images = _normalize_image_urls(old_step.get("image_urls"))

    try:
        # 1. Thu thập ảnh của các bước nhỏ trước khi xóa
        sub_res = supabase_admin.table("guide_sub_steps").select("image_url").eq("step_id", step_id).execute()
        sub_step_images = [sub["image_url"] for sub in (sub_res.data or []) if sub.get("image_url")]

        # 2. Xóa bản ghi trong Database (bước con trước -> bước lớn sau)
        supabase_admin.table("guide_sub_steps").delete().eq("step_id", step_id).execute()
        supabase_admin.table("guide_step").delete().eq("id", step_id).eq("guide_id", guide_id).execute()

        # 3. Dọn ảnh trên Storage (lỗi Storage không làm trả HTTP 500 giả)
        for img_url in set(step_images + sub_step_images):
            _safe_delete_image(img_url)

        return RedirectResponse(url=f"/admin/guide-step?guide_id={guide_id}", status_code=status.HTTP_303_SEE_OTHER)
    except Exception as e:
        logger.error(f"Lỗi xóa bước lớn #{step_id}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể xóa bước lớn.")


# =====================================================
# BƯỚC CON (SUB-STEPS)
# =====================================================

@router.post("/{step_id}/sub-steps/add")
async def add_sub_step(
    step_id: int,
    guide_id: int = Form(...),
    sub_order: int = Form(..., ge=1),
    content: str = Form(...),
    note: Optional[str] = Form(None),
    image_file: Optional[UploadFile] = File(None),
    image_url: Optional[str] = Form(None),
    current_user: dict = Depends(_require_guide_edit),
):
    _check_guide_permission(guide_id, current_user)
    _verify_step_belongs_to_guide(step_id, guide_id)

    clean_content = content.strip()
    if not clean_content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Nội dung ý nhỏ không được để trống.")

    # 1. Validate URL (nếu không tải file) rồi mới upload file ảnh
    has_new_file = bool(image_file and image_file.filename)
    clean_image_url = (
        None
        if has_new_file
        else validate_url(image_url, "Đường dẫn ảnh ý nhỏ")
    )
    uploaded_new_url = None
    if has_new_file:
        try:
            uploaded_new_url = await upload_image_to_supabase(image_file, folder="sub_steps")
            clean_image_url = uploaded_new_url
        except Exception as e:
            logger.error(f"Lỗi upload ảnh bước con (step_id={step_id}): {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Không thể tải ảnh lên hệ thống.",
            )

    sub_data = {
        "step_id": step_id,
        "sub_order": sub_order,
        "content": clean_content,
        "note": note.strip() if note and note.strip() else None,
        "image_url": clean_image_url,
    }

    try:
        supabase_admin.table("guide_sub_steps").insert(sub_data).execute()
        return RedirectResponse(url=f"/admin/guide-step?guide_id={guide_id}", status_code=status.HTTP_303_SEE_OTHER)
    except Exception as e:
        if uploaded_new_url:
            _safe_delete_image(uploaded_new_url)
        logger.error(f"Lỗi thêm bước con (step_id={step_id}): {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể thêm bước con.")


@router.post("/sub-steps/{sub_id}/update")
async def update_sub_step(
    sub_id: int,
    guide_id: int = Form(...),
    sub_order: int = Form(..., ge=1),
    content: str = Form(...),
    note: Optional[str] = Form(None),
    image_file: Optional[UploadFile] = File(None),
    image_url: Optional[str] = Form(None),
    current_user: dict = Depends(_require_guide_edit),
):
    _check_guide_permission(guide_id, current_user)

    clean_content = content.strip()
    if not clean_content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Nội dung ý nhỏ không được để trống.")

    old_sub = _verify_sub_step_belongs_to_guide(sub_id, guide_id)
    old_image_url = old_sub.get("image_url")

    has_new_file = bool(image_file and image_file.filename)
    clean_image_url = (
        None
        if has_new_file
        else validate_url(image_url, "Đường dẫn ảnh ý nhỏ")
    )
    uploaded_new_url = None
    if has_new_file:
        try:
            uploaded_new_url = await upload_image_to_supabase(image_file, folder="sub_steps")
            clean_image_url = uploaded_new_url
        except Exception as e:
            logger.error(f"Lỗi upload ảnh khi cập nhật bước con #{sub_id}: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Không thể tải ảnh lên hệ thống.",
            )

    sub_data = {
        "sub_order": sub_order,
        "content": clean_content,
        "note": note.strip() if note and note.strip() else None,
        "image_url": clean_image_url,
    }

    try:
        supabase_admin.table("guide_sub_steps").update(sub_data).eq("id", sub_id).eq("step_id", old_sub["step_id"]).execute()
        if old_image_url and old_image_url != clean_image_url:
            _safe_delete_image(old_image_url)
        return RedirectResponse(url=f"/admin/guide-step?guide_id={guide_id}", status_code=status.HTTP_303_SEE_OTHER)
    except Exception as e:
        if uploaded_new_url:
            _safe_delete_image(uploaded_new_url)
        logger.error(f"Lỗi cập nhật bước con #{sub_id}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể cập nhật bước con.")


@router.post("/sub-steps/{sub_step_id}/delete")
def delete_sub_step(
    sub_step_id: int,
    guide_id: int = Form(...),
    current_user: dict = Depends(_require_guide_edit),
):
    _check_guide_permission(guide_id, current_user, action="delete")
    old_sub = _verify_sub_step_belongs_to_guide(sub_step_id, guide_id)
    image_url = old_sub.get("image_url")

    try:
        supabase_admin.table("guide_sub_steps").delete().eq("id", sub_step_id).eq("step_id", old_sub["step_id"]).execute()
        if image_url:
            _safe_delete_image(image_url)
        return RedirectResponse(url=f"/admin/guide-step?guide_id={guide_id}", status_code=status.HTTP_303_SEE_OTHER)
    except Exception as e:
        logger.error(f"Lỗi xóa bước con #{sub_step_id}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Không thể xóa bước con.")