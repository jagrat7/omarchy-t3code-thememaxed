import base64
import importlib.machinery
import importlib.util
import os
import shlex
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
loader = importlib.machinery.SourceFileLoader("publisher", str(ROOT / "bin/t3code-omarchy-plus"))
publisher = importlib.util.module_from_spec(importlib.util.spec_from_loader("publisher", loader))
loader.exec_module(publisher)


class Limits(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        self.pid = self.dir / "pid"
        self.args = self.dir / "args"
        path = mock.patch.dict(os.environ, {"PATH": f"{self.dir}:{os.environ['PATH']}"})
        path.start()
        self.addCleanup(path.stop)

    def fake_magick(self, body):
        script = self.dir / "magick"
        script.write_text(f'#!/bin/sh\necho $$ > {shlex.quote(str(self.pid))}\n'
                          f'printf "%s\\n" "$@" > {shlex.quote(str(self.args))}\n{body}\n')
        script.chmod(0o755)

    def assertReaped(self):
        with self.assertRaises(ProcessLookupError):
            os.kill(int(self.pid.read_text()), 0)

    def test_read_limited_reads_at_most_the_limit_from_one_descriptor(self):
        path = self.dir / "picture.png"
        path.write_bytes(b"x" * 10)
        self.assertEqual(publisher.read_limited(path, 10), b"x" * 10)
        self.assertIsNone(publisher.read_limited(path, 9))

        swapped = self.dir / "swapped"
        swapped.write_bytes(b"y" * 1000)
        fstat = os.fstat

        def swap(handle):
            os.replace(swapped, path)
            return fstat(handle)

        with self.subTest("swapped after open"), mock.patch.object(publisher.os, "fstat", swap):
            self.assertEqual(publisher.read_limited(path, 10), b"x" * 10)

        small = os.stat_result((0o100644, 0, 0, 1, 0, 0, 1, 0, 0, 0))
        with self.subTest("grown past its stat size"), mock.patch.object(publisher.os, "fstat", lambda handle: small):
            self.assertIsNone(publisher.read_limited(path, 10))

    def test_read_limited_refuses_fifos_and_unfollowed_symlinks(self):
        fifo = self.dir / "fifo"
        os.mkfifo(fifo)
        self.assertIsNone(publisher.read_limited(fifo, 10))
        target = self.dir / "target"
        target.write_bytes(b"data")
        link = self.dir / "link"
        link.symlink_to(target)
        self.assertEqual(publisher.read_limited(link, 10), b"data")
        self.assertIsNone(publisher.read_limited(link, 10, follow=False))

    def test_magick_sets_limits_before_the_input_and_returns_its_output(self):
        self.fake_magick("printf converted")
        self.assertEqual(publisher.magick("in.png[0]", "webp:-", limit=9, timeout=5), b"converted")
        args = self.args.read_text().split("\n")
        self.assertLess(args.index("-limit"), args.index("in.png[0]"))
        for resource in ("memory", "map", "disk", "width", "height", "area", "time"):
            self.assertLess(args.index(resource), args.index("in.png[0]"))
        self.assertReaped()

    def test_magick_drops_partial_output_from_a_failure(self):
        self.fake_magick("printf partial; exit 1")
        self.assertIsNone(publisher.magick("in.png", "webp:-", limit=100, timeout=5))
        self.assertReaped()

    def test_magick_stops_an_endless_output_at_the_limit(self):
        self.fake_magick("exec cat /dev/zero")
        start = time.monotonic()
        with self.assertRaises(publisher.TooLarge):
            publisher.magick("in.png", "webp:-", limit=1024 * 1024, timeout=30)
        self.assertLess(time.monotonic() - start, 5)
        self.assertReaped()

    def test_magick_stops_a_stalled_converter_at_the_timeout(self):
        self.fake_magick("printf partial; exec sleep 30")
        start = time.monotonic()
        self.assertIsNone(publisher.magick("in.png", "webp:-", limit=100, timeout=1))
        self.assertLess(time.monotonic() - start, 5)
        self.assertReaped()

    def test_magick_discards_stderr(self):
        self.fake_magick("head -c 33554432 /dev/zero >&2; printf ok")
        self.assertEqual(publisher.magick("in.png", "webp:-", limit=2, timeout=10), b"ok")

    def test_wallpaper_css_retries_smaller_when_the_output_is_too_big(self):
        self.fake_magick('case "$*" in *-ping*) printf "1920 1080" ;; '
                         '*) w=$(printf "%s\\n" "$@" | sed -n "s/x>$//p"); head -c "$w" /dev/zero ;; esac')
        steps = ((960, 45), (640, 45), (320, 30))
        with mock.patch.object(publisher, "screen_width", lambda: 1920):
            image = publisher.wallpaper_css(self.dir / "wall.png", 500, steps)
        self.assertLessEqual(len(image), 500)
        self.assertEqual(len(base64.b64decode(image.split(",")[1].rstrip('")'))), 320)

    def test_background_picture_bounds_native_and_converted_pictures(self):
        native = self.dir / "wall.png"
        native.write_bytes(b"p" * 100)
        self.fake_magick("printf webp")
        with mock.patch.object(publisher, "BACKGROUND_MAX_BYTES", 100):
            self.assertEqual(publisher.background_picture(native), ("png", b"p" * 100))
            self.assertFalse(self.pid.exists())
        with mock.patch.object(publisher, "BACKGROUND_MAX_BYTES", 99):
            self.assertEqual(publisher.background_picture(native), ("webp", b"webp"))
            self.fake_magick("exec cat /dev/zero")
            self.assertIsNone(publisher.background_picture(native))
            self.fake_magick("printf partial; exit 1")
            self.assertIsNone(publisher.background_picture(native))
        self.assertReaped()

    def test_picture_report_passes_the_image_on_stdin_not_argv(self):
        self.fake_magick('cat > /dev/null; printf "7 5"')
        encoded = base64.b64encode(b"private wallpaper").decode()
        report = publisher.picture_report(f'url("data:image/avif;base64,{encoded}")')
        self.assertEqual((report["width"], report["height"]), (7, 5))
        self.assertNotIn(encoded, self.args.read_text())

    def test_publish_background_replaces_a_symlink_without_writing_through_it(self):
        target = self.dir / "themes/omarchy-plus.json"
        target.parent.mkdir()
        elsewhere = self.dir / "elsewhere.png"
        elsewhere.write_bytes(b"not ours")
        target.with_suffix(".png").symlink_to(elsewhere)
        source = self.dir / "wall.png"
        source.write_bytes(b"picture")
        self.fake_magick('printf "1 1"')
        with mock.patch.object(publisher, "TARGET", target):
            publisher.publish_background(source)
        published = target.with_suffix(".png")
        self.assertFalse(published.is_symlink())
        self.assertEqual(published.read_bytes(), b"picture")
        self.assertEqual(elsewhere.read_bytes(), b"not ours")


if __name__ == "__main__":
    unittest.main()
