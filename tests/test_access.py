import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path


def _ensure_aiogram_stub() -> None:
    if importlib.util.find_spec("aiogram") is not None:
        return
    aiogram_mod = types.ModuleType("aiogram")

    class _BaseMiddleware:
        pass

    aiogram_mod.BaseMiddleware = _BaseMiddleware
    types_mod = types.ModuleType("aiogram.types")
    types_mod.Message = object
    types_mod.TelegramObject = object
    sys.modules["aiogram"] = aiogram_mod
    sys.modules["aiogram.types"] = types_mod


_ensure_aiogram_stub()

from bot.access import AccessManager  # noqa: E402


class TestAccessManager(unittest.IsolatedAsyncioTestCase):
    async def test_hot_reload_and_resilience_to_corrupt_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            access_path = Path(tmp) / "access.json"
            access_path.write_text(
                json.dumps({"admins": [1], "users": [2], "chats": [-100]}),
                encoding="utf-8",
            )
            mgr = AccessManager(str(access_path))
            self.assertTrue(mgr.is_admin(1))
            self.assertTrue(mgr.is_allowed(2, None))
            self.assertTrue(mgr.is_allowed(999, -100))
            self.assertFalse(mgr.is_allowed(999, 999))

            # Corrupt JSON should keep previous valid state
            prev_ns = access_path.stat().st_mtime_ns
            access_path.write_text("{broken json", encoding="utf-8")
            os.utime(access_path, ns=(prev_ns + 1_000_000_000, prev_ns + 1_000_000_000))
            self.assertTrue(mgr.is_admin(1))
            self.assertTrue(mgr.is_allowed(2, None))

            # Fixing JSON should apply new state immediately
            access_path.write_text(
                json.dumps({"admins": [1], "users": [3], "chats": []}),
                encoding="utf-8",
            )
            os.utime(access_path, ns=(prev_ns + 2_000_000_000, prev_ns + 2_000_000_000))
            self.assertFalse(mgr.is_allowed(2, None))
            self.assertTrue(mgr.is_allowed(3, None))
            self.assertFalse(mgr.is_allowed(999, -100))

    async def test_mutate_add_remove_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            access_path = Path(tmp) / "access.json"
            access_path.write_text(
                json.dumps({"admins": [10], "users": [], "chats": []}),
                encoding="utf-8",
            )
            mgr = AccessManager(str(access_path))

            self.assertTrue(await mgr.mutate("users", 42, add=True))
            self.assertFalse(await mgr.mutate("users", 42, add=True))
            self.assertTrue(mgr.is_allowed(42, None))

            self.assertTrue(await mgr.mutate("users", 42, add=False))
            self.assertFalse(await mgr.mutate("users", 42, add=False))
            self.assertFalse(mgr.is_allowed(42, None))

            with self.assertRaises(ValueError):
                await mgr.mutate("unknown_bucket", 1, add=True)

            # Ensure no leftover tmp file
            self.assertFalse((Path(tmp) / ".access.json.tmp").exists())
            saved = json.loads(access_path.read_text(encoding="utf-8"))
            self.assertEqual(saved, {"admins": [10], "users": [], "chats": []})
