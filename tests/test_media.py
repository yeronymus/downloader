import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path

HAS_PIL = importlib.util.find_spec("PIL") is not None

if not HAS_PIL:
    pil_mod = types.ModuleType("PIL")
    pil_mod.Image = types.SimpleNamespace()
    pil_mod.ImageOps = types.SimpleNamespace()
    pil_mod.UnidentifiedImageError = OSError
    sys.modules["PIL"] = pil_mod

from bot.media import MediaItem, chunk_media_items, normalize_image  # noqa: E402

if HAS_PIL:
    from PIL import Image


class TestChunkMediaItems(unittest.TestCase):
    def _make_items(self, count: int) -> list[MediaItem]:
        return [
            MediaItem(file_path=Path(f"item_{i}.jpg"), kind="photo")
            for i in range(count)
        ]

    def test_chunk_lengths(self) -> None:
        expectations = {
            0: [],
            1: [1],
            2: [2],
            10: [10],
            11: [9, 2],
            20: [10, 10],
            21: [10, 9, 2],
            31: [10, 10, 9, 2],
            35: [10, 10, 10, 5],
        }
        for total, expected_lens in expectations.items():
            with self.subTest(total=total):
                items = self._make_items(total)
                chunks = chunk_media_items(items, chunk_size=10)
                self.assertEqual([len(c) for c in chunks], expected_lens)
                flattened = [item for chunk in chunks for item in chunk]
                self.assertEqual(flattened, items)


@unittest.skipUnless(HAS_PIL, "Pillow is not installed in host Python")
class TestNormalizeImage(unittest.IsolatedAsyncioTestCase):
    async def test_converts_webp_to_jpg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "slide.webp"
            Image.new("RGBA", (640, 480), (200, 100, 50, 255)).save(src, format="WEBP")

            out = await normalize_image(src)
            self.assertEqual(out.suffix.lower(), ".jpg")
            self.assertTrue(out.exists())
            self.assertFalse(src.exists())

    async def test_downscales_extreme_dimensions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "huge.png"
            Image.new("RGB", (6000, 6000), (10, 20, 30)).save(src, format="PNG")

            out = await normalize_image(src)
            self.assertEqual(out.suffix.lower(), ".jpg")
            with Image.open(out) as res:
                self.assertLessEqual(res.size[0] + res.size[1], 9800)
