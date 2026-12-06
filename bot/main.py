import asyncio
import html
import logging
import os
import tempfile
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    FSInputFile,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    MessageOriginUser,
)
from aiogram.utils.chat_action import ChatActionSender

from bot.access import AccessManager, AccessMiddleware
from bot.downloader import extract_supported_url, fetch_media
from bot.media import DownloadError, MediaItem, chunk_media_items

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("media-bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
ACCESS_FILE = os.getenv("ACCESS_FILE", "/app/data/access.json")
COOKIES_DIR = os.getenv("COOKIES_DIR", "/app/cookies")
MAX_CONCURRENT_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "2"))
MAX_DOWNLOAD_MB = int(os.getenv("MAX_DOWNLOAD_MB", "200"))
FFMPEG_THREADS = int(os.getenv("FFMPEG_THREADS", "2"))

access_manager = AccessManager(ACCESS_FILE)
semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
router = Router()


def _parse_user_id(message: Message, command: CommandObject) -> int | None:
    if command.args:
        try:
            return int(command.args.strip())
        except ValueError:
            return None

    reply = message.reply_to_message
    if not reply:
        return None

    if isinstance(reply.forward_origin, MessageOriginUser):
        return reply.forward_origin.sender_user.id

    if reply.from_user:
        return reply.from_user.id

    return None


def _parse_chat_id(message: Message, command: CommandObject) -> int | None:
    if command.args:
        try:
            return int(command.args.strip())
        except ValueError:
            return None
    return message.chat.id


def _sender_id(message: Message) -> int | None:
    return message.from_user.id if message.from_user else None


@router.message(Command("chat_id"))
async def cmd_chat_id(message: Message) -> None:
    uid = message.from_user.id if message.from_user else 0
    await message.reply(
        f"chat_id: <code>{message.chat.id}</code>\nuser_id: <code>{uid}</code>",
        parse_mode="HTML",
    )


@router.message(Command("allow_user"))
async def cmd_allow_user(message: Message, command: CommandObject) -> None:
    if not access_manager.is_admin(_sender_id(message)):
        return
    target = _parse_user_id(message, command)
    if target is None:
        await message.reply(
            "Укажи <code>user_id</code> или ответь на сообщение (в т.ч. пересланное) пользователя.",
            parse_mode="HTML",
        )
        return
    added = await access_manager.mutate("users", target, add=True)
    text = (
        f"User <code>{target}</code> добавлен."
        if added
        else f"User <code>{target}</code> уже в списке."
    )
    await message.reply(text, parse_mode="HTML")


@router.message(Command("revoke_user"))
async def cmd_revoke_user(message: Message, command: CommandObject) -> None:
    if not access_manager.is_admin(_sender_id(message)):
        return
    target = _parse_user_id(message, command)
    if target is None:
        await message.reply(
            "Укажи <code>user_id</code> или ответь на сообщение пользователя.",
            parse_mode="HTML",
        )
        return
    removed = await access_manager.mutate("users", target, add=False)
    text = (
        f"User <code>{target}</code> удалён."
        if removed
        else f"User <code>{target}</code> не найден."
    )
    await message.reply(text, parse_mode="HTML")


@router.message(Command("allow_chat"))
async def cmd_allow_chat(message: Message, command: CommandObject) -> None:
    if not access_manager.is_admin(_sender_id(message)):
        return
    target = _parse_chat_id(message, command)
    if target is None:
        await message.reply("Некорректный chat_id.")
        return
    added = await access_manager.mutate("chats", target, add=True)
    text = (
        f"Chat <code>{target}</code> добавлен."
        if added
        else f"Chat <code>{target}</code> уже в списке."
    )
    await message.reply(text, parse_mode="HTML")


@router.message(Command("revoke_chat"))
async def cmd_revoke_chat(message: Message, command: CommandObject) -> None:
    if not access_manager.is_admin(_sender_id(message)):
        return
    target = _parse_chat_id(message, command)
    if target is None:
        await message.reply("Некорректный chat_id.")
        return
    removed = await access_manager.mutate("chats", target, add=False)
    text = (
        f"Chat <code>{target}</code> удалён."
        if removed
        else f"Chat <code>{target}</code> не найден."
    )
    await message.reply(text, parse_mode="HTML")


@router.message(Command("list_access"))
async def cmd_list_access(message: Message) -> None:
    if not access_manager.is_admin(_sender_id(message)):
        return
    snap = access_manager.snapshot()
    await message.reply(
        f"Admins: <code>{html.escape(str(snap['admins']))}</code>\n"
        f"Users: <code>{html.escape(str(snap['users']))}</code>\n"
        f"Chats: <code>{html.escape(str(snap['chats']))}</code>",
        parse_mode="HTML",
    )


async def _send_single_media(message: Message, item: MediaItem) -> None:
    input_file = FSInputFile(item.file_path)
    if item.kind == "video":
        await message.reply_video(
            video=input_file,
            width=item.width,
            height=item.height,
            duration=item.duration,
            supports_streaming=True,
        )
    else:
        await message.reply_photo(photo=input_file)


@router.message(F.text | F.caption)
async def handle_media_link(message: Message, bot: Bot) -> None:
    url = extract_supported_url(message.text or message.caption)
    if not url:
        return

    async with semaphore:
        async with ChatActionSender.upload_video(bot=bot, chat_id=message.chat.id):
            try:
                with tempfile.TemporaryDirectory(dir="/tmp", prefix="dl_") as tmp_dir:
                    result = await fetch_media(
                        url=url,
                        work_dir=Path(tmp_dir),
                        cookies_dir=COOKIES_DIR,
                        max_download_mb=MAX_DOWNLOAD_MB,
                        ffmpeg_threads=FFMPEG_THREADS,
                    )

                    chunks = chunk_media_items(result.media, chunk_size=10)
                    for chunk in chunks:
                        if len(chunk) == 1:
                            await _send_single_media(message, chunk[0])
                        else:
                            media_group = []
                            for item in chunk:
                                fs_file = FSInputFile(item.file_path)
                                if item.kind == "video":
                                    media_group.append(
                                        InputMediaVideo(
                                            media=fs_file,
                                            width=item.width,
                                            height=item.height,
                                            duration=item.duration,
                                            supports_streaming=True,
                                        )
                                    )
                                else:
                                    media_group.append(InputMediaPhoto(media=fs_file))
                            await message.reply_media_group(media=media_group)

                    for audio_item in result.audio:
                        await message.reply_audio(
                            audio=FSInputFile(audio_item.file_path),
                            duration=audio_item.duration,
                            title=audio_item.title,
                            performer=audio_item.performer,
                        )
            except DownloadError as exc:
                logger.warning("Failed URL %s: %s", url, exc)
                if message.chat.type == "private":
                    await message.reply(str(exc))
            except Exception:
                logger.exception("Unhandled error while processing %s", url)
                if message.chat.type == "private":
                    await message.reply("Произошла внутренняя ошибка при обработке ссылки.")


async def main() -> None:
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.message.outer_middleware(AccessMiddleware(access_manager))
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
