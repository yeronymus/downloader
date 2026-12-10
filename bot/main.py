import asyncio
import html
import logging
import os
import tempfile
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatMemberStatus, ChatType, MessageEntityType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    MessageOriginUser,
)
from aiogram.utils.chat_action import ChatActionSender

from bot.access import AccessManager, AccessMiddleware
from bot.downloader import extract_supported_url, fetch_media, validate_supported_url
from bot.media import DownloadError, MediaItem, chunk_media_items

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("media-bot")

ACCESS_FILE = os.getenv("ACCESS_FILE", "/app/data/access.json")
COOKIES_DIR = os.getenv("COOKIES_DIR", "/app/cookies")
MAX_CONCURRENT_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "2"))
MAX_DOWNLOAD_MB = int(os.getenv("MAX_DOWNLOAD_MB", "200"))
FFMPEG_THREADS = int(os.getenv("FFMPEG_THREADS", "2"))

access_manager = AccessManager(ACCESS_FILE)
semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
router = Router()

_MEMBER_STATUSES = frozenset(
    {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR}
)
_CHAT_CALLBACK_ACTIONS = frozenset({"chat_allow", "chat_revoke", "chat_leave"})


def _parse_user_id(message: Message, command: CommandObject) -> int | None:
    if command.args:
        try:
            return int(command.args.strip().split()[0])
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
            return int(command.args.strip().split()[0])
        except ValueError:
            return None
    if message.chat.type == ChatType.PRIVATE:
        return None
    return message.chat.id


def _sender_id(message: Message) -> int | None:
    return message.from_user.id if message.from_user else None


def _chat_pending_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Разрешить группу",
                    callback_data=f"chat_allow:{chat_id}",
                ),
                InlineKeyboardButton(
                    text="🚪 Выйти из группы",
                    callback_data=f"chat_leave:{chat_id}",
                ),
            ]
        ]
    )


def _chat_allowed_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🚫 Отключить",
                    callback_data=f"chat_revoke:{chat_id}",
                ),
                InlineKeyboardButton(
                    text="🚪 Выйти из группы",
                    callback_data=f"chat_leave:{chat_id}",
                ),
            ]
        ]
    )


def parse_chat_callback(data: str | None) -> tuple[str, int] | None:
    if not data or ":" not in data:
        return None
    action, raw_id = data.split(":", 1)
    if action not in _CHAT_CALLBACK_ACTIONS:
        return None
    try:
        return action, int(raw_id)
    except ValueError:
        return None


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


async def _resolve_chat_target(bot: Bot, target: int) -> tuple[int, str | None]:
    try:
        chat = await bot.get_chat(target)
        return chat.id, chat.title
    except TelegramAPIError:
        pass

    if target < 0 and not str(target).startswith("-100"):
        candidate = int(f"-100{abs(target)}")
        try:
            chat = await bot.get_chat(candidate)
            return chat.id, chat.title
        except TelegramAPIError:
            pass

    return target, None


@router.message(Command("allow_chat"))
async def cmd_allow_chat(message: Message, command: CommandObject, bot: Bot) -> None:
    if not access_manager.is_admin(_sender_id(message)):
        return
    target = _parse_chat_id(message, command)
    if target is None:
        await message.reply(
            "Укажи ID группы, например: <code>/allow_chat -1001234567890</code> "
            "(при добавлении бота в группу карточка с кнопкой приходит сюда автоматически).",
            parse_mode="HTML",
        )
        return
    resolved_id, title = await _resolve_chat_target(bot, target)
    added = await access_manager.mutate("chats", resolved_id, add=True)
    if title:
        label = f"«<b>{html.escape(title)}</b>» (<code>{resolved_id}</code>)"
        suffix = ""
    else:
        label = f"<code>{resolved_id}</code>"
        suffix = "\n<i>(бот пока не видит этот чат — проверь ID и наличие бота в группе)</i>"
    text = (
        f"Chat {label} добавлен.{suffix}"
        if added
        else f"Chat {label} уже в списке.{suffix}"
    )
    await message.reply(text, parse_mode="HTML")


@router.message(Command("revoke_chat"))
async def cmd_revoke_chat(message: Message, command: CommandObject) -> None:
    if not access_manager.is_admin(_sender_id(message)):
        return
    target = _parse_chat_id(message, command)
    if target is None:
        await message.reply(
            "Укажи ID группы, например: <code>/revoke_chat -1001234567890</code> "
            "(при добавлении бота в группу карточка с кнопкой приходит сюда автоматически).",
            parse_mode="HTML",
        )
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


@router.my_chat_member()
async def handle_my_chat_member(event: ChatMemberUpdated, bot: Bot) -> None:
    if event.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return

    was_member = event.old_chat_member.status in _MEMBER_STATUSES
    is_member = event.new_chat_member.status in _MEMBER_STATUSES

    chat_id = event.chat.id
    chat_title = html.escape(event.chat.title or str(chat_id))

    if was_member and not is_member:
        removed = await access_manager.mutate("chats", chat_id, add=False)
        if removed:
            logger.info("Bot removed from chat %s (%s); revoked access", chat_id, chat_title)
        return

    if not was_member and is_member:
        actor = event.from_user
        actor_id = actor.id if actor else None
        actor_name = html.escape(actor.full_name) if actor else "неизвестный"

        already_allowed = chat_id in access_manager.snapshot()["chats"]

        if not access_manager.is_admin(actor_id) and not already_allowed:
            try:
                await bot.leave_chat(chat_id)
            except TelegramAPIError as exc:
                logger.warning("Failed to leave unauthorized chat %s: %s", chat_id, exc)

            alert = (
                f"🚫 Пользователь <code>{actor_id}</code> ({actor_name}) попытался добавить "
                f"бота в группу «<b>{chat_title}</b>» (<code>{chat_id}</code>) — бот автоматически вышел."
            )
            for admin_id in access_manager.snapshot()["admins"]:
                try:
                    await bot.send_message(admin_id, alert, parse_mode="HTML")
                except TelegramAPIError as exc:
                    logger.warning("Failed to notify admin %s: %s", admin_id, exc)
            return

        if access_manager.is_admin(actor_id) and actor_id is not None:
            if already_allowed:
                text = (
                    f"ℹ️ Бот добавлен в уже разрешённую группу «<b>{chat_title}</b>» "
                    f"(<code>{chat_id}</code>)."
                )
                kb = _chat_allowed_keyboard(chat_id)
            else:
                text = (
                    f"➕ Бот добавлен в группу «<b>{chat_title}</b>»\n"
                    f"ID: <code>{chat_id}</code>\n\n"
                    f"Нажми кнопку ниже или отправь:\n"
                    f"<code>/allow_chat {chat_id}</code>"
                )
                kb = _chat_pending_keyboard(chat_id)

            try:
                await bot.send_message(
                    actor_id, text, reply_markup=kb, parse_mode="HTML"
                )
            except TelegramAPIError as exc:
                logger.warning("Failed to send group approval DM to %s: %s", actor_id, exc)


@router.callback_query()
async def handle_chat_callback(callback: CallbackQuery, bot: Bot) -> None:
    parsed = parse_chat_callback(callback.data)
    if not parsed:
        return

    if not access_manager.is_admin(callback.from_user.id):
        await callback.answer("Недостаточно прав.", show_alert=True)
        return

    action, chat_id = parsed
    edit_text = getattr(callback.message, "edit_text", None)

    if action == "chat_allow":
        await access_manager.mutate("chats", chat_id, add=True)
        if callable(edit_text):
            await edit_text(
                f"✅ Группа <code>{chat_id}</code> разрешена. "
                "Все участники группы могут отправлять ссылки.",
                reply_markup=_chat_allowed_keyboard(chat_id),
                parse_mode="HTML",
            )
        await callback.answer("Группа разрешена")
    elif action == "chat_revoke":
        await access_manager.mutate("chats", chat_id, add=False)
        if callable(edit_text):
            await edit_text(
                f"🚫 Доступ для группы <code>{chat_id}</code> отключён.",
                reply_markup=_chat_pending_keyboard(chat_id),
                parse_mode="HTML",
            )
        await callback.answer("Доступ отключён")
    elif action == "chat_leave":
        await access_manager.mutate("chats", chat_id, add=False)
        try:
            await bot.leave_chat(chat_id)
        except TelegramAPIError as exc:
            logger.info("leave_chat(%s) skipped or failed: %s", chat_id, exc)
        if callable(edit_text):
            await edit_text(
                f"🚪 Бот вышел из группы <code>{chat_id}</code> и удалил её из списка.",
                reply_markup=None,
                parse_mode="HTML",
            )
        await callback.answer("Бот вышел из группы")


@router.message(F.migrate_to_chat_id)
async def handle_chat_migration(message: Message, bot: Bot) -> None:
    old_id = message.chat.id
    new_id = message.migrate_to_chat_id
    if not new_id:
        return
    if old_id not in access_manager.snapshot()["chats"]:
        return

    await access_manager.mutate("chats", old_id, add=False)
    await access_manager.mutate("chats", new_id, add=True)
    logger.info("Migrated allowed chat %s -> %s", old_id, new_id)

    for admin_id in access_manager.snapshot()["admins"]:
        try:
            await bot.send_message(
                admin_id,
                f"🔄 Группа преобразована в супергруппу: "
                f"<code>{old_id}</code> → <code>{new_id}</code> (доступ перенесён).",
                parse_mode="HTML",
            )
        except TelegramAPIError as exc:
            logger.warning("Failed to notify admin %s of migration: %s", admin_id, exc)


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


def extract_supported_url_from_message(message: Message) -> str | None:
    for text, entities in (
        (message.text, message.entities),
        (message.caption, message.caption_entities),
    ):
        if entities:
            for entity in entities:
                if entity.type == MessageEntityType.TEXT_LINK and entity.url:
                    if validated := validate_supported_url(entity.url):
                        return validated
                elif entity.type == MessageEntityType.URL and text:
                    if validated := validate_supported_url(entity.extract_from(text)):
                        return validated

    link_preview = getattr(message, "link_preview_options", None)
    if link_preview and getattr(link_preview, "url", None):
        if validated := validate_supported_url(link_preview.url):
            return validated

    return extract_supported_url(message.text or message.caption)


@router.message(F.text | F.caption)
async def handle_media_link(message: Message, bot: Bot) -> None:
    url = extract_supported_url_from_message(message)
    if not url:
        return

    logger.info("Matched URL in chat %s: %s", message.chat.id, url)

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
                if message.chat.type == ChatType.PRIVATE:
                    await message.reply(str(exc))
            except Exception:
                logger.exception("Unhandled error while processing %s", url)
                if message.chat.type == ChatType.PRIVATE:
                    await message.reply("Произошла внутренняя ошибка при обработке ссылки.")


async def main() -> None:
    bot = Bot(token=os.environ["BOT_TOKEN"])
    dp = Dispatcher()
    dp.message.outer_middleware(AccessMiddleware(access_manager))
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
