"""Offline tests for app_store_listing.py."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app_store_listing as listing  # noqa: E402

VALID = {
    "name": "Example: Habit Tracker",
    "subtitle": "Streaks, Notes & Stats",
    "description": "Track your daily habits.",
    "keywords": "daily,routine,journal",
    "support_url": "https://example.app/support",
}


class CheckTests(unittest.TestCase):
    def problems(self, locale="en-US", extra=(), **changes):
        values = {**VALID, **changes}
        return listing.check_locale(locale, {k: v for k, v in values.items() if v is not None}, list(extra))

    def test_valid(self):
        self.assertEqual(self.problems(), [])

    def test_limits(self):
        self.assertIn("en-US/subtitle.txt: 31 characters, limit 30", self.problems(subtitle="x" * 31))
        self.assertEqual(self.problems(subtitle="x" * 30), [])
        self.assertIn("en-US/promotional_text.txt: 171 characters, limit 170", self.problems(promotional_text="x" * 171))
        self.assertIn("en-US/keywords.txt: 101 characters, limit 100", self.problems(keywords="k" * 101))

    def test_limits_count_characters_not_bytes(self):
        self.assertEqual(self.problems("ja", subtitle="画" * 30), [])

    def test_required(self):
        self.assertIn("en-US/support_url.txt: required", self.problems(support_url=None))
        self.assertIn("en-US/keywords.txt: required", self.problems(keywords=""))

    def test_keywords(self):
        self.assertIn("en-US/keywords.txt: spaces around commas waste characters", self.problems(keywords="daily, routine"))
        self.assertIn("en-US/keywords.txt: empty keyword", self.problems(keywords="daily,,routine"))
        self.assertIn("en-US/keywords.txt: repeated routine", self.problems(keywords="routine,daily,Routine"))
        self.assertIn("en-US/keywords.txt: already in the name or subtitle: notes, tracker", self.problems(keywords="notes,daily tracker"))

    def test_unknown_locale_and_file(self):
        self.assertTrue(self.problems("de")[0].startswith("de: unknown locale"))
        self.assertTrue(self.problems(extra=["keyword.txt"])[0].startswith("en-US/keyword.txt: unknown file"))

    def test_url_and_single_line(self):
        self.assertIn("en-US/support_url.txt: not an https URL", self.problems(support_url="example.app"))
        self.assertIn("en-US/name.txt: must be one line", self.problems(name="Example\nApp"))


class FileTests(unittest.TestCase):
    def test_round_trip_and_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            listing.write_locale(root / "fi", {**VALID, "description": "Rivi 1\n\nRivi 2"})
            (root / "fi" / "notes.md").write_text("x")
            (root / "_drafts").mkdir()
            self.assertEqual(listing.read_locale(root / "fi")["description"], "Rivi 1\n\nRivi 2")
            self.assertEqual([p.name for p in listing.locale_dirs(root)], ["fi"])
            self.assertEqual(len(listing.check(root)), 1)


class PlanTests(unittest.TestCase):
    def test_only_changed_fields(self):
        resources = {
            "appInfo": {"id": "i", "attributes": {"locale": "en-US", "name": "Example", "subtitle": None}},
            "version": {"id": "v", "attributes": {"locale": "en-US", "description": "Same", "keywords": "old"}},
        }
        local = {"name": "Example", "subtitle": "New", "description": "Same", "keywords": "new"}
        self.assertEqual(listing.plan_changes(local, resources), {"appInfo": {"subtitle": "New"}, "version": {"keywords": "new"}})

    def test_new_locale_sends_everything(self):
        self.assertEqual(listing.plan_changes({"name": "Example", "description": "D"}, {}),
                         {"appInfo": {"name": "Example"}, "version": {"description": "D"}})


class SignatureTests(unittest.TestCase):
    @staticmethod
    def der(r: bytes, s: bytes) -> bytes:
        body = b"\x02" + bytes([len(r)]) + r + b"\x02" + bytes([len(s)]) + s
        return b"\x30" + bytes([len(body)]) + body

    def test_der_to_raw(self):
        r, s = b"\x00\x80" + b"\x01" * 31, b"\x05" * 31  # r has a sign byte, s is short
        self.assertEqual(listing.der_to_raw(self.der(r, s)), b"\x80" + b"\x01" * 31 + b"\x00" + b"\x05" * 31)

    def test_token_signature_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            key, public = Path(tmp) / "key.p8", Path(tmp) / "pub.pem"
            subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", key], check=True, capture_output=True)
            subprocess.run(["openssl", "pkey", "-in", key, "-pubout", "-out", public], check=True, capture_output=True)
            header, payload, signature = listing.token("KEY", "ISSUER", key).split(".")
            raw = listing.base64.urlsafe_b64decode(signature + "==")
            self.assertEqual(len(raw), 64)
            der = self.der(*(b"\x00" + part if part[0] & 0x80 else part for part in (raw[:32].lstrip(b"\0"), raw[32:].lstrip(b"\0"))))
            (Path(tmp) / "sig").write_bytes(der)
            result = subprocess.run(["openssl", "dgst", "-sha256", "-verify", public, "-signature", Path(tmp) / "sig"],
                                    input=f"{header}.{payload}".encode(), capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class ScreenshotTests(unittest.TestCase):
    @staticmethod
    def png(path: Path, width: int, height: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0\0\0\x0dIHDR" + width.to_bytes(4, "big") + height.to_bytes(4, "big") + b"\x08\x06\0\0\0")

    def test_ios_order_size_and_limit(self):
        ios_targets = listing.screenshot_targets_for("IOS")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "de-DE" / "iphone-6.9-lg"
            self.png(folder / "02_4.png", 1320, 2868)
            self.png(folder / "01_1.png", 1320, 2868)
            (folder / "notes.txt").write_text("x")
            files = listing.local_screenshots(Path(tmp), "de-DE", "iphone-6.9-lg")
            self.assertEqual([name for name, _, _ in files], ["01_1.png", "02_4.png"])
            self.assertEqual(listing.check_screenshots("de-DE", "iphone-6.9-lg", files, targets=ios_targets), [])
            self.assertEqual(listing.local_screenshots(Path(tmp), "fi", "iphone-6.9-lg"), [])
            self.assertEqual(listing.local_screenshots(Path(tmp), "de-DE", "ipad-13"), [])
            self.png(folder / "03_2.png", 2048, 2732)
            self.assertEqual(
                listing.check_screenshots("de-DE", "iphone-6.9-lg", listing.local_screenshots(Path(tmp), "de-DE", "iphone-6.9-lg"), targets=ios_targets),
                ["de-DE/iphone-6.9-lg/03_2.png: 2048x2732, not a APP_IPHONE_67 size"])
            self.assertEqual(listing.check_screenshots("de-DE", "ipad-13", [("03_2.png", folder / "03_2.png", "x")], targets=ios_targets), [])
            for index in range(4, 12):
                self.png(folder / f"{index:02}_x.png", 1320, 2868)
            self.assertIn("de-DE/iphone-6.9-lg: 11 screenshots, limit 10",
                          listing.check_screenshots("de-DE", "iphone-6.9-lg", listing.local_screenshots(Path(tmp), "de-DE", "iphone-6.9-lg"), targets=ios_targets))

    def test_macos_screenshot_sizes(self):
        mac_targets = listing.screenshot_targets_for("MAC_OS")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "en-US" / "mac-16"
            self.png(folder / "01_main.png", 2880, 1800)
            files = listing.local_screenshots(Path(tmp), "en-US", "mac-16")
            self.assertEqual(listing.check_screenshots("en-US", "mac-16", files, targets=mac_targets), [])
            self.png(folder / "02_bad.png", 1920, 1080)
            self.assertEqual(
                listing.check_screenshots("en-US", "mac-16", listing.local_screenshots(Path(tmp), "en-US", "mac-16"), targets=mac_targets),
                ["en-US/mac-16/02_bad.png: 1920x1080, not a APP_DESKTOP size"])

    def test_set_matches_and_reorder(self):
        def shot(sid, name, checksum, state="COMPLETE"):
            return {"id": sid, "attributes": {"fileName": name, "sourceFileChecksum": checksum, "assetDeliveryState": {"state": state}}}
        files = [("01_1.png", Path("a"), "c1"), ("02_4.png", Path("b"), "c2")]
        self.assertTrue(listing.set_matches([shot("1", "01_1.png", "c1"), shot("2", "02_4.png", "c2")], files))
        # Renamed files with the same checksums in the same order still match (e.g. after an in-place reorder)
        self.assertTrue(listing.set_matches([shot("1", "old_a.png", "c1"), shot("2", "old_b.png", "c2")], files))
        self.assertTrue(listing.set_matches([shot("1", "01_1.png", "c1"), shot("2", "02_4.png", None, "UPLOAD_COMPLETE")], files))
        self.assertFalse(listing.set_matches([shot("1", "01_1.png", "c1"), shot("2", "02_4.png", None, "AWAITING_UPLOAD")], files))
        self.assertFalse(listing.set_matches([shot("1", "01_1.png", "c1"), shot("2", "02_4.png", "old")], files))
        self.assertFalse(listing.set_matches([shot("2", "02_4.png", "c2"), shot("1", "01_1.png", "c1")], files))
        self.assertFalse(listing.set_matches([shot("1", "01_1.png", "c1")], files))
        # Reorder-without-upload detects swapped checksums and returns the target id order
        self.assertEqual(listing.reordered_ids([shot("2", "02_4.png", "c2"), shot("1", "01_1.png", "c1")], files), ["1", "2"])
        self.assertIsNone(listing.reordered_ids([shot("2", "02_4.png", None, "UPLOAD_COMPLETE"), shot("1", "01_1.png", "c1")], files))
        self.assertIsNone(listing.reordered_ids([shot("1", "01_1.png", "c1")], files))

    def test_not_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.png"
            path.write_bytes(b"GIF89a" + b"\0" * 20)
            with self.assertRaises(listing.Failure):
                listing.png_size(path)


class ConfTests(unittest.TestCase):
    def test_reads_conf_with_inline_comments_and_resolves_platform(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf_path = Path(tmp) / "app-store.conf"
            conf_path.write_text(
                "# comment\n"
                "BUNDLE_ID=com.example.app # inline comment\n"
                "PLATFORM=MAC_OS          # IOS or MAC_OS\n"
                "ASC_KEY_ID='ABC1234567'  # quoted\n"
                "ASC_ISSUER_ID=00000000-0000-0000-0000-000000000000\n"
            )
            conf = listing.read_conf(conf_path)
            self.assertEqual(conf["BUNDLE_ID"], "com.example.app")
            self.assertEqual(conf["ASC_KEY_ID"], "ABC1234567")
            self.assertEqual(listing.resolve_platform(conf), "MAC_OS")
            self.assertEqual(listing.resolve_platform(conf, "IOS"), "IOS")
            with self.assertRaises(listing.Failure):
                listing.resolve_platform(conf, "TV_OS")


class BannerValidationTests(unittest.TestCase):
    def test_rejects_macos_and_unknown_locale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "en-US").mkdir()
            mac_client = listing.Client(lambda: "tok", "com.example.mac", platform="MAC_OS")
            with self.assertRaisesRegex(listing.Failure, "IOS"):
                listing.banners(mac_client, root, root, "1.0", [], True)
            ios_client = listing.Client(lambda: "tok", "com.example.ios", platform="IOS")
            with self.assertRaisesRegex(listing.Failure, "no folder for xx-XX"):
                listing.banners(ios_client, root, root, "1.0", ["xx-XX"], True)


if __name__ == "__main__":
    unittest.main()
