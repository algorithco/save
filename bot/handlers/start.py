""" /start and /help """

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

router = Router()

HELP = """\
<b>SaveBot</b> — send me any link and I'll download the media for you.

<b>Supported</b>
YouTube, TikTok, Instagram, X/Twitter, Facebook, Reddit, Twitch, Vimeo,
SoundCloud, VK, Bilibili, and 1000+ more sites — plus any direct
video/audio/image URL.

<b>How to use</b>
1. Copy a link from any app
2. Paste it here
3. Wait for the file

<b>Commands</b>
/start — restart the bot
/help — show this message
"""

WELCOME = """\
<b>👋 Hi! I'm SaveBot.</b>

Send me a link to a video, audio track or image and I'll download it
as fast as possible.

<i>Try it:</i>
<code>https://youtu.be/dQw4w9WgXcQ</code>
"""


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(WELCOME)


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP)
