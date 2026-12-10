import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

try:
    from aiogram.enums import ChatMemberStatus, ChatType, MessageEntityType
    from aiogram.exceptions import TelegramAPIError
    from aiogram.filters import CommandObject
    from aiogram.types import MessageEntity

    from bot import main as bot_main
    from bot.access import AccessManager

    HAS_AIOGRAM = True
except ImportError:
    HAS_AIOGRAM = False


@unittest.skipUnless(HAS_AIOGRAM, "aiogram is not installed in host Python")
class TestMainHandlers(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.access_file = Path(self._tmp.name) / "access.json"
        self.access_file.write_text(
            json.dumps({"admins": [502389915], "users": [], "chats": []}),
            encoding="utf-8",
        )
        self._orig_manager = bot_main.access_manager
        bot_main.access_manager = AccessManager(str(self.access_file))

    def tearDown(self) -> None:
        bot_main.access_manager = self._orig_manager
        self._tmp.cleanup()

    def test_parse_chat_callback(self) -> None:
        self.assertEqual(
            bot_main.parse_chat_callback("chat_allow:-100123456"),
            ("chat_allow", -100123456),
        )
        self.assertEqual(
            bot_main.parse_chat_callback("chat_revoke:-98765"),
            ("chat_revoke", -98765),
        )
        self.assertEqual(
            bot_main.parse_chat_callback("chat_leave:-100111"),
            ("chat_leave", -100111),
        )
        self.assertIsNone(bot_main.parse_chat_callback(None))
        self.assertIsNone(bot_main.parse_chat_callback("other:-100"))
        self.assertIsNone(bot_main.parse_chat_callback("chat_allow:not_int"))

    def test_parse_chat_id(self) -> None:
        private_msg = types.SimpleNamespace(
            chat=types.SimpleNamespace(id=502389915, type=ChatType.PRIVATE)
        )
        group_msg = types.SimpleNamespace(
            chat=types.SimpleNamespace(id=-100123456, type=ChatType.SUPERGROUP)
        )

        self.assertIsNone(
            bot_main._parse_chat_id(
                private_msg, CommandObject(command="allow_chat", args=None)
            )
        )
        self.assertEqual(
            bot_main._parse_chat_id(
                private_msg, CommandObject(command="allow_chat", args="-100999")
            ),
            -100999,
        )
        self.assertEqual(
            bot_main._parse_chat_id(
                group_msg, CommandObject(command="allow_chat", args=None)
            ),
            -100123456,
        )

    async def test_non_admin_add_triggers_leave_and_alert(self) -> None:
        event = types.SimpleNamespace(
            chat=types.SimpleNamespace(
                id=-100777, type=ChatType.SUPERGROUP, title="Random Chat"
            ),
            old_chat_member=types.SimpleNamespace(status=ChatMemberStatus.LEFT),
            new_chat_member=types.SimpleNamespace(status=ChatMemberStatus.MEMBER),
            from_user=types.SimpleNamespace(id=999999, full_name="Stranger"),
        )
        bot = types.SimpleNamespace(
            leave_chat=AsyncMock(),
            send_message=AsyncMock(),
        )

        await bot_main.handle_my_chat_member(event, bot)

        bot.leave_chat.assert_awaited_once_with(-100777)
        bot.send_message.assert_awaited_once()
        admin_arg = bot.send_message.await_args.args[0]
        self.assertEqual(admin_arg, 502389915)
        self.assertNotIn(-100777, bot_main.access_manager.snapshot()["chats"])

    async def test_admin_add_sends_dm_card_without_leaving(self) -> None:
        event = types.SimpleNamespace(
            chat=types.SimpleNamespace(
                id=-100555, type=ChatType.GROUP, title="Friends"
            ),
            old_chat_member=types.SimpleNamespace(status=ChatMemberStatus.LEFT),
            new_chat_member=types.SimpleNamespace(status=ChatMemberStatus.MEMBER),
            from_user=types.SimpleNamespace(id=502389915, full_name="Admin"),
        )
        bot = types.SimpleNamespace(
            leave_chat=AsyncMock(),
            send_message=AsyncMock(),
        )

        await bot_main.handle_my_chat_member(event, bot)

        bot.leave_chat.assert_not_awaited()
        bot.send_message.assert_awaited_once()
        args = bot.send_message.await_args.args
        kwargs = bot.send_message.await_args.kwargs
        self.assertEqual(args[0], 502389915)
        self.assertIn("-100555", args[1])
        buttons = kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual(buttons[0].callback_data, "chat_allow:-100555")
        self.assertEqual(buttons[1].callback_data, "chat_leave:-100555")

    async def test_bot_removed_from_allowed_group_revokes_access(self) -> None:
        await bot_main.access_manager.mutate("chats", -100555, add=True)
        event = types.SimpleNamespace(
            chat=types.SimpleNamespace(
                id=-100555, type=ChatType.GROUP, title="Friends"
            ),
            old_chat_member=types.SimpleNamespace(status=ChatMemberStatus.MEMBER),
            new_chat_member=types.SimpleNamespace(status=ChatMemberStatus.KICKED),
            from_user=types.SimpleNamespace(id=502389915, full_name="Admin"),
        )
        bot = types.SimpleNamespace(leave_chat=AsyncMock(), send_message=AsyncMock())

        await bot_main.handle_my_chat_member(event, bot)
        self.assertNotIn(-100555, bot_main.access_manager.snapshot()["chats"])

    async def test_chat_callbacks_admin_and_non_admin(self) -> None:
        bot = types.SimpleNamespace(leave_chat=AsyncMock())

        # Non-admin rejected
        unauth_cb = types.SimpleNamespace(
            data="chat_allow:-100555",
            from_user=types.SimpleNamespace(id=111111),
            message=types.SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        await bot_main.handle_chat_callback(unauth_cb, bot)
        unauth_cb.answer.assert_awaited_once_with("Недостаточно прав.", show_alert=True)
        self.assertNotIn(-100555, bot_main.access_manager.snapshot()["chats"])

        # Admin allow
        allow_cb = types.SimpleNamespace(
            data="chat_allow:-100555",
            from_user=types.SimpleNamespace(id=502389915),
            message=types.SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        await bot_main.handle_chat_callback(allow_cb, bot)
        self.assertIn(-100555, bot_main.access_manager.snapshot()["chats"])
        allow_cb.message.edit_text.assert_awaited_once()

        # Admin revoke
        revoke_cb = types.SimpleNamespace(
            data="chat_revoke:-100555",
            from_user=types.SimpleNamespace(id=502389915),
            message=types.SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        await bot_main.handle_chat_callback(revoke_cb, bot)
        self.assertNotIn(-100555, bot_main.access_manager.snapshot()["chats"])

        # Admin leave
        await bot_main.access_manager.mutate("chats", -100555, add=True)
        leave_cb = types.SimpleNamespace(
            data="chat_leave:-100555",
            from_user=types.SimpleNamespace(id=502389915),
            message=types.SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        await bot_main.handle_chat_callback(leave_cb, bot)
        self.assertNotIn(-100555, bot_main.access_manager.snapshot()["chats"])
        bot.leave_chat.assert_awaited_once_with(-100555)

    async def test_resolve_chat_target_adds_supergroup_prefix(self) -> None:
        async def fake_get_chat(cid: int):
            if cid == -1001575290387:
                return types.SimpleNamespace(id=-1001575290387, title="Поэтический клуб")
            raise TelegramAPIError(method="getChat", message="Bad Request: chat not found")

        bot = types.SimpleNamespace(get_chat=fake_get_chat)
        resolved_id, title = await bot_main._resolve_chat_target(bot, -1575290387)
        self.assertEqual(resolved_id, -1001575290387)
        self.assertEqual(title, "Поэтический клуб")

        missing_id, missing_title = await bot_main._resolve_chat_target(bot, -999999)
        self.assertEqual(missing_id, -999999)
        self.assertIsNone(missing_title)

    def test_extract_url_from_message_entities(self) -> None:
        text_link_msg = types.SimpleNamespace(
            text="Смотри какое видео",
            caption=None,
            entities=[
                MessageEntity(
                    type=MessageEntityType.TEXT_LINK,
                    offset=7,
                    length=5,
                    url="https://www.instagram.com/reel/ABC123/",
                )
            ],
            caption_entities=None,
            link_preview_options=None,
        )
        self.assertEqual(
            bot_main.extract_supported_url_from_message(text_link_msg),
            "https://www.instagram.com/reel/ABC123/",
        )

        # Emoji before URL uses 2 UTF-16 code units; entity.extract_from handles it accurately
        emoji_text = "😂 vm.tiktok.com/ZM12345/ топ"
        url_entity_msg = types.SimpleNamespace(
            text=emoji_text,
            caption=None,
            entities=[
                MessageEntity(
                    type=MessageEntityType.URL,
                    offset=3,
                    length=22,
                )
            ],
            caption_entities=None,
            link_preview_options=None,
        )
        self.assertEqual(
            bot_main.extract_supported_url_from_message(url_entity_msg),
            "https://vm.tiktok.com/ZM12345/",
        )

        preview_msg = types.SimpleNamespace(
            text="зацени видос",
            caption=None,
            entities=None,
            caption_entities=None,
            link_preview_options=types.SimpleNamespace(
                url="https://www.youtube.com/shorts/dQw4w9WgXcQ"
            ),
        )
        self.assertEqual(
            bot_main.extract_supported_url_from_message(preview_msg),
            "https://www.youtube.com/shorts/dQw4w9WgXcQ",
        )
