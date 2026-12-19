import re
import unicodedata
from typing import Optional, Tuple

_GUIDE_REF_RE = re.compile(r"^([1-9]\d*)(?:-(.+))?$")


def slugify_vi(text: Optional[str], max_length: int = 80) -> str:
    """Chuyển tiêu đề tiếng Việt thành slug URL an toàn (a-z, 0-9, dấu gạch ngang)."""
    if not text:
        return ""
    s = unicodedata.normalize("NFD", str(text))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("đ", "d").replace("Đ", "d").lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")

    if len(s) > max_length:
        cut = s[:max_length]
        s = cut.rsplit("-", 1)[0] if "-" in cut else cut
    return s.strip("-")


def build_guide_path(guide_id: int, title: Optional[str] = "") -> str:
    """Sinh đường dẫn canonical /guide/{id}-{slug} (fallback /guide/{id} nếu tiêu đề rỗng)."""
    slug = slugify_vi(title)
    return f"/guide/{guide_id}-{slug}" if slug else f"/guide/{guide_id}"


def parse_guide_ref(guide_ref: str) -> Tuple[Optional[int], Optional[str]]:
    """Tách guide_id từ path param '120' hoặc '120-tieu-de'."""
    match = _GUIDE_REF_RE.fullmatch((guide_ref or "").strip())
    if not match:
        return None, None
    return int(match.group(1)), match.group(2)