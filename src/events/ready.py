
from services.database import test_connection

_database_connected = False


async def on_ready(bot):
    global _database_connected

    if not _database_connected:
        try:
            await test_connection()
            _database_connected = True
        except Exception as error:
            print(f"Kết nối MongoDB thất bại: {type(error).__name__}")

    print(f"FoxAI đã Online: {bot.user}")
