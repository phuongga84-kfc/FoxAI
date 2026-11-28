from google import genai

from config.settings import (
    GEMINI_API_KEY,
    MODEL,
    SYSTEM_INSTRUCTION
)

client = genai.Client(
    api_key=GEMINI_API_KEY
)


def create_chat():
    return client.aio.chats.create(
        model=MODEL,
        config={
            "system_instruction": SYSTEM_INSTRUCTION
        }
    )


async def send_message(chat, prompt):
    response = await chat.send_message(prompt)

    return response.text or "Gemini không trả về nội dung."