import asyncio

from services.gemini import create_chat

chat_sessions = {}
channel_locks = {}


def get_chat(channel_id):
    if channel_id not in chat_sessions:
        chat_sessions[channel_id] = create_chat()

    return chat_sessions[channel_id]


def set_chat(channel_id, chat):
    chat_sessions[channel_id] = chat


def get_lock(channel_id):
    return channel_locks.setdefault(
        channel_id,
        asyncio.Lock()
    )


def delete_chat(channel_id):
    chat_sessions.pop(channel_id, None)
