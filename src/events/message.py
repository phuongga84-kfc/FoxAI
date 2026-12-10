import discord
import mimetypes
import re
import traceback

from google.genai import types

from services.chat import get_chat, get_lock, set_chat
from services.class_lookup import FIELDS, answer_class_lookup, plan_class_request
from services.fund_actions import (
    FUND_MAINTENANCE_REPLY,
    handle_fund_message,
    has_pending_fund_action,
    is_fund_maintenance_request,
)
from services.gemini import send_message


IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
MAX_IMAGE_BYTES = 10 * 1024 * 1024


def image_attachments(attachments):
    images = []
    for attachment in attachments:
        mime = (attachment.content_type or "").partition(";")[0].strip().lower()
        if mime in ("", "application/octet-stream"):
            mime = mimetypes.guess_type(attachment.filename)[0] or ""
        if mime.startswith("image/"):
            images.append((attachment, mime))
    return images


def split_message(text, limit=1900):
    """Chia văn bản theo dòng để mỗi tin nhắn nằm dưới giới hạn Discord."""
    parts = []
    current = ""

    for line in text.splitlines():
        addition = line + "\n"
        if current and len(current) + len(addition) > limit:
            parts.append(current.rstrip())
            current = ""

        # Dòng dữ liệu thông thường ngắn; vẫn bảo vệ trường hợp bất thường.
        while len(addition) > limit:
            parts.append(addition[:limit])
            addition = addition[limit:]

        current += addition

    if current.strip():
        parts.append(current.rstrip())

    return parts


async def on_message(bot, message):
    channel = message.channel
    guild_name = message.guild.name if message.guild else "Tin nhắn riêng"
    channel_name = getattr(channel, "name", "Tin nhắn riêng")

    user = message.author
    display_name = user.display_name
    username = user.name

    if message.author.bot:
        return

    # Kiểm tra Tag
    should_reply = bot.user in message.mentions

    # Kiểm tra Reply
    if message.reference:

        replied = message.reference.resolved

        if replied is None and message.reference.message_id:
            try:
                replied = await message.channel.fetch_message(
                    message.reference.message_id
                )
            except discord.HTTPException:
                replied = None

        if replied and replied.author.id == bot.user.id:
            should_reply = True

    if not should_reply:
        return

    # Lấy nội dung câu hỏi
    prompt = re.sub(
        rf"<@!?{bot.user.id}>",
        "",
        message.content
    ).strip()

    images = image_attachments(message.attachments)
    if any(mime not in IMAGE_TYPES for _, mime in images):
        await message.reply("Bạn gửi lại ảnh dưới dạng JPG, PNG hoặc WebP nhé.")
        return
    if sum(attachment.size for attachment, _ in images) > MAX_IMAGE_BYTES:
        await message.reply("Tổng dung lượng ảnh vượt 10 MiB. Bạn giảm kích thước hoặc chia ảnh thành nhiều tin nhắn nhé.")
        return
    if images and not prompt:
        prompt = "Hãy mô tả ảnh và đọc phần chữ nhìn thấy được."
    if not prompt:
        await message.reply("Bạn muốn hỏi gì?")
        return

    channel_id = message.channel.id
    lock = get_lock(channel_id)

    async with lock:

        try:
            if message.guild and not images:
                if is_fund_maintenance_request(prompt):
                    await message.reply(FUND_MAINTENANCE_REPLY)
                    return
                async with message.channel.typing():
                    plan = await plan_class_request(prompt)
                    if plan["source"] == "FUND_MAINTENANCE":
                        await message.reply(FUND_MAINTENANCE_REPLY)
                        return
                    if plan["source"] in FIELDS:
                        await answer_class_lookup(message, prompt, plan, split_message)
                        return
                    if plan["source"] == "FUND_OPERATION" or has_pending_fund_action(message):
                        if await handle_fund_message(message, prompt):
                            return

            chat = get_chat(channel_id)

            async with message.channel.typing():
                context = f"""
                    Thông tin môi trường:
                    - Server: {guild_name}
                    - Phòng chat: {channel_name}
                    - Người hỏi: {display_name}
                    - username người hỏi: {username}
                    Câu hỏi:
                    {prompt}
                    """
                contents = context
                if images:
                    contents = [context]
                    for attachment, mime in images:
                        try:
                            data = await attachment.read()
                        except discord.HTTPException:
                            await message.reply("FoxAI không tải được ảnh từ Discord. Bạn đính kèm lại ảnh nhé.")
                            return
                        contents.append(types.Part.from_bytes(data=data, mime_type=mime))
                answer, chat = await send_message(chat, contents)
                set_chat(channel_id, chat)

            parts = split_message(answer)
            if parts:
                await message.reply(parts[0])
                for part in parts[1:]:
                    await message.channel.send(part)

        except Exception as e:
            print("Gemini Error:", repr(e))
            traceback.print_exc()

            await message.reply(
                "FoxAI gặp lỗi khi xử lý yêu cầu. Bạn thử lại sau nhé."
            )
