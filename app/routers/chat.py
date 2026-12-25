import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from app.services.ai_service import search_guides_and_answer

router = APIRouter(prefix="/api/chat", tags=["AI Chatbot"])
logger = logging.getLogger(__name__)

class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=500)

# Danh sách từ khóa nhận diện
SALES_KEYWORDS = ["mua", "bán", "báo giá", "giá bao nhiêu", "đặt mua", "mua hàng", "tư vấn mua"]
TECH_KEYWORDS = ["kỹ thuật", "gặp thợ", "sửa chữa", "bảo hành", "lắp đặt", "liên hệ", "sdt", "số điện thoại", "zalo", "sửa"]

@router.post("")
def chat_bot_endpoint(payload: ChatRequest):
    user_msg = payload.message.strip()
    if not user_msg:
        raise HTTPException(status_code=400, detail="Tin nhắn không được để trống")
    
    msg_lower = user_msg.lower()

    # 1. Nhận diện nhu cầu MUA HÀNG / BÁO GIÁ
    if any(kw in msg_lower for kw in SALES_KEYWORDS):
        reply = (
            "Dạ, để nhận báo giá và tư vấn đặt mua máy in, bạn vui lòng liên hệ bộ phận Bán hàng Đại Thành:"
        )
        return {
            "success": True,
            "reply": reply,
            "sources": [
                {"title": "Tư vấn bán hàng 01 · 0908 762 316", "url": "https://zalo.me/0908762316"},
                {"title": "Tư vấn bán hàng 02 · 0902 724 806", "url": "https://zalo.me/0902724806"},
            ],
        }

    # 2. Nhận diện nhu cầu HỖ TRỢ KỸ THUẬT / BẢO HÀNH
    if any(kw in msg_lower for kw in TECH_KEYWORDS) and ("sdt" in msg_lower or "sửa" in msg_lower or "gặp" in msg_lower or "liên hệ" in msg_lower or "zalo" in msg_lower or "bảo hành" in msg_lower):
        reply = (
            "Dạ, bạn có thể kết nối trực tiếp với Đội ngũ Kỹ thuật Đại Thành để được hỗ trợ:"
        )
        return {
            "success": True,
            "reply": reply,
            "sources": [
                {"title": "Kỹ thuật lắp đặt · 0795 570 380", "url": "https://zalo.me/0795570380"},
                {"title": "Sửa chữa & bảo hành · 0795 570 381", "url": "https://zalo.me/0795570381"},
            ],
        }

    # 3. Nếu không phải từ khóa liên hệ -> Tra cứu tài liệu bằng AI như bình thường
    try:
        result = search_guides_and_answer(user_msg)
        return {"success": True, **result}
    except Exception:
        logger.exception("Lỗi xử lý tin nhắn chatbot.")
        return {
            "success": False,
            "reply": "Xin lỗi, hiện không thể tìm tài liệu hoặc tạo phản hồi. Vui lòng thử lại sau.",
            "sources": [],
        }