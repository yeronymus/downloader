import asyncio
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.types import Message, TelegramObject

logger = logging.getLogger("media-bot.access")

VALID_TARGETS = frozenset({"admins", "users", "chats"})


@dataclass
class AccessState:
    admins: set[int]
    users: set[int]
    chats: set[int]


class AccessManager:
    def __init__(self, file_path: str) -> None:
        self.path = Path(file_path)
        self._lock = asyncio.Lock()
        self._mtime_ns: int = 0
        self._state = AccessState(set(), set(), set())
        self._reload_if_needed()

    def _reload_if_needed(self) -> None:
        try:
            if not self.path.exists():
                return
            current_mtime_ns = self.path.stat().st_mtime_ns
            if current_mtime_ns == self._mtime_ns:
                return
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("access.json root must be a JSON object")
            new_state = AccessState(
                admins=set(map(int, raw.get("admins", []))),
                users=set(map(int, raw.get("users", []))),
                chats=set(map(int, raw.get("chats", []))),
            )
            self._state = new_state
            self._mtime_ns = current_mtime_ns
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.warning(
                "Failed to reload %s, keeping previous access state: %s",
                self.path,
                exc,
            )

    def is_allowed(self, user_id: int | None, chat_id: int | None) -> bool:
        self._reload_if_needed()
        if user_id and (user_id in self._state.admins or user_id in self._state.users):
            return True
        if chat_id and chat_id in self._state.chats:
            return True
        return False

    def is_admin(self, user_id: int | None) -> bool:
        self._reload_if_needed()
        return bool(user_id and user_id in self._state.admins)

    def snapshot(self) -> dict[str, list[int]]:
        self._reload_if_needed()
        return {
            "admins": sorted(self._state.admins),
            "users": sorted(self._state.users),
            "chats": sorted(self._state.chats),
        }

    async def mutate(self, target: str, target_id: int, add: bool) -> bool:
        if target not in VALID_TARGETS:
            raise ValueError(f"Invalid access target: {target!r}")

        async with self._lock:
            self._reload_if_needed()
            bucket: set[int] = getattr(self._state, target)
            if add:
                if target_id in bucket:
                    return False
                bucket.add(target_id)
            else:
                if target_id not in bucket:
                    return False
                bucket.remove(target_id)

            payload = {
                "admins": sorted(self._state.admins),
                "users": sorted(self._state.users),
                "chats": sorted(self._state.chats),
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_file = self.path.with_name(f".{self.path.name}.tmp")
            content = json.dumps(payload, indent=2) + "\n"
            with tmp_file.open("w", encoding="utf-8") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_file, self.path)
            self._mtime_ns = self.path.stat().st_mtime_ns
            return True


class AccessMiddleware(BaseMiddleware):
    def __init__(self, manager: AccessManager) -> None:
        self.manager = manager

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        if isinstance(event, Message):
            user_id = event.from_user.id if event.from_user else None
            chat_id = event.chat.id if event.chat else None
            if not self.manager.is_allowed(user_id, chat_id):
                return None
        return await handler(event, data)
