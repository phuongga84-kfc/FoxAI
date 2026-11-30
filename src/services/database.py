import os
import re
import unicodedata
from datetime import datetime, timezone

from dotenv import load_dotenv
from pymongo import AsyncMongoClient
from bson import ObjectId
from bson.errors import InvalidId

load_dotenv()

uri = os.getenv("MONGODB_URI")
database_name = os.getenv("MONGODB_DATABASE", "foxlabs")

if not uri:
    raise RuntimeError("Chưa cấu hình MONGODB_URI trong .env")

client = AsyncMongoClient(uri)
database = client[database_name]


async def test_connection():
    """Kiểm tra FoxAI có kết nối được tới MongoDB không."""
    await client.admin.command("ping")
    print(f"Kết nối MongoDB thành công (database: {database_name}).")
    return True


async def find_students(class_id: str):
    """Ví dụ đọc tối đa 5 hồ sơ trong một lớp."""
    collection = database["students"]

    cursor = collection.find(
        {"classId": class_id},
        {
            "fullName": 1,
            "studentCode": 1,
            "_id": 0,
        },
    ).limit(5)

    return [student async for student in cursor]

async def get_students_by_class(class_id: str):
    try:
        class_object_id = ObjectId(class_id)
    except (InvalidId, TypeError):
        raise ValueError("ID lớp học không hợp lệ")

    cursor = database["students"].find(
        {"classId": class_object_id},
        {
            "_id": 0,
            "studentCode": 1,
            "fullName": 1,
            "dateOfBirth": 1,
        },
    )

    return [student async for student in cursor]


def _normalize_class_name(value: str) -> str:
    """Chuẩn hóa tên lớp/kênh và tên người, bỏ dấu và ký tự phân cách."""
    value = value.casefold().replace("đ", "d")
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]", "", value)


async def find_class_by_channel(channel_name: str):
    """Chỉ trả về lớp nếu tên kênh khớp duy nhất với tên lớp."""
    wanted_name = _normalize_class_name(channel_name)
    cursor = database["classrooms"].find({}, {"_id": 1, "name": 1})
    matches = [item async for item in cursor if _normalize_class_name(item.get("name", "")) == wanted_name]
    if len(matches) > 1:
        return None, "ambiguous"
    if not matches:
        return None, "missing"
    return matches[0], None


async def list_funds(class_id):
    return [item async for item in database["funds"].find({"classId": class_id}).sort("name", 1)]


async def list_fund_transactions(class_id, fund_ids, limit):
    cursor = database["fund_transactions"].find(
        {"classId": class_id, "fundId": {"$in": fund_ids}, "deletedAt": {"$exists": False}},
        {"fundId": 1, "occurredAt": 1, "type": 1, "amount": 1, "description": 1},
    ).sort([("occurredAt", -1), ("_id", -1)]).limit(limit)
    return [item async for item in cursor]


async def list_rounds(fund_id):
    return [item async for item in database["fund_rounds"].find({"fundId": fund_id}).sort("createdAt", -1)]


async def list_fund_context(class_id):
    """Load the available funds and collection-round state before intent selection."""
    funds = await list_funds(class_id)
    context = []
    for fund in funds:
        rounds = await list_rounds(fund["_id"])
        round_context = []
        for round_item in rounds:
            query = {"fundId": fund["_id"], "roundId": round_item["_id"], "classId": class_id}
            unpaid_count = await database["fund_payments"].count_documents({**query, "paid": False})
            payment_count = await database["fund_payments"].count_documents(query)
            round_context.append({
                "id": str(round_item["_id"]),
                "name": round_item.get("name", ""),
                "amount": round_item.get("amount", 0),
                "unpaidCount": unpaid_count,
                "paymentCount": payment_count,
                "open": unpaid_count > 0,
            })
        context.append({"id": str(fund["_id"]), "name": fund.get("name", ""), "rounds": round_context})
    return funds, context


async def add_fund_transaction(fund, transaction, discord_user):
    """Ghi giao dịch thủ công từ FoxAI vào cùng collection với website."""
    actor_name = discord_user.display_name or discord_user.name
    timestamp = datetime.now(timezone.utc)
    row = {
        "fundId": fund["_id"],
        "classId": fund["classId"],
        "type": transaction["type"],
        "amount": transaction["amount"],
        "description": transaction["description"],
        "occurredAt": transaction["occurredAt"],
        "actorName": actor_name,
        "approverName": actor_name,
        "actorSource": "FOXAI",
        "externalActorId": str(discord_user.id),
        "createdAt": timestamp,
        "updatedAt": timestamp,
    }
    result = await database["fund_transactions"].insert_one(row)
    row["_id"] = result.inserted_id
    return row


async def bulk_mark_paid(fund, round_item, payment_ids, discord_user):
    """Đóng các khoản chưa đóng, tạo một giao dịch thu duy nhất cho mỗi khoản."""
    from pymongo.errors import DuplicateKeyError

    actor_name = discord_user.display_name or discord_user.name
    payments = database["fund_payments"]
    transactions = database["fund_transactions"]
    results = {"paid": [], "already_paid": [], "failed": []}

    for payment_id in payment_ids:
        payment = await payments.find_one({
            "_id": ObjectId(payment_id),
            "fundId": fund["_id"],
            "roundId": round_item["_id"],
            "classId": fund["classId"],
        })
        if not payment:
            results["failed"].append({"id": payment_id, "reason": "Không còn thấy trạng thái đóng quỹ này."})
            continue
        if payment.get("paid"):
            results["already_paid"].append(payment)
            continue

        transaction = {
            "fundId": fund["_id"],
            "classId": fund["classId"],
            "type": "INCOME",
            "amount": payment["amount"],
            "description": f"{payment['studentName']} · {round_item['name']}",
            "occurredAt": datetime.now(timezone.utc),
            "actorName": actor_name,
            "approverName": actor_name,
            "actorSource": "FOXAI",
            "externalActorId": str(discord_user.id),
            "sourcePaymentId": payment["_id"],
            "createdAt": datetime.now(timezone.utc),
            "updatedAt": datetime.now(timezone.utc),
        }
        try:
            await transactions.insert_one(transaction)
        except DuplicateKeyError:
            # Giao dịch đã được tạo trước đó; hoàn tất trạng thái payment khi retry.
            pass
        except Exception as error:
            results["failed"].append({"id": payment_id, "reason": type(error).__name__})
            continue

        try:
            update = await payments.update_one(
                {"_id": payment["_id"], "paid": False},
                {"$set": {"paid": True, "paidAt": datetime.now(timezone.utc), "updatedAt": datetime.now(timezone.utc)}},
            )
            current = await payments.find_one({"_id": payment["_id"]})
            if current and current.get("paid"):
                results["paid" if update.modified_count else "already_paid"].append(current)
            else:
                results["failed"].append({"id": payment_id, "reason": "Không thể cập nhật trạng thái đã đóng."})
        except Exception as error:
            results["failed"].append({"id": payment_id, "reason": type(error).__name__})
    return results


async def get_students_for_channel(channel_name: str):
    """Tìm lớp theo tên kênh Discord rồi lấy danh sách sinh viên của lớp đó."""
    wanted_name = _normalize_class_name(channel_name)

    # Mongoose model ClassRoom (without explicit collection override) uses
    # the pluralized collection name "classrooms".
    class_cursor = database["classrooms"].find({}, {"_id": 1, "name": 1})
    classroom = None

    async for item in class_cursor:
        if _normalize_class_name(item.get("name", "")) == wanted_name:
            classroom = item
            break

    if classroom is None:
        return None, []

    student_cursor = database["students"].find(
        {"classId": classroom["_id"]},
        {
            "_id": 0,
            "studentCode": 1,
            "fullName": 1,
            "dateOfBirth": 1,
        },
    ).sort("studentCode", 1)

    return classroom["name"], [student async for student in student_cursor]


STUDENT_FIELDS = (
    "studentCode",
    "fullName",
    "dateOfBirth",
    "address",
    "phone",
    "email",
    "gender",
    "ethnicity",
    "position",
)
MAX_STUDENT_ROWS = 300


async def get_student_data_for_channel(channel_name: str, requested_fields):
    """Truy vấn riêng các trường được chọn, giới hạn số dòng đưa vào AI."""
    fields = [field for field in requested_fields if field in STUDENT_FIELDS]
    if not fields:
        fields = ["fullName"]

    wanted_name = _normalize_class_name(channel_name)
    class_cursor = database["classrooms"].find({}, {"_id": 1, "name": 1})
    classroom = None
    async for item in class_cursor:
        if _normalize_class_name(item.get("name", "")) == wanted_name:
            classroom = item
            break

    if classroom is None:
        return None, [], False

    projection = {field: 1 for field in fields}
    projection["_id"] = 0
    cursor = database["students"].find(
        {"classId": classroom["_id"]}, projection
    ).sort("studentCode", 1).limit(MAX_STUDENT_ROWS + 1)

    rows = [student async for student in cursor]
    truncated = len(rows) > MAX_STUDENT_ROWS
    return classroom["name"], rows[:MAX_STUDENT_ROWS], truncated

async def close_database():
    await client.close()
