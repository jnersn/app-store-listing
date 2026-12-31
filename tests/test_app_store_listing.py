"""Offline tests for app_store_listing.py."""
import contextlib
import hashlib
import io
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

    def test_local_files_order_size_and_limit(self):
        sizes = {(1290, 2796), (1320, 2868)}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "de-DE" / "iphone-6.9-lg"
            self.png(folder / "02_4.png", 1320, 2868)
            self.png(folder / "01_1.png", 1290, 2796)
            (folder / "notes.txt").write_text("x")
            files = listing.local_screenshots(Path(tmp), "de-DE", "iphone-6.9-lg")
            self.assertEqual([path.name for _, path, _ in files], ["01_1.png", "02_4.png"])
            name, path, checksum = files[0]
            self.assertEqual((name, checksum), (f"iphone-6.9-lg-01_1-{checksum}.png", listing.digest(path)))
            self.assertEqual(listing.name_checksum(name), checksum)
            self.assertIsNone(listing.name_checksum("01_1.png"))
            self.assertEqual(listing.check_screenshots("de-DE/iphone-6.9-lg", files, sizes, 2), [])
            self.assertEqual(listing.check_screenshots("de-DE/iphone-6.9-lg", files, sizes, 1), ["de-DE/iphone-6.9-lg: 2 screenshots, limit 1"])
            self.assertEqual(listing.local_screenshots(Path(tmp), "fi", "iphone-6.9-lg"), [])
            self.png(folder / "03_2.png", 2048, 2732)
            files = listing.local_screenshots(Path(tmp), "de-DE", "iphone-6.9-lg")
            self.assertEqual(listing.check_screenshots("de-DE/iphone-6.9-lg", files, sizes, 10),
                             ["de-DE/iphone-6.9-lg/03_2.png: 2048x2732, not one of 1290x2796, 1320x2868"])

    def test_match_keeps_placed_images(self):
        files = [("a", Path("a"), "c1"), ("b", Path("b"), "c2")]
        self.assertEqual(listing.match_screenshots([("p1", "c1", "APPROVED"), ("p2", "c2", "APPROVED")], files), (["p1", "p2"], []))
        self.assertEqual(listing.match_screenshots([("p2", "c2", "APPROVED"), ("p1", "c1", "APPROVED")], files), (["p1", "p2"], []))
        self.assertEqual(listing.match_screenshots([("p1", "c1", "APPROVED"), ("p3", None, "APPROVED")], files), (["p1", None], ["p3"]))
        # the same image twice needs two placements
        self.assertEqual(listing.match_screenshots([("p1", "c1", "APPROVED")], [files[0], files[0]]), (["p1", None], []))

    def test_mac_target_override(self):
        self.assertEqual(listing.screenshot_targets_for("MAC_OS", {"SCREENSHOT_TARGET": "mac-14"}), {"mac-14": "MAC_PROFILE"})
        self.assertEqual(listing.screenshot_targets_for("MAC_OS"), {"mac-16": "MAC_PROFILE"})

    def test_not_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.png"
            path.write_bytes(b"GIF89a" + b"\0" * 20)
            with self.assertRaises(listing.Failure):
                listing.png_size(path)


class FakeStore(listing.Client):
    """Answers like App Store Connect for one app with an editable version 2.0, and enforces the rules the sync depends on."""
    SPECS = {"IPHONE_DYNAMIC_ISLAND_LARGE_PROFILE": [(1320, 2868)], "IPAD_13_PROFILE": [(2064, 2752)],
             "IPHONE_DUO_PROFILE": [(1398, 2034), (2853, 2007)]}

    def __init__(self, locales=("en-US",), page=200):
        super().__init__(lambda: "tok", "com.example.app")
        self.locales, self.page = list(locales), page
        self.images: dict[str, dict] = {}
        self.placements: dict[str, dict] = {}  # insertion order is display order
        self.old_sets: dict[str, list[dict]] = {}
        self.version_state = "PREPARE_FOR_SUBMISSION"
        self.processed_state = "PREPARE_FOR_SUBMISSION"
        self.writes: list[str] = []
        self.count = 0
        self.before = lambda method, path: None  # called before each request; raise a Failure here to refuse it
        self.lost_answers = 0  # so many placements are made, but the answer never arrives
        self.fewest: dict[tuple[str, str], int] = {}  # (locale, group) -> the fewest placements it had after a removal

    def new_id(self, kind):
        self.count += 1
        return f"{kind}{self.count}"

    def add(self, locale, group, name, size=1, state="APPROVED", kind="APP_SCREENSHOT"):
        image = self.new_id("image")
        self.images[image] = {"fileName": name, "fileSize": size, "state": state}
        placement = self.new_id("placement")
        self.placements[placement] = {"locale": locale, "group": group, "type": kind, "image": image}
        return placement

    def shown(self, locale, group, kind="APP_SCREENSHOT"):
        return [self.images[p["image"]]["fileName"] for p in self.placements.values() if (p["locale"], p["group"], p["type"]) == (locale, group, kind)]

    def paged(self, path, resources, query, included=()):
        start = int(query.get("cursor", 0))
        following = {"next": f"{listing.API}{path}?cursor={start + self.page}"} if start + self.page < len(resources) else {}
        return {"data": resources[start:start + self.page], "included": list(included), "links": following}

    def request(self, method, path, body=None, retries=0, **query):
        path, _, cursor = path.partition("?cursor=")
        if cursor:
            query["cursor"] = cursor
        self.before(method, path)
        if method != "GET":
            self.writes.append(f"{method} {path.split('/')[1]}")
        parts = path.strip("/").split("/")
        data = (body or {}).get("data", {})
        if path == "/apps":
            return {"data": [{"id": "app"}]}
        if path == "/apps/app/appStoreVersions":
            return {"data": [{"id": "v", "attributes": {"versionString": "2.0", "appVersionState": self.version_state}}]}
        if path == "/appStoreVersions/v/appStoreVersionLocalizations":
            return {"data": [{"id": locale, "attributes": {"locale": locale}} for locale in self.locales]}
        if path == "/apps/app/assetLibrary":
            return {"data": {"id": "library"}}
        if path == "/appAssetLibraryRefData":
            return {"data": [{"attributes": {
                "imageSpecs": [{"specId": f"{w}x{h}", "dimensions": {"maxWidth": w, "maxHeight": h}} for sizes in self.SPECS.values() for w, h in sizes],
                "placementTypes": [{"placementTypeId": "APP_SCREENSHOT", "specMappings": [
                    {"placementGroupId": group, "specs": [f"{w}x{h}" for w, h in sizes]} for group, sizes in self.SPECS.items()]}],
                "features": [{"featureId": "APP_STORE_VERSIONS", "placementPolicies": [
                    {"placementType": "APP_SCREENSHOT", "groupLimits": [{"groupIds": list(self.SPECS), "maxCount": 10}]}]}]}}]}
        if parts[-1] == "appScreenshotSets":
            return {"data": [{"id": parts[1]}] if parts[1] in self.old_sets else []}
        if parts[-1] == "appScreenshots":
            return {"data": [{"attributes": attributes} for attributes in self.old_sets[parts[1]]]}
        if parts[0] == "appStoreVersionLocalizations" and parts[-1] == "placements":
            found = [{"id": i, "attributes": {"placementGroup": p["group"], "placementType": p["type"]},
                      "relationships": {"image": {"data": {"id": p["image"]}}}} for i, p in self.placements.items()
                     if p["locale"] == parts[1] and p["type"] == query.get("filter[placementType]", p["type"])]
            return self.paged(path, found, query, [{"id": i, "attributes": a} for i, a in self.images.items()])
        if path == "/appAssetLibraries/library/images":
            return self.paged(path, [{"id": i, "attributes": a} for i, a in self.images.items()], query)
        if (method, path) == ("POST", "/appAssetLibraryImages"):
            image = self.new_id("image")
            self.images[image] = {"state": "AWAITING_UPLOAD", **data["attributes"]}
            return {"data": {"id": image, "attributes": {"uploadOperations": []}}}
        if parts[0] == "appAssetLibraryImages":
            if method == "PATCH":
                self.images[parts[1]]["state"] = self.processed_state
            return {"data": {"id": parts[1], "attributes": self.images[parts[1]]}}
        if (method, path) == ("POST", "/appAssetLibraryPlacements"):
            attributes, relationships = data["attributes"], data["relationships"]
            locale, image = relationships["appStoreVersionLocalization"]["data"]["id"], relationships["image"]["data"]["id"]
            if self.images[image]["state"] not in listing.USABLE_IMAGES - {"UPLOAD_COMPLETE"}:
                raise AssertionError("placed an image that is not processed")
            if len(self.shown(locale, attributes["placementGroup"], attributes["placementType"])) >= (10 if attributes["placementType"] == "APP_SCREENSHOT" else 1):
                raise AssertionError("placed more than the group takes")
            placement = self.new_id("placement")
            self.placements[placement] = {"locale": locale, "group": attributes["placementGroup"], "type": attributes["placementType"], "image": image}
            if self.lost_answers:
                self.lost_answers -= 1
                raise listing.Unanswered("POST /appAssetLibraryPlacements: timed out")
            return {"data": {"id": placement}}
        if method == "GET" and parts[0] == "appAssetLibraryPlacements":
            image = self.placements[parts[1]]["image"]
            return {"data": {"id": parts[1]}, "included": [{"id": image, "attributes": self.images[image]}]}
        if method == "DELETE" and parts[0] == "appAssetLibraryPlacements":
            if parts[1] not in self.placements:
                raise listing.NotFound(f"DELETE {path}: HTTP 404")
            gone = self.placements.pop(parts[1])
            key = gone["locale"], gone["group"]
            self.fewest[key] = min(self.fewest.get(key, 99), len(self.shown(*key, gone["type"])))
            return {}
        if (method, path) == ("POST", "/appAssetLibraryPlacementOrderingRequests"):
            order = [p["id"] for p in data["relationships"]["orderedPlacements"]["data"]]
            locale, group = data["relationships"]["appStoreVersionLocalization"]["data"]["id"], data["attributes"]["placementGroup"]
            if sorted(order) != sorted(i for i, p in self.placements.items() if (p["locale"], p["group"]) == (locale, group)):
                raise AssertionError("ordered other placements than the group's")
            self.placements.update({i: self.placements.pop(i) for i in order})
            return {"data": {"id": "order"}}
        raise AssertionError(f"unexpected {method} {path}")


class ScreenshotSyncTests(unittest.TestCase):
    PHONE, DUO = "IPHONE_DYNAMIC_ISLAND_LARGE_PROFILE", "IPHONE_DUO_PROFILE"
    SIZES = {"iphone-6.9-lg": (1320, 2868), "ipad-13": (2064, 2752), "iphone-duo-outer": (1398, 2034), "iphone-duo-inner": (2853, 2007)}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.previews = Path(tmp.name) / "listing", Path(tmp.name) / "previews"

    def render(self, locale, target, *images):
        """One file per image, 01_x.png and so on; the same text is the same image."""
        (self.root / locale).mkdir(parents=True, exist_ok=True)
        folder = self.previews / locale / target
        for old in folder.glob("*.png") if folder.is_dir() else []:
            old.unlink()
        for number, image in enumerate(images, 1):
            path = folder / f"{number:02}_x.png"
            ScreenshotTests.png(path, *self.SIZES[target])
            path.write_bytes(path.read_bytes() + image.encode())
        return [name for name, _, _ in listing.local_screenshots(self.previews, locale, target)]

    def sync(self, store, locales=(), dry_run=False, **options):
        store.writes.clear()
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            listing.screenshots(store, self.root, self.previews, "2.0", list(locales), dry_run, **options)
        return output.getvalue()

    def test_uploads_both_duo_displays_into_one_group(self):
        store = FakeStore()
        names = self.render("en-US", "iphone-duo-outer", "a", "b") + self.render("en-US", "iphone-duo-inner", "c", "d")
        self.assertIn("add 4, remove 0, keep 0", self.sync(store, dry_run=True))
        self.assertEqual((store.writes, store.placements), ([], {}))
        self.sync(store)
        self.assertEqual(store.shown("en-US", self.DUO), names)
        self.assertIn("up to date", self.sync(store))
        self.assertEqual(store.writes, [])

    def test_group_limit_counts_both_duo_displays(self):
        store = FakeStore()
        self.render("en-US", "iphone-duo-outer", *"abcdef")
        self.render("en-US", "iphone-duo-inner", *"ghijkl")
        with self.assertRaisesRegex(listing.Failure, r"en-US/iphone-duo-outer\+iphone-duo-inner: 12 screenshots, limit 10"):
            self.sync(store)
        self.assertEqual(store.writes, [])
        # the other devices can still be synced, and one display never goes without the other
        names = self.render("en-US", "iphone-6.9-lg", "a")
        self.sync(store, only_targets=["iphone-6.9-lg"])
        self.assertEqual(store.shown("en-US", self.PHONE), names)
        with self.assertRaisesRegex(listing.Failure, "12 screenshots"):
            self.sync(store, only_targets=["iphone-duo-inner"])
        with self.assertRaisesRegex(listing.Failure, "unknown target iphone"):
            self.sync(store, only_targets=["iphone"])

    def test_replaces_only_what_changed_in_a_full_group(self):
        store = FakeStore()
        self.render("en-US", "iphone-6.9-lg", *"abcdefghij")
        self.sync(store)
        names = self.render("en-US", "iphone-6.9-lg", *"abXdefghij")
        self.assertIn("add 1, remove 1, keep 9", self.sync(store))
        self.assertEqual([name.split("-")[-1] for name in store.shown("en-US", self.PHONE)], [name.split("-")[-1] for name in names])
        self.assertEqual(store.writes.count("POST appAssetLibraryImages"), 1)

    def test_reorders_without_uploading(self):
        store = FakeStore()
        self.render("en-US", "iphone-6.9-lg", "a", "b", "c")
        self.sync(store)
        first = store.shown("en-US", self.PHONE)
        self.render("en-US", "iphone-6.9-lg", "c", "a", "b")
        self.assertIn("reorder 3", self.sync(store))
        self.assertEqual(store.writes, ["POST appAssetLibraryPlacementOrderingRequests"])
        self.assertEqual(store.shown("en-US", self.PHONE), [first[2], first[0], first[1]])

    def test_uploads_an_image_once_for_every_language(self):
        store = FakeStore(["de-DE", "en-GB", "en-US"], page=1)
        for locale in ("en-GB", "en-US"):
            self.render(locale, "iphone-6.9-lg", "a", "b")
        self.sync(store, ["en-US"])
        self.sync(store)  # found in the library, on a later page
        self.assertNotIn("POST appAssetLibraryImages", store.writes)
        self.assertEqual(store.shown("en-GB", self.PHONE), store.shown("en-US", self.PHONE))
        self.assertEqual(len(store.images), 2)

    def test_failed_processing_changes_nothing_and_is_uploaded_again(self):
        store = FakeStore()
        old = store.add("en-US", self.PHONE, "old.png")
        names = self.render("en-US", "iphone-6.9-lg", "a")
        store.processed_state = "FAILED"
        with self.assertRaisesRegex(listing.Failure, "processing failed"):
            self.sync(store)
        self.assertEqual(list(store.placements), [old])
        store.processed_state = "PREPARE_FOR_SUBMISSION"
        self.sync(store)
        self.assertEqual(store.shown("en-US", self.PHONE), names)

    @staticmethod
    def refuse_placements(store, after=0, times=99):
        """Refuses `times` placements once `after` were made."""
        seen = []

        def before(method, path):
            if (method, path) == ("POST", "/appAssetLibraryPlacements"):
                seen.append(path)
                if after < len(seen) <= after + times:
                    raise listing.Failure("POST /appAssetLibraryPlacements: HTTP 500")
        store.before = before

    def test_places_new_images_before_it_removes_old_ones(self):
        store = FakeStore()
        self.render("en-US", "iphone-6.9-lg", "a", "b", "c")
        self.sync(store)
        names = self.render("en-US", "iphone-6.9-lg", "d", "e", "f")
        self.sync(store)
        self.assertEqual((store.shown("en-US", self.PHONE), store.fewest["en-US", self.PHONE]), (names, 3))
        # in a full group there is never more than one missing
        self.render("en-US", "iphone-6.9-lg", *"abcdefghij")
        self.sync(store)
        store.fewest.clear()
        names = self.render("en-US", "iphone-6.9-lg", *"klmnopqrst")
        self.sync(store)
        self.assertEqual((store.shown("en-US", self.PHONE), store.fewest["en-US", self.PHONE]), (names, 9))

    def test_failed_placement_puts_the_earlier_images_back(self):
        for count, after in ((3, 0), (3, 1), (10, 0), (10, 1), (10, 9)):
            with self.subTest(count=count, after=after):
                store = FakeStore()
                self.render("en-US", "iphone-6.9-lg", *"abcdefghij"[:count])
                self.sync(store)
                old = store.shown("en-US", self.PHONE)
                names = self.render("en-US", "iphone-6.9-lg", *"klmnopqrst"[:count])
                self.refuse_placements(store, after, times=1)
                with self.assertRaisesRegex(listing.Failure, "en-US iphone-6.9-lg: .*HTTP 500; its earlier images are back in place"):
                    self.sync(store)
                self.assertEqual(store.shown("en-US", self.PHONE), old)
                self.sync(store)
                self.assertEqual(store.shown("en-US", self.PHONE), names)

    def test_goes_on_when_only_the_answer_to_a_placement_was_lost(self):
        store = FakeStore()
        self.render("en-US", "iphone-6.9-lg", *"abcdefghij")
        self.sync(store)
        names = self.render("en-US", "iphone-6.9-lg", *"abcdefghXY")
        store.lost_answers = 1
        self.sync(store)
        self.assertEqual(store.shown("en-US", self.PHONE), names)

    def edit_before_placement(self, store, number, edit, fail=True):
        """Somebody else changes the group just before this run's placement `number`, which then fails."""
        seen = []

        def before(method, path):
            if (method, path) == ("POST", "/appAssetLibraryPlacements"):
                seen.append(path)
                if len(seen) == number:
                    edit()
                    if fail:
                        raise (fail if isinstance(fail, Exception) else listing.Failure("POST /appAssetLibraryPlacements: HTTP 409"))
        store.before = before

    def test_rollback_leaves_other_peoples_changes_alone(self):
        for count, theirs in ((3, "theirs.png"), (9, "theirs.png"), (3, None)):
            with self.subTest(count=count, theirs=theirs):
                store = FakeStore()
                self.render("en-US", "iphone-6.9-lg", *"abcdefghi"[:count])
                self.sync(store)
                old = store.shown("en-US", self.PHONE)
                self.render("en-US", "iphone-6.9-lg", *"klmnopqrs"[:count])
                self.edit_before_placement(store, 2, lambda: store.add("en-US", self.PHONE, theirs) if theirs
                                           else store.placements.pop(next(iter(store.placements))))
                with self.assertRaisesRegex(listing.Failure, "back in place; " + ("new images that may be somebody else's were left there: 1" if theirs else "run the command again")):
                    self.sync(store)
                self.assertEqual(store.shown("en-US", self.PHONE), old + [theirs] if theirs else old[1:])

    def test_success_leaves_what_somebody_else_added_until_the_next_run(self):
        store = FakeStore()
        names = self.render("en-US", "iphone-6.9-lg", "a", "b")
        self.edit_before_placement(store, 2, lambda: store.add("en-US", self.PHONE, "theirs.png"), fail=False)
        self.assertIn("left 1 that somebody else added meanwhile", self.sync(store))
        self.assertEqual(store.shown("en-US", self.PHONE), names + ["theirs.png"])

    def test_rollback_does_not_bring_back_what_somebody_else_removed_first(self):
        store = FakeStore()
        self.render("en-US", "iphone-6.9-lg", *"abcdefghij")
        self.sync(store)
        old, first = store.shown("en-US", self.PHONE), next(iter(store.placements))
        self.render("en-US", "iphone-6.9-lg", *"klmnopqrst")
        self.refuse_placements(store, times=1)
        refuse = store.before

        def before(method, path):
            if method == "DELETE" and path.endswith(f"/{first}"):
                store.placements.pop(first, None)
            refuse(method, path)
        store.before = before
        with self.assertRaisesRegex(listing.Failure, "back in place"):
            self.sync(store)
        self.assertEqual(store.shown("en-US", self.PHONE), old[1:])

    def test_same_image_from_somebody_else_is_used_and_never_removed(self):
        for later_failure in (False, True):
            with self.subTest(later_failure=later_failure):
                store = FakeStore()
                self.render("en-US", "iphone-6.9-lg", "a", "b")
                self.sync(store)
                old = store.shown("en-US", self.PHONE)
                names = self.render("en-US", "iphone-6.9-lg", "c", "d")

                def same_image():
                    image = next(i for i, a in store.images.items() if a["fileName"] == names[0])
                    store.placements["theirs"] = {"locale": "en-US", "group": self.PHONE, "type": "APP_SCREENSHOT", "image": image}
                self.edit_before_placement(store, 1, same_image, fail=listing.Unanswered("POST /appAssetLibraryPlacements: timed out"))
                if later_failure:
                    first, calls = store.before, []

                    def before(method, path):
                        first(method, path)
                        if (method, path) == ("POST", "/appAssetLibraryPlacements"):
                            calls.append(path)
                            if len(calls) == 1:  # the first one never gets here
                                raise listing.Failure("POST /appAssetLibraryPlacements: HTTP 409")
                    store.before = before
                    with self.assertRaisesRegex(listing.Failure, "back in place; new images that may be somebody else's were left there: 1"):
                        self.sync(store)
                    self.assertEqual(store.shown("en-US", self.PHONE), [*old, names[0]])
                else:
                    self.sync(store)
                    self.assertEqual(store.shown("en-US", self.PHONE), names)
                self.assertIn("theirs", store.placements)

    def test_rollback_keeps_an_order_somebody_else_made(self):
        for removed_index in (0, 4, 9):
            with self.subTest(removed_index=removed_index):
                store = FakeStore()
                images = list("abcdefghij")
                self.render("en-US", "iphone-6.9-lg", *images)
                self.sync(store)
                old = store.shown("en-US", self.PHONE)
                images[removed_index] = "X"
                self.render("en-US", "iphone-6.9-lg", *images)

                def swap():  # the second and third change places
                    ids = list(store.placements)
                    second = next(i for i in ids if store.images[store.placements[i]["image"]]["fileName"] == old[1])
                    order = [i for i in ids if i != second]
                    order.insert(order.index(next(i for i in ids if store.images[store.placements[i]["image"]]["fileName"] == old[2])) + 1, second)
                    store.placements = {i: store.placements[i] for i in order}
                self.edit_before_placement(store, 1, swap)
                with self.assertRaisesRegex(listing.Failure, "back in place"):
                    self.sync(store)
                self.assertEqual(store.shown("en-US", self.PHONE), [old[0], old[2], old[1], *old[3:]])

    def test_rollback_never_makes_room_by_removing_somebody_elses_image(self):
        store = FakeStore()
        self.render("en-US", "iphone-6.9-lg", *"abcdefghij")
        self.sync(store)
        old = store.shown("en-US", self.PHONE)
        self.render("en-US", "iphone-6.9-lg", *"Xbcdefghij")

        def before(method, path):
            if (method, path) == ("POST", "/appAssetLibraryPlacements") and "theirs.png" not in store.shown("en-US", self.PHONE):
                store.add("en-US", self.PHONE, "theirs.png")  # takes the place that was just freed
                raise listing.Failure("POST /appAssetLibraryPlacements: HTTP 409")
            if (method, path) == ("POST", "/appAssetLibraryPlacements"):
                raise listing.Failure("POST /appAssetLibraryPlacements: HTTP 409 the group is full")
        store.before = before
        with self.assertRaisesRegex(listing.Failure, "putting the earlier images back failed too .*the group is full"):
            self.sync(store)
        self.assertEqual(store.shown("en-US", self.PHONE), old[1:] + ["theirs.png"])

    def test_says_so_when_the_earlier_images_cannot_be_put_back(self):
        store = FakeStore()
        self.render("en-US", "iphone-6.9-lg", *"abcdefghij")
        self.sync(store)
        self.render("en-US", "iphone-6.9-lg", *"klmnopqrst")
        self.refuse_placements(store)
        with self.assertRaisesRegex(listing.Failure, "putting the earlier images back failed too"):
            self.sync(store)
        self.assertEqual(len(store.shown("en-US", self.PHONE)), 9)

    def test_render_that_changes_during_the_sync_is_not_uploaded(self):
        store = FakeStore()
        self.render("en-US", "iphone-6.9-lg", "a")

        def before(method, path):
            if path == "/apps/app/assetLibrary":
                self.render("en-US", "iphone-6.9-lg", "b")
        store.before = before
        with self.assertRaisesRegex(listing.Failure, "01_x.png changed while the command was running"):
            self.sync(store)
        self.assertEqual((store.writes, store.images), ([], {}))
        store.before = lambda method, path: None
        self.sync(store)
        self.assertEqual(store.shown("en-US", self.PHONE), [name for name, _, _ in listing.local_screenshots(self.previews, "en-US", "iphone-6.9-lg")])

    def test_reports_rejected_screenshots(self):
        store = FakeStore()
        self.render("en-US", "iphone-6.9-lg", "a", "b")
        self.sync(store)
        store.images[list(store.images)[1]]["state"] = "REJECTED"
        output = self.sync(store)
        self.assertIn("en-US iphone-6.9-lg: App Review rejected 02_x.png; change the image", output)
        self.assertNotIn("up to date", output)
        self.assertEqual(store.writes, [])
        self.render("en-US", "iphone-6.9-lg", "a", "b", "c")  # also when something else changes
        self.assertIn("App Review rejected 02_x.png", self.sync(store))
        self.render("en-US", "iphone-6.9-lg", "a", "d", "c")
        self.assertNotIn("rejected", self.sync(store))

    def test_recognises_uploads_from_before_names_had_checksums(self):
        store = FakeStore()
        self.render("en-US", "iphone-6.9-lg", "a", "b")
        files = [path for _, path, _ in listing.local_screenshots(self.previews, "en-US", "iphone-6.9-lg")]
        old = [{"fileName": f.name, "fileSize": f.stat().st_size, "sourceFileChecksum": hashlib.md5(f.read_bytes()).hexdigest()} for f in files]
        for attributes in old:
            store.add("en-US", self.PHONE, attributes["fileName"], attributes["fileSize"])
        store.old_sets["en-US"] = old
        self.assertIn("up to date", self.sync(store))
        # same name and size, other content
        old[1]["sourceFileChecksum"] = "0" * 32
        self.assertIn("add 1, remove 1, keep 1", self.sync(store, dry_run=True))
        # two different images that cannot be told apart, and no checksums at all: upload again
        store.old_sets["en-US"] = [{**old[0], "sourceFileChecksum": "1" * 32}, old[0], old[1]]
        self.assertIn("add 2, remove 2, keep 0", self.sync(store, dry_run=True))
        store.old_sets.clear()
        self.assertIn("add 2, remove 2, keep 0", self.sync(store, dry_run=True))

    def test_leaves_devices_and_languages_without_renders_alone(self):
        store = FakeStore(["de-DE", "en-US"])
        store.add("en-US", "IPAD_13_PROFILE", "old.png")
        self.render("en-US", "iphone-6.9-lg", "a")
        (self.root / "de-DE").mkdir()
        output = self.sync(store)
        self.assertIn("ipad-13: no renders (left alone)", output)
        self.assertIn("de-DE iphone-6.9-lg: no renders", output)
        self.assertEqual(store.shown("en-US", "IPAD_13_PROFILE"), ["old.png"])

    def test_needs_an_editable_version_and_a_localization(self):
        store = FakeStore(["en-US"])
        self.render("fi", "iphone-6.9-lg", "a")
        with self.assertRaisesRegex(listing.Failure, "fi: no localization in 2.0"):
            self.sync(store)
        store.version_state = "READY_FOR_DISTRIBUTION"
        with self.assertRaisesRegex(listing.Failure, "only while it is being prepared"):
            self.sync(store)
        self.assertEqual(store.writes, [])


class PagingTests(unittest.TestCase):
    def test_token_is_sent_only_to_the_api(self):
        client = listing.Client(lambda: "tok", "com.example.app")
        client.request = lambda *_, **__: {"data": [], "links": {"next": "https://example.com/v1/apps?cursor=1"}}
        with self.assertRaisesRegex(listing.Failure, "unexpected next page"):
            client.get_all("/apps")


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

    def test_replaces_one_banner_and_keeps_it_when_that_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, art = Path(tmp) / "listing", Path(tmp) / "art"
            (root / "en-US").mkdir(parents=True)
            ScreenshotTests.png(art / "en-US" / "header.png", 3840, 1646)
            store, shown = FakeStore(), ("en-US", "DEFAULT_PROFILE", "PRODUCT_PAGE_HEADER_ASSET")
            store.add(shown[0], shown[1], "old.png", kind=shown[2])

            def sync():
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    listing.banners(store, root, art, "2.0", [], False)
                return output.getvalue()

            ScreenshotSyncTests.refuse_placements(store, times=1)
            with self.assertRaisesRegex(listing.Failure, "en-US header: .*back in place"):
                sync()
            self.assertEqual(store.shown(*shown), ["old.png"])
            sync()
            self.assertEqual(store.shown(*shown), [listing.banner_name("header", art / "en-US" / "header.png")])
            self.assertIn("up to date", sync())
            list(store.images.values())[-1]["state"] = "REJECTED"
            self.assertIn("App Review rejected it", sync())


if __name__ == "__main__":
    unittest.main()
