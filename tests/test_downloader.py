import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path


def _ensure_pil_stub() -> None:
    if importlib.util.find_spec("PIL") is not None:
        return
    pil_mod = types.ModuleType("PIL")
    pil_mod.Image = types.SimpleNamespace()
    pil_mod.ImageOps = types.SimpleNamespace()
    pil_mod.UnidentifiedImageError = OSError
    sys.modules["PIL"] = pil_mod


_ensure_pil_stub()

from bot.downloader import extract_supported_url, select_cookies  # noqa: E402


class TestExtractSupportedUrl(unittest.TestCase):
    def test_accepts_supported_urls_and_strips_punctuation(self) -> None:
        cases = [
            (
                "Смотри https://www.tiktok.com/@user/video/1234567890!",
                "https://www.tiktok.com/@user/video/1234567890",
            ),
            (
                "Слайдшоу: https://vm.tiktok.com/ZM123456/.",
                "https://vm.tiktok.com/ZM123456/",
            ),
            (
                "https://vt.tiktok.com/ZS987654/",
                "https://vt.tiktok.com/ZS987654/",
            ),
            (
                "https://www.instagram.com/reel/ABC123xyz/?igsh=foo,",
                "https://www.instagram.com/reel/ABC123xyz/?igsh=foo",
            ),
            (
                "(https://instagram.com/p/XYZ987/)",
                "https://instagram.com/p/XYZ987/",
            ),
            (
                "https://www.youtube.com/shorts/dQw4w9WgXcQ?feature=share",
                "https://www.youtube.com/shorts/dQw4w9WgXcQ?feature=share",
            ),
            (
                "https://m.youtube.com/shorts/abcDEF12345",
                "https://m.youtube.com/shorts/abcDEF12345",
            ),
            (
                "https://youtube.com/shorts/abcDEF12345",
                "https://youtube.com/shorts/abcDEF12345",
            ),
            (
                "Глянь Https://www.instagram.com/reel/ABC123xyz/ топ",
                "https://www.instagram.com/reel/ABC123xyz/",
            ),
            (
                "гляньhttps://www.tiktok.com/@user/video/12345😂",
                "https://www.tiktok.com/@user/video/12345",
            ),
            (
                "https://vm.tiktok.com/ZM12345/ахаха",
                "https://vm.tiktok.com/ZM12345/",
            ),
            (
                "смотри instagram.com/reel/ABC123/ топ",
                "https://instagram.com/reel/ABC123/",
            ),
            (
                "вот vm.tiktok.com/ZM12345/ глянь",
                "https://vm.tiktok.com/ZM12345/",
            ),
            (
                "youtube.com/shorts/dQw4w9WgXcQ ор",
                "https://youtube.com/shorts/dQw4w9WgXcQ",
            ),
            (
                "зацени `https://www.tiktok.com/@user/video/999` и «https://instagram.com/p/XYZ1/»",
                "https://www.tiktok.com/@user/video/999",
            ),
            (
                "читал https://example.com/news а потом нашел https://instagr.am/reel/ABC123/",
                "https://instagr.am/reel/ABC123/",
            ),
            (
                "гляньinstagram.com/reel/ABC123/",
                "https://instagram.com/reel/ABC123/",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(extract_supported_url(raw), expected)

    def test_rejects_disallowed_urls_and_ssrf_lookalikes(self) -> None:
        rejected = [
            None,
            "",
            "просто текст без ссылки",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ",
            "https://music.youtube.com/shorts/dQw4w9WgXcQ",
            "https://www.youtube.com/shorts/",
            "https://www.youtube.com/live/12345",
            "https://evil-tiktok.com/@user/video/123",
            "https://tiktok.com.attacker.tld/@user/video/123",
            "https://user:pass@www.tiktok.com/@user/video/123",
            "https://www.instagram.com/",
            "https://127.0.0.1/shorts/123",
            "ftp://tiktok.com/@user/video/123",
            "https://evil.com/tiktok.com/@user/video/123",
            "user:pass@tiktok.com/@user/video/123",
            "evil-tiktok.com/@user/video/123",
        ]
        for raw in rejected:
            with self.subTest(raw=raw):
                self.assertIsNone(extract_supported_url(raw))


class TestSelectCookies(unittest.TestCase):
    def test_domain_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cookies_dir = Path(tmp)
            ig = cookies_dir / "instagram.txt"
            tt = cookies_dir / "tiktok.txt"
            ig.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            tt.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

            self.assertEqual(
                select_cookies("https://www.instagram.com/p/ABC/", cookies_dir), ig
            )
            self.assertEqual(
                select_cookies("https://instagr.am/reel/ABC/", cookies_dir), ig
            )
            self.assertEqual(
                select_cookies(
                    "https://www.tiktok.com/@u/video/1?ref=instagram.com", cookies_dir
                ),
                tt,
            )
            self.assertIsNone(
                select_cookies(
                    "https://www.youtube.com/shorts/abc?next=instagram.com", cookies_dir
                )
            )
