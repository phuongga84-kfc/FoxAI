import discord
import re

from services.chat import get_chat, get_lock
from services.gemini import send_message


async def on_message(bot, message):
    channel = message.channel
    guild_name = message.guild.name if message.guild else "Tin nhắn riêng"
    channel_name = channel.name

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

    if not prompt:
        await message.reply("Bạn muốn hỏi gì?")
        return

    channel_id = message.channel.id
    lock = get_lock(channel_id)

    async with lock:

        try:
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
                answer = await send_message(chat, context)

            # Discord giới hạn 2000 ký tự
            await message.reply(answer[:1900])

        except Exception as e:
            print("Gemini Error:", repr(e))

            await message.reply(
                "FoxAI đang gặp lỗi khi kết nối Gemini."
            )