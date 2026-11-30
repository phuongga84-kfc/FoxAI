import json
from datetime import datetime, timedelta, timezone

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

VIETNAM_TZ = timezone(timedelta(hours=7))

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


async def generate_structured(prompt, schema, validate):
    async def generate(model):
        response = await client.aio.models.generate_content(
            model=model,
            contents=prompt,
            config={"response_mime_type": "application/json", "response_schema": schema, "temperature": 0},
        )
        return validate(json.loads(response.text or "null"))

    return await _with_model_fallback(generate)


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


async def plan_fund_action(prompt, prior_draft=None, fund_context=None):
    """Trích xuất yêu cầu quỹ thành dữ liệu có cấu trúc; không tự ghi database."""
    schema = {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "enum": ["NONE", "LIST_FUNDS", "LIST_TRANSACTIONS", "CHECK_UNUSUAL_TRANSACTIONS", "LIST_UNPAID", "ANNOUNCE_UNPAID", "ADD_TRANSACTION", "BULK_MARK_PAID", "DELETE_REQUEST"]},
            "fund_name": {"type": "STRING"},
            "round_name": {"type": "STRING"},
            "transaction_type": {"type": "STRING", "enum": ["INCOME", "EXPENSE", "UNKNOWN"]},
            "amount": {"type": "STRING"},
            "description": {"type": "STRING"},
            "occurred_at": {"type": "STRING"},
            "deadline": {"type": "STRING"},
            "student_refs": {"type": "ARRAY", "items": {"type": "STRING"}},
        },
        "required": ["action", "fund_name", "round_name", "transaction_type", "amount", "description", "occurred_at", "deadline", "student_refs"],
    }
    prior_draft_json = json.dumps(prior_draft or dict(), ensure_ascii=False)
    planning_prompt = f"""
Phân loại yêu cầu FoxAI quản lý quỹ và chỉ trích xuất dữ liệu, KHÔNG thực hiện thao tác.
Trước khi phân tích, dùng danh sách quỹ/đợt bên dưới làm dữ liệu chuẩn. Chọn chính xác tên từ danh sách, không tự bịa tên.
Nếu yêu cầu đóng quỹ không chỉ rõ đợt và danh sách có đúng một đợt open=true trong quỹ phù hợp, chọn đợt đó.
Chọn LIST_FUNDS khi người dùng hỏi tên/các quỹ đang có trong lớp.
Chọn CHECK_UNUSUAL_TRANSACTIONS khi người dùng hỏi có giao dịch bất thường, đáng ngờ hoặc khoản tiền nào cao khác thường không, kể cả khi đang trả lời danh sách giao dịch.
Chỉ chọn LIST_TRANSACTIONS khi người dùng muốn xem sổ hoặc liệt kê giao dịch mà không yêu cầu phân tích. Với hai thao tác đọc này, để trống fund_name nếu người dùng không nêu tên quỹ và không lấy tên quỹ từ bản nháp ghi dữ liệu.
Chọn LIST_UNPAID khi người dùng hỏi danh sách người chưa đóng/nộp quỹ.
Chọn ANNOUNCE_UNPAID khi người dùng muốn đăng thông báo/nhắc những người chưa đóng quỹ theo hạn; lấy hạn đóng thành YYYY-MM-DD.
Chỉ chọn ADD_TRANSACTION khi người dùng muốn ghi khoản thu/chi vào quỹ.
Chỉ chọn BULK_MARK_PAID khi người dùng muốn xác nhận đã thu tiền cho một danh sách sinh viên trong một đợt.
Chọn DELETE_REQUEST khi người dùng muốn xóa quỹ, giao dịch hoặc dữ liệu đóng quỹ; không có thao tác xóa nào được thực hiện.
Không chọn bulk chỉ vì người dùng hỏi ai đã đóng/chưa đóng. Trường hợp khác chọn NONE.
Trích xuất đúng tên quỹ và tên đợt nếu có. transaction_type là INCOME cho khoản thu, EXPENSE cho khoản chi, UNKNOWN nếu chưa rõ.
amount là số tiền quy đổi sang VND, dạng chuỗi chỉ gồm chữ số (ví dụ 200k thành 200000, 1,5 triệu thành 1500000); nếu không có thì để chuỗi rỗng.
Các câu ngắn như “Mua hoa 200k” là khoản EXPENSE, nội dung “Mua hoa”; câu như “Thu tiền áo 50k” là khoản INCOME. Không đòi người dùng phải nói “ghi giao dịch”.
occurred_at là thời điểm ISO-8601 nếu người dùng nêu, nếu không thì để chuỗi rỗng.
Thời gian hiện tại ở Việt Nam là {datetime.now(VIETNAM_TZ).isoformat(timespec="minutes")}.
student_refs giữ đúng các mã sinh viên hoặc tên đầy đủ/tên rút gọn mà người dùng nhắc đến, kể cả một tên riêng như “Lan”; không tự thêm sinh viên. Việc đối chiếu tên một phần sẽ do ứng dụng làm và yêu cầu người dùng chọn/xác nhận các kết quả.
description là nội dung giao dịch; nếu không có thì để chuỗi rỗng.
Nếu có dữ liệu yêu cầu trước đó, hãy gộp thông tin mới với dữ liệu đó, giữ lại trường cũ khi tin nhắn mới chỉ bổ sung một phần. Tin nhắn mới nhất có ưu tiên khi sửa một trường.
Chỉ trả JSON phù hợp schema, không đoán trường còn thiếu.

Dữ liệu đang thu thập: {prior_draft_json}
Các quỹ và đợt hiện có trong lớp (JSON): {json.dumps(fund_context or [], ensure_ascii=False)}
Tin nhắn mới: {prompt}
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
    raw_result = json.loads(response.text or "{}")
    if not isinstance(raw_result, dict):
        raw_result = {}

    # Treat model output as untrusted input. Some model responses can encode
    # enum values or list members as objects even with a response schema.
    raw_action = raw_result.get("action")
    if isinstance(raw_action, dict):
        raw_action = next((raw_action[key] for key in ("value", "name", "action") if isinstance(raw_action.get(key), str)), None)
    allowed_actions = {"LIST_FUNDS", "LIST_TRANSACTIONS", "CHECK_UNUSUAL_TRANSACTIONS", "LIST_UNPAID", "ANNOUNCE_UNPAID", "ADD_TRANSACTION", "BULK_MARK_PAID", "DELETE_REQUEST", "NONE"}
    action = raw_action.strip().upper() if isinstance(raw_action, str) else "NONE"
    if action not in allowed_actions:
        action = "NONE"

    raw_transaction_type = raw_result.get("transaction_type")
    if isinstance(raw_transaction_type, dict):
        raw_transaction_type = raw_transaction_type.get("value") or raw_transaction_type.get("name")
    transaction_type = raw_transaction_type.strip().upper() if isinstance(raw_transaction_type, str) else "UNKNOWN"
    if transaction_type not in {"INCOME", "EXPENSE", "UNKNOWN"}:
        transaction_type = "UNKNOWN"

    def text_field(name):
        value = raw_result.get(name, "")
        if isinstance(value, (str, int, float)):
            return str(value).strip()
        if isinstance(value, dict):
            for key in ("value", "name", "text"):
                if isinstance(value.get(key), (str, int, float)):
                    return str(value[key]).strip()
        return ""

    refs = raw_result.get("student_refs", [])
    if not isinstance(refs, list):
        refs = []
    safe_refs = []
    for ref in refs:
        if isinstance(ref, str):
            value = ref.strip()
        elif isinstance(ref, dict):
            value = next((ref[key].strip() for key in ("studentCode", "student_code", "fullName", "name", "value") if isinstance(ref.get(key), str) and ref[key].strip()), "")
        else:
            value = ""
        if value and value not in safe_refs:
            safe_refs.append(value)

    result = {
        "action": action,
        "fund_name": text_field("fund_name"),
        "round_name": text_field("round_name"),
        "transaction_type": transaction_type,
        "amount": text_field("amount"),
        "description": text_field("description"),
        "occurred_at": text_field("occurred_at"),
        "deadline": text_field("deadline"),
        "student_refs": safe_refs,
    }
    if prior_draft and action not in {"LIST_TRANSACTIONS", "CHECK_UNUSUAL_TRANSACTIONS"}:
        if result.get("action") == "NONE":
            result["action"] = prior_draft.get("action", "NONE")
        for field in ("fund_name", "round_name", "amount", "description", "occurred_at", "deadline"):
            if not result.get(field):
                result[field] = prior_draft.get(field, "")
        if result.get("transaction_type") == "UNKNOWN":
            result["transaction_type"] = prior_draft.get("transaction_type", "UNKNOWN")
        prior_refs = prior_draft.get("student_refs", [])
        if not isinstance(prior_refs, list):
            prior_refs = []
        combined_refs = []
        for ref in prior_refs + result["student_refs"]:
            if isinstance(ref, str) and ref.strip() and ref not in combined_refs:
                combined_refs.append(ref.strip())
        result["student_refs"] = combined_refs
    return result
