import re
import time
import traceback
from datetime import datetime, timezone

from bson import ObjectId

from services.database import (
    _normalize_class_name,
    add_fund_transaction,
    bulk_mark_paid,
    database,
    find_class_by_channel,
    list_funds,
    list_rounds,
)
from services.gemini import VIETNAM_TZ, plan_fund_action

PENDING_TTL_SECONDS = 5 * 60
pending_actions = {}
draft_actions = {}


def _key(message):
    return (message.guild.id, message.channel.id, message.author.id)


def _is_write_request(text):
    lowered = text.casefold()
    return any(term in lowered for term in (
        "quỹ", "giao dịch", "đợt đóng", "đóng đợt", "đóng quỹ", "đã đóng",
        "đánh dấu đã đóng", "đã nộp", "chưa đóng", "chưa nộp", "thu quỹ", "chi quỹ", "khoản thu", "khoản chi",
    ))


def _confirmation(text):
    normalized = _normalize_class_name(text)
    return normalized in {"xacnhan", "dongy", "confirm", "yes"}


def _cancellation(text):
    normalized = _normalize_class_name(text)
    return normalized in {"huy", "huybo", "cancel", "no"}


def _find_named(items, name):
    wanted = _normalize_class_name(name)
    if not wanted:
        return []
    return [item for item in items if _normalize_class_name(item.get("name", "")) == wanted]


def _money(value):
    return f"{int(value):,}".replace(",", ".")


def _parse_amount(value):
    digits = re.sub(r"[^0-9]", "", str(value or ""))
    if not digits:
        return None
    amount = int(digits)
    return amount if 1 <= amount <= 1_000_000_000_000 else None


def _parse_datetime(value):
    if not value:
        return datetime.now(timezone.utc)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=VIETNAM_TZ)
    return parsed.astimezone(timezone.utc)


def _format_time(value):
    return value.astimezone(VIETNAM_TZ).strftime("%H:%M %d/%m/%Y")


async def _reply_lines(message, lines, limit=1850):
    chunks = []
    current = ""
    for line in lines:
        if current and len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = ""
        current += ("\n" if current else "") + line
    if current:
        chunks.append(current)
    if chunks:
        await message.reply(chunks[0])
        for chunk in chunks[1:]:
            await message.channel.send(chunk)


async def handle_fund_message(message, prompt):
    """Handle only supported fund write actions; returns whether it replied."""
    if message.guild is None:
        return False

    key = _key(message)
    now = time.time()
    pending = pending_actions.get(key)
    draft = draft_actions.get(key)
    for store in (pending_actions, draft_actions):
        for expired_key in [entry_key for entry_key, entry in store.items() if entry_key != key and entry["expires_at"] <= now]:
            store.pop(expired_key, None)
    if pending and pending["expires_at"] <= now:
        pending_actions.pop(key, None)
        pending = None
        if _confirmation(prompt):
            await message.reply("Yêu cầu xác nhận đã hết hạn sau 5 phút. Bạn hãy gửi lại thao tác để xem trước lần nữa.")
            return True

    if pending:
        if _cancellation(prompt):
            pending_actions.pop(key, None)
            await message.reply("Đã hủy thao tác quỹ, chưa có dữ liệu nào được ghi.")
            return True
        if not _confirmation(prompt):
            await message.reply("Bạn còn thao tác quỹ đang chờ xác nhận. Hãy trả lời `xác nhận` hoặc `hủy` trước nhé.")
            return True
        pending_actions.pop(key, None)
        await _execute_pending(message, pending)
        return True

    if draft and draft["expires_at"] <= now:
        draft_actions.pop(key, None)
        draft = None
        if _is_write_request(prompt):
            await message.reply("Thông tin thao tác quỹ đã hết hạn. Bạn hãy gửi lại yêu cầu đầy đủ nhé.")
            return True
    if not draft and not _is_write_request(prompt):
        return False

    try:
        plan = await plan_fund_action(prompt, draft.get("data") if draft else None)
    except Exception as error:
        print("FoxAI fund intent error:", repr(error))
        traceback.print_exc()
        await message.reply("FoxAI chưa phân tích được yêu cầu quỹ. Bạn thử ghi rõ lại loại thao tác nhé.")
        return True

    if plan.get("action") == "NONE":
        if draft:
            await message.reply("Mình chưa nhận ra thông tin bạn muốn bổ sung cho thao tác quỹ đang soạn. Bạn ghi lại thao tác hoặc nhắc rõ tên quỹ giúp mình nhé.")
            return True
        return False

    if draft and plan.get("action") == "NONE":
        plan["action"] = draft["data"].get("action")
    plan["action"] = plan.get("action") or (draft or {}).get("data", {}).get("action")
    draft_actions.pop(key, None)

    classroom, class_error = await find_class_by_channel(message.channel.name)
    if class_error == "ambiguous":
        await message.reply("Tên phòng này khớp với nhiều lớp trên website nên mình chưa thể thao tác quỹ an toàn.")
        return True
    if not classroom:
        await message.reply(f"Chưa tìm thấy lớp duy nhất khớp với phòng #{message.channel.name}.")
        return True

    funds = await list_funds(classroom["_id"])
    if plan.get("action") == "LIST_FUNDS":
        if not funds:
            await message.reply(f"Lớp {classroom['name']} hiện chưa có quỹ nào.")
        else:
            await _reply_lines(message, [f"Các quỹ của lớp {classroom['name']}:"] + [f"• {fund['name']}" for fund in funds])
        return True
    if plan.get("action") == "LIST_UNPAID":
        return await _list_unpaid(message, classroom, funds, plan)

    fund_matches = _find_named(funds, plan.get("fund_name", ""))
    if len(fund_matches) > 1:
        draft_actions[key] = {"data": plan, "expires_at": now + PENDING_TTL_SECONDS}
        await message.reply("Có nhiều quỹ trùng tên. Bạn hãy đổi tên quỹ trên website để phân biệt rồi thử lại.")
        return True
    if not fund_matches:
        if plan.get("fund_name"):
            plan["fund_name"] = ""
            draft_actions[key] = {"data": plan, "expires_at": now + PENDING_TTL_SECONDS}
            await message.reply(f"Không tìm thấy quỹ trong lớp {classroom['name']}. Bạn gửi lại đúng tên quỹ để mình tiếp tục nhé.")
            return True
        plan["action"] = plan.get("action") or (draft or {}).get("data", {}).get("action")
        draft_actions[key] = {"data": plan, "expires_at": now + PENDING_TTL_SECONDS}
        await message.reply("Bạn muốn thao tác với quỹ nào? Hãy nhắn tên quỹ để mình tiếp tục.")
        return True
    fund = fund_matches[0]

    if plan["action"] == "ADD_TRANSACTION":
        return await _prepare_transaction(message, key, classroom, fund, plan, now)
    if plan["action"] == "BULK_MARK_PAID":
        return await _prepare_bulk_payment(message, key, classroom, fund, plan, now)
    return False


async def _list_unpaid(message, classroom, funds, plan):
    requested_fund = str(plan.get("fund_name", "")).strip()
    if requested_fund:
        fund_matches = _find_named(funds, requested_fund)
        if len(fund_matches) != 1:
            await message.reply("Không tìm thấy duy nhất quỹ đó trong lớp. Bạn kiểm tra lại tên quỹ nhé.")
            return True
        selected_funds = fund_matches
    else:
        selected_funds = funds

    requested_round = str(plan.get("round_name", "")).strip()
    all_round_matches = []
    rounds_by_fund = []
    for fund in selected_funds:
        rounds = await list_rounds(fund["_id"])
        rounds_by_fund.append((fund, rounds))
        if requested_round:
            all_round_matches.extend((fund, item) for item in _find_named(rounds, requested_round))

    if requested_round:
        if len(all_round_matches) != 1:
            await message.reply("Tên đợt đóng không khớp duy nhất. Hãy nêu thêm tên quỹ hoặc kiểm tra lại tên đợt.")
            return True
        rounds_by_fund = [(all_round_matches[0][0], [all_round_matches[0][1]])]

    total = 0
    lines = [f"Sinh viên chưa đóng quỹ lớp {classroom['name']}:"]
    for fund, rounds in rounds_by_fund:
        for round_item in rounds:
            payments = [item async for item in database["fund_payments"].find({
                "fundId": fund["_id"],
                "roundId": round_item["_id"],
                "classId": classroom["_id"],
                "paid": False,
            }).sort("studentCode", 1)]
            if not payments:
                continue
            total += len(payments)
            lines.append(f"**{fund['name']} · {round_item['name']}** ({len(payments)} người):")
            lines.extend(f"• {item['studentCode']} · {item['studentName']} — {_money(item['amount'])} đ" for item in payments)

    if not total:
        await message.reply("Không có sinh viên nào đang còn khoản quỹ chưa đóng trong phạm vi đã chọn.")
        return True
    lines.insert(1, f"Tổng cộng: {total} khoản chưa đóng.")
    await _reply_lines(message, lines)
    return True


async def _prepare_transaction(message, key, classroom, fund, plan, now):
    missing = []
    if plan.get("transaction_type") not in {"INCOME", "EXPENSE"}:
        missing.append("loại thu hay chi")
    amount = _parse_amount(plan.get("amount"))
    if amount is None:
        missing.append("số tiền")
    description = str(plan.get("description", "")).strip()
    if not description:
        missing.append("nội dung giao dịch")
    if missing:
        draft_actions[key] = {"data": plan, "expires_at": now + PENDING_TTL_SECONDS}
        await message.reply("Bạn bổ sung giúp mình: " + ", ".join(missing) + ". Có thể nhắn gộp trong một tin.")
        return True

    try:
        occurred_at = _parse_datetime(plan.get("occurred_at"))
    except (TypeError, ValueError):
        draft_actions[key] = {"data": plan, "expires_at": now + PENDING_TTL_SECONDS}
        await message.reply("Ngày giờ chưa rõ định dạng. Bạn gửi theo dạng `29/11/2026 21:30` nhé.")
        return True

    transaction = {
        "type": plan["transaction_type"],
        "amount": amount,
        "description": description[:250],
        "occurredAt": occurred_at,
    }
    action = {
        "kind": "transaction",
        "class_id": str(classroom["_id"]),
        "fund_id": str(fund["_id"]),
        "transaction": transaction,
    }
    pending_actions[key] = {"action": action, "expires_at": now + PENDING_TTL_SECONDS}
    kind = "Thu" if transaction["type"] == "INCOME" else "Chi"
    await message.reply(
        f"**Xem lại giao dịch**\nLớp: {classroom['name']}\nQuỹ: {fund['name']}\n"
        f"Loại: {kind}\nSố tiền: {_money(amount)} đ\nNội dung: {transaction['description']}\n"
        f"Thời gian: {_format_time(occurred_at)}\n\nTrả lời `xác nhận` để ghi hoặc `hủy` để bỏ."
    )
    return True


async def _prepare_bulk_payment(message, key, classroom, fund, plan, now):
    round_matches = _find_named(await list_rounds(fund["_id"]), plan.get("round_name", ""))
    if len(round_matches) != 1:
        if not plan.get("round_name"):
            draft_actions[key] = {"data": plan, "expires_at": now + PENDING_TTL_SECONDS}
            await message.reply("Bạn cho mình tên đợt đóng quỹ cần cập nhật nhé.")
        elif not round_matches:
            plan["round_name"] = ""
            draft_actions[key] = {"data": plan, "expires_at": now + PENDING_TTL_SECONDS}
            await message.reply(f"Không tìm thấy đợt trong quỹ {fund['name']}. Bạn gửi lại đúng tên đợt để mình tiếp tục nhé.")
        else:
            await message.reply("Có nhiều đợt trùng tên trong quỹ này. Hãy đổi tên đợt trên website để phân biệt.")
        return True
    round_item = round_matches[0]
    refs = [str(value).strip() for value in plan.get("student_refs", []) if str(value).strip()]
    if not refs:
        draft_actions[key] = {"data": plan, "expires_at": now + PENDING_TTL_SECONDS}
        await message.reply("Bạn nêu rõ mã sinh viên hoặc họ tên những người cần đánh dấu đã đóng nhé.")
        return True

    payments = [item async for item in database["fund_payments"].find({
        "fundId": fund["_id"], "roundId": round_item["_id"], "classId": classroom["_id"],
    }).sort("studentCode", 1)]
    selected = {}
    unresolved = []
    ambiguous = []
    for ref in refs:
        normalized = _normalize_class_name(ref)
        matches = [item for item in payments if normalized in {
            _normalize_class_name(item.get("studentCode", "")),
            _normalize_class_name(item.get("studentName", "")),
        }]
        if not matches:
            unresolved.append(ref)
        elif len(matches) > 1:
            ambiguous.append(ref)
        else:
            selected[str(matches[0]["_id"])] = matches[0]
    if unresolved or ambiguous:
        lines = []
        if unresolved:
            lines.append("Không tìm thấy: " + ", ".join(unresolved))
        if ambiguous:
            lines.append("Tên bị trùng, hãy dùng mã sinh viên: " + ", ".join(ambiguous))
        plan["student_refs"] = []
        draft_actions[key] = {"data": plan, "expires_at": now + PENDING_TTL_SECONDS}
        await message.reply("\n".join(lines) + ". Chưa có ai được cập nhật. Bạn gửi lại mã sinh viên hoặc tên đã sửa để tiếp tục.")
        return True

    unpaid = [item for item in selected.values() if not item.get("paid")]
    already_paid = [item for item in selected.values() if item.get("paid")]
    if not unpaid:
        await message.reply(f"{len(already_paid)} sinh viên được nêu đã đóng đợt này rồi; không cần cập nhật thêm.")
        return True
    pending_actions[key] = {
        "action": {
            "kind": "bulk_payment",
            "class_id": str(classroom["_id"]),
            "fund_id": str(fund["_id"]),
            "round_id": str(round_item["_id"]),
            "payment_ids": [str(item["_id"]) for item in unpaid],
            "already_paid_count": len(already_paid),
        },
        "expires_at": now + PENDING_TTL_SECONDS,
    }
    lines = [f"• {item['studentCode']} · {item['studentName']} — {_money(item['amount'])} đ" for item in unpaid]
    if already_paid:
        lines.append(f"({len(already_paid)} người trong yêu cầu đã đóng, sẽ được bỏ qua.)")
    await _reply_lines(message, [
        "**Xem trước đóng quỹ hàng loạt**",
        f"Lớp: {classroom['name']} · Quỹ: {fund['name']} · Đợt: {round_item['name']}",
        f"Sẽ đánh dấu {len(unpaid)} sinh viên:",
        *lines,
        "Trả lời `xác nhận` để cập nhật hoặc `hủy` để bỏ.",
    ])
    return True


async def _execute_pending(message, pending):
    action = pending["action"]
    try:
        classroom, class_error = await find_class_by_channel(message.channel.name)
        if class_error or not classroom or str(classroom["_id"]) != action["class_id"]:
            await message.reply("Lớp của thao tác xem trước không còn khớp với tên phòng. Chưa có thay đổi nào được ghi.")
            return
        fund = await database["funds"].find_one({"_id": ObjectId(action["fund_id"]), "classId": classroom["_id"]})
        if not fund:
            await message.reply("Không còn tìm thấy quỹ đã xem trước. Chưa có thay đổi nào được ghi.")
            return

        if action["kind"] == "transaction":
            await add_fund_transaction(fund, action["transaction"], message.author)
            await message.reply("Đã ghi giao dịch vào sổ quỹ.")
            return

        round_item = await database["fund_rounds"].find_one({
            "_id": ObjectId(action["round_id"]),
            "fundId": fund["_id"],
            "classId": classroom["_id"],
        })
        if not round_item:
            await message.reply("Không còn tìm thấy đợt đóng đã xem trước. Chưa có thay đổi nào được ghi.")
            return
        results = await bulk_mark_paid(fund, round_item, action["payment_ids"], message.author)
        paid = len(results["paid"])
        already_paid = len(results["already_paid"])
        failed = len(results["failed"])
        summary = f"Đã cập nhật {paid} sinh viên."
        if already_paid:
            summary += f" {already_paid} người đã đóng nên được bỏ qua."
        if failed:
            summary += f" {failed} người chưa cập nhật được: " + "; ".join(
                item["id"] + " (" + item["reason"] + ")" for item in results["failed"]
            )
        await message.reply(summary)
    except Exception as error:
        print("FoxAI fund write error:", repr(error))
        await message.reply("FoxAI gặp lỗi khi ghi quỹ. Hãy kiểm tra lại trạng thái trên website trước khi gửi lại yêu cầu.")
