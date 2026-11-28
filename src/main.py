import discord

from discord.ext import commands

from config.settings import DISCORD_TOKEN

from events.ready import on_ready as on_ready_handler
from events.message import on_message as on_message_handler

from commands.general import ping


intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)


# READY EVENT
@bot.event
async def on_ready():
    await_ready = on_ready_handler(bot)
    await await_ready


# MESSAGE EVENT
@bot.event
async def on_message(message):
    await on_message_handler(bot, message)
    await bot.process_commands(message)


# COMMANDS
bot.add_command(ping)


bot.run(DISCORD_TOKEN)