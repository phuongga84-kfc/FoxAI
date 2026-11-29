import json

from google import genai

from config.settings import (
    GEMINI_API_KEY,
    GEMINI_FALLBACK_MODEL,
    GEMINI_SECONDARY_MODEL,
    MODEL,
    SYSTEM_INSTRUCTION
)

client = genai.Client(
    api_key=GEMINI_API_KEY
)

_active_model = MODEL


def _configured_models():
    return list(dict.fromkeys(
        model.strip()
        for model in (MODEL, GEMINI_FALLBACK_MODEL, GEMINI_SECONDARY_MODEL)
        if model and model.strip()
    ))


def _model_order():
    models = _configured_models()
    return [_active_model] + [model for model in models if model != _active_model]


async def _with_model_fallback(operation):
    global _active_model
    last_error = None

    for model in _model_order():
        try:
            result = await operation(model)
            if model != _active_model:
                print(f"Gemini chuyển sang model dự phòng: {model}")
            _active_model = model
            return result
        except Exception as error:
            last_error = error
            print(f"Gemini model {model} gặp lỗi: {type(error).__name__}")

    raise RuntimeError("Tất cả Gemini model đã cấu hình đều thất bại.") from last_error


class ChatSession:
    def __init__(self, model):
        self.model = model
        self.chat = client.aio.chats.create(
            model=model,
            config={"system_instruction": SYSTEM_INSTRUCTION},
        )

    async def send_message(self, prompt):
        return await self.chat.send_message(prompt)


def create_chat(model=None):
    return ChatSession(model or _active_model)


async def send_message(chat, prompt):
    async def send_with_model(model):
        session = chat if chat.model == model else create_chat(model)
        response = await session.send_message(prompt)
        return response, session

    response, active_chat = await _with_model_fallback(send_with_model)

    return response.text or "Gemini không trả về nội dung.", active_chat


async def plan_student_fields(prompt):
    """Chọn các trường cần lấy trước khi truy vấn, theo schema cho phép."""
    allowed_fields = [
        "studentCode",
        "fullName",
        "dateOfBirth",
        "address",
        "phone",
        "email",
        "gender",
        "ethnicity",
        "position",
    ]
    schema = {
        "type": "OBJECT",
        "properties": {
            "needs_student_data": {"type": "BOOLEAN"},
            "all_fields": {"type": "BOOLEAN"},
            "fields": {
                "type": "ARRAY",
                "items": {"type": "STRING", "enum": allowed_fields},
            },
        },
        "required": ["needs_student_data", "all_fields", "fields"],
    }
    planning_prompt = f"""
Phân tích yêu cầu sau để xác định dữ liệu sinh viên tối thiểu cần đọc từ database.
Chỉ được chọn trường trong danh sách: {", ".join(allowed_fields)}.
Nếu người dùng yêu cầu toàn bộ thông tin/trường, đặt all_fields=true.
Nếu lọc hoặc so sánh theo một trường, phải chọn trường dùng làm điều kiện và
thêm fullName để xác định những sinh viên phù hợp. Nếu chỉ cần tên, chỉ chọn
fullName. Nếu cần ngày sinh, chọn dateOfBirth và fullName.
Nếu yêu cầu không liên quan dữ liệu sinh viên, needs_student_data=false.
Chỉ phân tích yêu cầu, không thực hiện truy vấn và không đoán dữ liệu.

Yêu cầu người dùng:
{prompt}
"""
    response = await _with_model_fallback(
        lambda model: client.aio.models.generate_content(
            model=model,
            contents=planning_prompt,
            config={
                "response_mime_type": "application/json",
                "response_schema": schema,
                "temperature": 0,
            },
        )
    )
    plan = json.loads(response.text or "{}")
    selected = [field for field in plan.get("fields", []) if field in allowed_fields]

    if plan.get("all_fields"):
        selected = allowed_fields
    else:
        lowered = prompt.casefold()
        required_fields = []
        if any(term in lowered for term in (
            "ngày sinh", "sinh năm", "tuổi", "trước ngày", "sau ngày",
            "trên ngày", "lớn hơn", "nhỏ hơn", ">", "<",
        )):
            required_fields.extend(("fullName", "dateOfBirth"))
        if any(term in lowered for term in ("mã sv", "mã sinh viên", "studentcode")):
            required_fields.extend(("fullName", "studentCode"))
        if any(term in lowered for term in ("giới tính", "nam nữ", "nữ", "nam")):
            required_fields.extend(("fullName", "gender"))
        if any(term in lowered for term in ("lọc", "tìm", "liệt kê", "danh sách", "những người", "những bạn")):
            required_fields.append("fullName")
        selected = list(dict.fromkeys(selected + required_fields))

    needs_student_data = bool(plan.get("needs_student_data"))
    if needs_student_data and not selected:
        selected = ["fullName"]

    return needs_student_data, selected
