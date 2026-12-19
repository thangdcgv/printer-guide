import logging
import os
import re
from xml.sax.saxutils import escape as xml_escape

from fastapi import APIRouter, Response

from app.config import supabase
from app.slug import build_guide_path

logger = logging.getLogger(__name__)

router = APIRouter(tags=["SEO"])

BASE_URL = (os.getenv("BASE_URL") or "https://printer-guide.onrender.com").strip().rstrip("/")
_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


@router.get("/robots.txt", response_class=Response)
def get_robots_txt():
    content = f"""User-agent: *
Allow: /
Disallow: /admin/
Disallow: /api/

Sitemap: {BASE_URL}/sitemap.xml
"""
    return Response(content=content, media_type="text/plain")


@router.get("/sitemap.xml", response_class=Response)
def get_sitemap():
    # 1. Các trang cố định (Static URLs)
    static_urls = [
        {"loc": f"{BASE_URL}/", "priority": "1.0", "changefreq": "daily"},
        {"loc": f"{BASE_URL}/warranty/list", "priority": "0.8", "changefreq": "weekly"},
    ]

    xml_parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]

    # 2. Ghép các trang cố định
    for url in static_urls:
        xml_parts.append(
            f"""    <url>
        <loc>{xml_escape(url['loc'])}</loc>
        <changefreq>{xml_escape(url['changefreq'])}</changefreq>
        <priority>{xml_escape(url['priority'])}</priority>
    </url>"""
        )

    # 3. Lấy động danh sách bài viết công khai từ Supabase
    try:
        res = (
            supabase.table("guide")
            .select("id, title, created_at")
            .eq("is_active", True)
            .order("id", desc=True)
            .execute()
        )
        for item in res.data or []:
            guide_id = item.get("id")
            if not guide_id:
                continue
            guide_url = f"{BASE_URL}{build_guide_path(guide_id, item.get('title'))}"
            created_at = str(item.get("created_at") or "").strip()
            lastmod_tag = ""
            if _DATE_PREFIX_RE.match(created_at):
                lastmod_tag = f"\n        <lastmod>{xml_escape(created_at[:10])}</lastmod>"
            xml_parts.append(
                f"""    <url>
        <loc>{xml_escape(guide_url)}</loc>{lastmod_tag}
        <changefreq>monthly</changefreq>
        <priority>0.7</priority>
    </url>"""
            )
    except Exception as e:
        logger.warning("⚠️ Không thể lấy bài viết động cho sitemap: %s", e)

    xml_parts.append("</urlset>")
    sitemap_content = "\n".join(xml_parts)

    return Response(
        content=sitemap_content,
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=3600"},
    )