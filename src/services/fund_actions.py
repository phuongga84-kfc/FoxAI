import re
import time
import traceback
from datetime import date, datetime, timezone

import discord
from bson import ObjectId

from services.database import (
    _normalize_class_name,
    add_fund_transaction,
    bulk_mark_paid,
    database,
    find_class_by_channel,
    list_fund_context,
    list_rounds,
)
from services.gemini import VIETNAM_TZ, plan_fund_action

PENDING_TTL_SECONDS = 5 * 60
FUND_MAINTENANCE_REPLY = "Bạn mở mục Quỹ lớp trên website FoxLabs để sửa hoặc xóa giao dịch nhé. Khoản thu tự tạo được quản lý trong tab Đợt đóng quỹ."
draft_actions = {}
payment_name_confirmations = {}


def _key(message):
    return (message.guild.id, message.channel.id, message.author.id)


def has_pending_fund_action(message):
    key = _key(message)
    return key in draft_actions or key in payment_name_confirmations


def _is_write_request(text):
    lowered = text.casefold()
    return any(term in lowered for term in (
        "quỹ", "giao dịch", "đợt đóng", "đóng đợt", "đóng quỹ", "đã đóng",
        "đánh dấu đã đóng", "đã nộp", "chưa đóng", "chưa nộp", "thu quỹ", "chi quỹ", "khoản thu", "khoản chi",
        "mua ", "chi ", "thu ", "xóa", "xoá", "xoa", "delete", "gỡ giao dịch",
        "thông báo", "thong bao", "nhắc", "nhac", "trước ngày", "truoc ngay",
    ))


def is_fund_maintenance_request(text):
    lowered = text.casefold()
    asks_delete = any(term in lowered for term in ("xóa", "xoá", "xoa", "delete", "gỡ"))
    mentions_fund = any(term in lowered for term in ("quỹ", "giao dịch", "khoản", "đợt đóng", "đóng quỹ"))
    asks_edit = re.search(r"\b(?:sửa|chỉnh sửa|sua|edit)\s+(?:(?:giúp|hộ|lại)\s+)*(?:giao dịch|giao dich|khoản thu|khoản chi)\b", lowered)
    return bool(asks_edit or (asks_delete and mentions_fund))


def _is_unpaid_announcement_request(text):
    lowered = text.casefold()
    wants_notice = any(term in lowered for term in ("thông báo", "thong bao", "nhắc", "nhac"))
    about_dues = any(term in lowered for term in ("chưa đóng", "chua dong", "đóng quỹ", "dong quy", "đợt đóng"))
    return wants_notice and about_dues


def _find_named(items, name):
    wanted = _normalize_class_name(name)
    if not wanted:
        return []
    exact = [item for item in items if _normalize_class_name(item.get("name", "")) == wanted]
    if exact:
        return exact
    return [
        item for item in items
        if wanted in _normalize_class_name(item.get("name", ""))
        or _normalize_class_name(item.get("name", "")) in wanted
    ]


def _money(value):
    return f"{int(value):,}".replace(",", ".")


def _parse_amount(value):
    raw = str(value or "").strip().casefold().replace("đồng", "").replace("đ", "")
    normalized = _normalize_class_name(raw)
    multiplier = 1
    if normalized.endswith("trieu") or normalized.endswith("tr") or normalized.endswith("m"):
        multiplier = 1_000_000
        raw = re.sub(r"(?i)\s*(triệu|tr|m)\s*$", "", raw)
    elif normalized.endswith("nghin") or normalized.endswith("ngan") or normalized.endswith("k"):
        multiplier = 1_000
        raw = re.sub(r"(?i)\s*(nghìn|ngàn|k)\s*$", "", raw)

    number = re.sub(r"[^0-9.,]", "", raw)
    if not number:
        return None
    if multiplier > 1 and ("," in number or "." in number):
        amount = int(float(number.replace(",", ".")) * multiplier)
    else:
        digits = re.sub(r"[^0-9]", "", number)
        amount = int(digits) if digits else 0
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


def _positive_confirmation(text):
    return _normalize_class_name(text) in {"dung", "dungroi", "ok", "xacnhan", "chuan", "phaidung"}


def _negative_confirmation(text):
    return _normalize_class_name(text) in {"khong", "sai", "khongdung", "huy", "huybo"}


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
        await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none())
        for chunk in chunks[1:]:
            await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())


async def handle_fund_message(message, prompt):
    """Handle supported fund requests and return whether the bot replied."""
    if message.guild is None:
        return False

    if is_fund_maintenance_request(prompt):
        await message.reply(FUND_MAINTENANCE_REPLY)
        return True

    key = _key(message)
    now = time.time()
    match_confirmation = payment_name_confirmations.get(key)
    if match_confirmation and match_confirmation["expires_at"] <= now:
        payment_name_confirmations.pop(key, None)
        match_confirmation = None
        await message.reply("Xác nhận tên sinh viên đã hết hạn. Bạn gửi lại yêu cầu đóng quỹ nhé.")
        return True
    if match_confirmation:
        if _positive_confirmation(prompt):
            payment_name_confirmations.pop(key, None)
            return await _apply_payment_selection(message, match_confirmation)
        if _negative_confirmation(prompt):
            payment_name_confirmations.pop(key, None)
            await message.reply("Đã hủy cập nhật; chưa có trạng thái đóng quỹ nào thay đổi.")
            return True
        normalized_prompt = _normalize_class_name(prompt)
        selected = [
            person for person in match_confirmation["students"]
            if _normalize_class_name(person["studentCode"]) in normalized_prompt
        ]
        if selected:
            payment_name_confirmations.pop(key, None)
            match_confirmation["students"] = selected
            return await _apply_payment_selection(message, match_confirmation)
        codes = ", ".join(person["studentCode"] for person in match_confirmation["students"])
        await message.reply(f"Bạn trả lời `đúng` để chọn cả danh sách, hoặc gửi các mã sinh viên cần chọn trong số này: {codes}.")
        return True

    draft = draft_actions.get(key)
    for expired_key in [entry_key for entry_key, entry in draft_actions.items() if entry_key != key and entry["expires_at"] <= now]:
        draft_actions.pop(expired_key, None)

    if draft and draft["expires_at"] <= now:
        draft_actions.pop(key, None)
        draft = None
        if _is_write_request(prompt):
            await message.reply("Thông tin thao tác quỹ đã hết hạn. Bạn hãy gửi lại yêu cầu đầy đủ nhé.")
            return True
    if not draft and not _is_write_request(prompt):
        return False

    classroom, class_error = await find_class_by_channel(message.channel.name)
    if class_error == "ambiguous":
        await message.reply("Tên phòng này khớp với nhiều lớp trên website nên mình chưa thể thao tác quỹ an toàn.")
        return True
    if not classroom:
        await message.reply(f"Chưa tìm thấy lớp duy nhất khớp với phòng #{message.channel.name}.")
        return True
    funds, fund_context = await list_fund_context(classroom["_id"])

    try:
        plan = await plan_fund_action(prompt, draft.get("data") if draft else None, fund_context)
    except Exception as error:
        print("FoxAI fund intent error:", repr(error))
        traceback.print_exc()
        await message.reply("FoxAI chưa phân tích được yêu cầu quỹ. Bạn thử ghi rõ lại loại thao tác nhé.")
        return True

    if _is_unpaid_announcement_request(prompt):
        plan["action"] = "ANNOUNCE_UNPAID"
        plan["deadline"] = plan.get("deadline") or (
            _deadline_from_prompt(prompt).isoformat() if _deadline_from_prompt(prompt) else ""
        )

    if plan.get("action") == "NONE":
        if draft:
            await message.reply("Mình chưa nhận ra thông tin bạn muốn bổ sung cho thao tác quỹ đang soạn. Bạn ghi lại thao tác hoặc nhắc rõ tên quỹ giúp mình nhé.")
            return True
        return False

    if plan.get("action") == "DELETE_REQUEST":
        await message.reply(FUND_MAINTENANCE_REPLY)
        return True

    if plan["action"] == "ANNOUNCE_UNPAID":
        draft_actions.pop(key, None)
        return await _list_unpaid(message, classroom, funds, plan, announce=True)

    if plan["action"] not in {"ADD_TRANSACTION", "BULK_MARK_PAID"}:
        await message.reply("Mình chưa xác định được thao tác quỹ. Bạn diễn đạt lại giúp mình nhé.")
        return True
    draft_actions.pop(key, None)

    if plan["action"] == "BULK_MARK_PAID":
        fund, round_item, reason = _resolve_bulk_target(funds, fund_context, plan)
        if reason:
            await message.reply(reason)
            return True
        return await _prepare_bulk_payment(message, key, classroom, fund, round_item, plan, now)

    fund_matches = _find_named(funds, plan.get("fund_name", ""))
    if not plan.get("fund_name") and len(funds) == 1:
        fund_matches = funds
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
        return await _prepare_transaction(message, key, classroom, fund, plan, now, prompt)
    return False


def _resolve_bulk_target(funds, fund_context, plan):
    if not funds:
        return None, None, "Lớp này chưa có quỹ nào."

    requested_fund = str(plan.get("fund_name", "")).strip()
    fund_matches = _find_named(funds, requested_fund) if requested_fund else []
    selected_funds = fund_matches if fund_matches else funds
    if requested_fund and not fund_matches and len(funds) == 1:
        selected_funds = funds

    context_by_id = {
        str(fund["_id"]): fund_state
        for fund, fund_state in zip(funds, fund_context)
    }
    round_options = []
    for fund in selected_funds:
        state = context_by_id.get(str(fund["_id"]), {})
        for round_state in state.get("rounds", []):
            round_options.append((fund, round_state))

    requested_round = str(plan.get("round_name", "")).strip()
    round_matches = [
        (fund, item) for fund, item in round_options
        if requested_round and _find_named([item], requested_round)
    ]
    if len(round_matches) == 1:
        fund, state = round_matches[0]
        return fund, {"_id": ObjectId(state["id"]), "name": state["name"]}, None

    amount = _parse_amount(plan.get("amount"))
    open_options = [(fund, item) for fund, item in round_options if item.get("open")]
    if amount is not None:
        matching_amounts = [(fund, item) for fund, item in open_options if int(item.get("amount", 0)) == amount]
        if matching_amounts:
            open_options = matching_amounts
    if len(open_options) == 1:
        fund, state = open_options[0]
        return fund, {"_id": ObjectId(state["id"]), "name": state["name"]}, None

    if len(round_matches) > 1:
        candidates = round_matches
    else:
        candidates = open_options
    if len(candidates) > 1:
        labels = [f"{fund['name']} · {item['name']} ({_money(item['amount'])} đ)" for fund, item in candidates]
        return None, None, "Có nhiều đợt đang mở; hãy nêu rõ quỹ/đợt. Các lựa chọn: " + "; ".join(labels)
    if len(round_options) == 1:
        fund, state = round_options[0]
        return fund, {"_id": ObjectId(state["id"]), "name": state["name"]}, None
    return None, None, "Không tìm thấy đợt đang mở duy nhất. Hãy ghi rõ tên quỹ hoặc đợt đóng."


async def _list_unpaid(message, classroom, funds, plan, announce=False):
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
    unpaid_rows = []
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
            unpaid_rows.extend((fund, round_item, payment) for payment in payments)
            lines.append(f"**{fund['name']} · {round_item['name']}** ({len(payments)} người):")
            lines.extend(f"• {item['studentCode']} · {item['studentName']} — {_money(item['amount'])} đ" for item in payments)

    if not total:
        await message.reply("Không có sinh viên nào đang còn khoản quỹ chưa đóng trong phạm vi đã chọn.")
        return True
    lines.insert(1, f"Tổng cộng: {total} khoản chưa đóng.")
    await _reply_lines(message, lines)
    if announce:
        deadline = _parse_deadline(plan.get("deadline")) or _deadline_from_prompt(message.content)
        if not deadline:
            await message.reply("Mình đã liệt kê danh sách. Bạn gửi thêm hạn đóng theo dạng ngày/tháng/năm để mình đăng thông báo nhé.")
            return True
        await _post_unpaid_announcement(message, classroom, unpaid_rows, deadline)
    return True


def _parse_deadline(value):
    if not value:
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        for pattern in ("%d/%m/%Y", "%d-%m-%Y"):
            try:
                return datetime.strptime(str(value).strip(), pattern).date()
            except ValueError:
                continue
    return None


def _deadline_from_prompt(text):
    match = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b", text)
    if not match:
        return None
    try:
        return date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
    except ValueError:
        return None


async def _post_unpaid_announcement(message, classroom, unpaid_rows, deadline):
    by_student = {}
    for fund, round_item, payment in unpaid_rows:
        key = str(payment.get("studentId") or payment.get("studentCode"))
        entry = by_student.setdefault(key, {
            "studentCode": payment.get("studentCode", ""),
            "studentName": payment.get("studentName", ""),
            "amount": 0,
            "dues": [],
        })
        entry["amount"] += int(payment.get("amount", 0))
        entry["dues"].append(f"{fund['name']} · {round_item['name']}")

    date_text = deadline.strftime("%d/%m/%Y")
    lines = [
        f"📢 **THÔNG BÁO ĐÓNG QUỸ — {classroom['name']}**",
        f"Các bạn có tên dưới đây vui lòng hoàn tất các khoản quỹ trước ngày **{date_text}**:",
    ]
    for student in by_student.values():
        dues = ", ".join(dict.fromkeys(student["dues"]))
        lines.append(
            f"• {student['studentCode']} · {student['studentName']} — "
            f"{_money(student['amount'])} đ ({dues})"
        )
    lines.append("Nếu đã nộp, vui lòng liên hệ Ban cán sự để đối chiếu. Cảm ơn mọi người.")

    chunks = []
    current = ""
    for line in lines:
        if current and len(current) + len(line) + 1 > 1850:
            chunks.append(current)
            current = ""
        current += ("\n" if current else "") + line
    if current:
        chunks.append(current)
    for chunk in chunks:
        await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
    await message.reply(f"Đã đăng thông báo trong kênh, gồm {len(by_student)} sinh viên và hạn {date_text}.")


async def _prepare_transaction(message, key, classroom, fund, plan, now, original_prompt):
    missing = []
    transaction_type = plan.get("transaction_type")
    if transaction_type not in {"INCOME", "EXPENSE"}:
        lowered = f"{original_prompt} {plan.get('description', '')}".casefold()
        if any(term in lowered for term in ("mua", "chi", "trả", "thanh toán", "tốn", "hết tiền", "sửa", "đặt")):
            transaction_type = "EXPENSE"
        elif any(term in lowered for term in ("thu", "nhận", "quyên góp", "ủng hộ")):
            transaction_type = "INCOME"
    if transaction_type not in {"INCOME", "EXPENSE"}:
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
        "type": transaction_type,
        "amount": amount,
        "description": description[:250],
        "occurredAt": occurred_at,
    }
    kind = "Thu" if transaction["type"] == "INCOME" else "Chi"
    await add_fund_transaction(fund, transaction, message.author)
    await message.reply(
        f"Đã ghi khoản {kind.lower()} **{_money(amount)} đ** vào quỹ **{fund['name']}** lớp {classroom['name']}: "
        f"{transaction['description']} ({_format_time(occurred_at)})."
    )
    return True


async def _prepare_bulk_payment(message, key, classroom, fund, round_item, plan, now):
    refs = []
    for value in plan.get("student_refs", []):
        refs.extend(part.strip() for part in re.split(r"\s*(?:,|;|\bvà\b|&|\bvới\b)\s*", str(value), flags=re.IGNORECASE) if part.strip())
    if not refs:
        draft_actions[key] = {"data": plan, "expires_at": now + PENDING_TTL_SECONDS}
        await message.reply("Bạn nêu rõ mã sinh viên hoặc họ tên những người cần đánh dấu đã đóng nhé.")
        return True

    payments = [item async for item in database["fund_payments"].find({
        "fundId": fund["_id"], "roundId": round_item["_id"], "classId": classroom["_id"],
    }).sort("studentCode", 1)]
    selected = {}
    unresolved = []
    needs_name_confirmation = False
    for ref in refs:
        normalized = _normalize_class_name(ref)
        exact_matches = [item for item in payments if normalized in {
            _normalize_class_name(item.get("studentCode", "")),
            _normalize_class_name(item.get("studentName", "")),
        }]
        if exact_matches:
            matches = exact_matches
            if len(matches) > 1:
                needs_name_confirmation = True
        elif len(normalized) >= 2:
            matches = [
                item for item in payments
                if normalized in _normalize_class_name(item.get("studentName", ""))
                or normalized in _normalize_class_name(item.get("studentCode", ""))
            ]
            if matches:
                needs_name_confirmation = True
        else:
            matches = []
        if not matches:
            unresolved.append(ref)
        else:
            for item in matches:
                selected[str(item["_id"])] = item
    if unresolved:
        lines = []
        if unresolved:
            lines.append("Không tìm thấy: " + ", ".join(unresolved))
        plan["student_refs"] = []
        draft_actions[key] = {"data": plan, "expires_at": now + PENDING_TTL_SECONDS}
        await message.reply("\n".join(lines) + ". Chưa có ai được cập nhật. Bạn gửi lại mã sinh viên hoặc tên đã sửa để tiếp tục.")
        return True

    if needs_name_confirmation:
        students = [
            {
                "paymentId": str(item["_id"]),
                "studentCode": item.get("studentCode", ""),
                "studentName": item.get("studentName", ""),
            }
            for item in selected.values()
        ]
        payment_name_confirmations[key] = {
            "class_id": str(classroom["_id"]),
            "fund_id": str(fund["_id"]),
            "round_id": str(round_item["_id"]),
            "students": students,
            "expires_at": now + PENDING_TTL_SECONDS,
        }
        await _reply_lines(message, [
            "Mình tìm được các sinh viên có tên/mã gần khớp:",
            *[f"• {item['studentCode']} · {item['studentName']}" for item in students],
            "Bạn trả lời `đúng` để đóng quỹ cho cả danh sách, hoặc gửi mã sinh viên cần chọn.",
        ])
        return True

    unpaid = [item for item in selected.values() if not item.get("paid")]
    already_paid = [item for item in selected.values() if item.get("paid")]
    if not unpaid:
        await message.reply(f"{len(already_paid)} sinh viên được nêu đã đóng đợt này rồi; không cần cập nhật thêm.")
        return True
    return await _apply_payment_selection(message, {
        "class_id": str(classroom["_id"]),
        "fund_id": str(fund["_id"]),
        "round_id": str(round_item["_id"]),
        "students": [{"paymentId": str(item["_id"]), "studentCode": item["studentCode"], "studentName": item["studentName"]} for item in unpaid],
    })


async def _apply_payment_selection(message, selection):
    classroom, class_error = await find_class_by_channel(message.channel.name)
    if class_error or not classroom or str(classroom["_id"]) != selection["class_id"]:
        await message.reply("Không xác định được lớp cho yêu cầu này; chưa có trạng thái nào được cập nhật.")
        return True
    fund = await database["funds"].find_one({"_id": ObjectId(selection["fund_id"]), "classId": classroom["_id"]})
    round_item = await database["fund_rounds"].find_one({
        "_id": ObjectId(selection["round_id"]),
        "fundId": ObjectId(selection["fund_id"]),
        "classId": classroom["_id"],
    })
    if not fund or not round_item:
        await message.reply("Không còn tìm thấy quỹ hoặc đợt đã chọn; chưa có trạng thái nào được cập nhật.")
        return True
    result = await bulk_mark_paid(
        fund,
        round_item,
        [item["paymentId"] for item in selection["students"]],
        message.author,
    )
    updated_count = len(result["paid"])
    skipped_count = len(result["already_paid"])
    failed_count = len(result["failed"])
    reply = f"Đã đóng quỹ cho {updated_count} sinh viên trong đợt **{round_item['name']}**."
    if skipped_count:
        reply += f" Bỏ qua {skipped_count} người đã đóng trước đó."
    if failed_count:
        reply += f" Có {failed_count} trường hợp chưa cập nhật được; hãy kiểm tra lại trên website."
    await message.reply(reply)
    return True
