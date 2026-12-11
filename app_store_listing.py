#!/usr/bin/env python3
"""Keep an iOS or macOS App Store listing (every language) in Git and sync it with App Store Connect.

Each language is a folder named by its App Store Connect locale (`en-US`, `de-DE`, `ja`, ...) with one text file per field (FIELDS below).
A missing file leaves that field alone in App Store Connect; a language folder that is missing leaves that language alone.

  app-store-listing check
  app-store-listing pull [--version 1.4.0] [--locale en-US ...]
  app-store-listing push --version 1.4.0 [--locale de-DE ...] [--dry-run]
  app-store-listing screenshots --version 1.4.0 --previews ./previews [--locale ...] [--dry-run]
  app-store-listing banners --version 1.4.0 --art ./banners [--locale ...] [--dry-run]

Configuration comes from `app-store.conf` in the listing directory (or `--conf`) and environment variables:
  BUNDLE_ID, PLATFORM (config) / ASC_PLATFORM (env; IOS or MAC_OS, default IOS), ASC_ISSUER_ID, ASC_KEY_ID,
  optional ASC_KEY_PATH (default: ~/.appstoreconnect/private_keys/AuthKey_<ASC_KEY_ID>.p8).

Standard library only; signs JWTs with openssl.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.appstoreconnect.apple.com/v1"
MAX_SCREENSHOTS = 10

# Platform -> {store-previews target folder: (App Store Connect display type, accepted sizes)}
PLATFORM_SCREENSHOT_TARGETS: dict[str, dict[str, tuple[str, set[tuple[int, int]]]]] = {
    "IOS": {
        "iphone-6.9-lg": ("APP_IPHONE_67", {(1290, 2796), (1320, 2868), (1260, 2736)}),
        "ipad-13": ("APP_IPAD_PRO_3GEN_129", {(2048, 2732), (2064, 2752)}),
    },
    "MAC_OS": {
        "mac-16": ("APP_DESKTOP", {(1280, 800), (1440, 900), (2560, 1600), (2880, 1800)}),
    },
}

# file name -> (resource, API attribute, character limit or None)
FIELDS = {
    "name": ("appInfo", "name", 30),
    "subtitle": ("appInfo", "subtitle", 30),
    "privacy_policy_url": ("appInfo", "privacyPolicyUrl", None),
    "promotional_text": ("version", "promotionalText", 170),
    "description": ("version", "description", 4000),
    "keywords": ("version", "keywords", 100),
    "whats_new": ("version", "whatsNew", 4000),
    "support_url": ("version", "supportUrl", None),
    "marketing_url": ("version", "marketingUrl", None),
}
REQUIRED = ("name", "description", "keywords", "support_url")
LOCALES = {
    "ar-SA", "ca", "cs", "da", "de-DE", "el", "en-AU", "en-CA", "en-GB", "en-US", "es-ES", "es-MX", "fi", "fr-CA", "fr-FR", "he", "hi", "hr",
    "hu", "id", "it", "ja", "ko", "ms", "nl-NL", "no", "pl", "pt-BR", "pt-PT", "ro", "ru", "sk", "sv", "th", "tr", "uk", "vi", "zh-Hans",
    "zh-Hant",
}
EDITABLE_STATES = {"PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "REJECTED", "METADATA_REJECTED", "INVALID_BINARY"}
LIVE_STATES = {"READY_FOR_SALE", "READY_FOR_DISTRIBUTION"}


class Failure(Exception):
    pass


# Local files

def locale_dirs(root: Path) -> list[Path]:
    return sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith((".", "_")))


def read_locale(folder: Path) -> dict[str, str]:
    values = {}
    for path in sorted(folder.iterdir()):
        if path.suffix == ".txt" and path.stem in FIELDS:
            values[path.stem] = path.read_text(encoding="utf-8").rstrip("\n")
    return values


def write_locale(folder: Path, values: dict[str, str]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for field, value in values.items():
        (folder / f"{field}.txt").write_text(value + "\n", encoding="utf-8")


def words(text: str) -> set[str]:
    return {w for w in re.split(r"[\W_]+", text.casefold()) if w}


def check_locale(locale: str, values: dict[str, str], extra_files: list[str]) -> list[str]:
    problems = [f"{locale}: unknown locale (App Store Connect codes: {', '.join(sorted(LOCALES))})"] if locale not in LOCALES else []
    problems += [f"{locale}/{name}: unknown file (fields: {', '.join(f'{f}.txt' for f in FIELDS)})" for name in extra_files]
    for field in REQUIRED:
        if not values.get(field, "").strip():
            problems.append(f"{locale}/{field}.txt: required")
    for field, value in values.items():
        limit = FIELDS[field][2]
        if limit and len(value) > limit:
            problems.append(f"{locale}/{field}.txt: {len(value)} characters, limit {limit}")
        if field.endswith("_url") and value and not value.startswith("https://"):
            problems.append(f"{locale}/{field}.txt: not an https URL")
        if field in ("name", "subtitle", "keywords") and "\n" in value:
            problems.append(f"{locale}/{field}.txt: must be one line")
    keywords = values.get("keywords", "")
    if keywords:
        terms = keywords.split(",")
        if any(t != t.strip() for t in terms):
            problems.append(f"{locale}/keywords.txt: spaces around commas waste characters")
        if any(not t.strip() for t in terms):
            problems.append(f"{locale}/keywords.txt: empty keyword")
        folded = [t.strip().casefold() for t in terms]
        repeated = sorted({t for t in folded if folded.count(t) > 1})
        if repeated:
            problems.append(f"{locale}/keywords.txt: repeated {', '.join(repeated)}")
        in_title = sorted(words(keywords) & words(values.get("name", "") + " " + values.get("subtitle", "")))
        if in_title:
            problems.append(f"{locale}/keywords.txt: already in the name or subtitle: {', '.join(in_title)}")
    return problems


def check(root: Path) -> list[str]:
    problems = []
    folders = locale_dirs(root)
    if not folders:
        problems.append(f"{root}: no locale folders")
    for folder in folders:
        extra = sorted(p.name for p in folder.iterdir() if not (p.suffix == ".txt" and p.stem in FIELDS))
        problems += check_locale(folder.name, read_locale(folder), extra)
    return problems


# Configuration and App Store Connect auth

def read_conf(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    conf = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Z_]+)=(?:'([^']*)'|\"([^\"]*)\"|([^#\"'$]*?))\s*(?:#.*)?", stripped)
        if match:
            value = next(g for g in match.groups()[1:] if g is not None)
            conf[match[1]] = value.strip()
    return conf


def resolve_platform(conf: dict[str, str], override: str | None = None) -> str:
    platform = (override or os.environ.get("ASC_PLATFORM") or conf.get("PLATFORM") or "IOS").upper()
    if platform not in PLATFORM_SCREENSHOT_TARGETS:
        raise Failure(f"unsupported platform {platform!r} (expected one of: {', '.join(sorted(PLATFORM_SCREENSHOT_TARGETS))})")
    return platform


def screenshot_targets_for(platform: str, conf: dict[str, str] | None = None) -> dict[str, tuple[str, set[tuple[int, int]]]]:
    targets = dict(PLATFORM_SCREENSHOT_TARGETS[platform])
    custom_target = (conf or {}).get("SCREENSHOT_TARGET")
    if custom_target and platform == "MAC_OS":
        _, sizes = targets["mac-16"]
        return {custom_target: ("APP_DESKTOP", sizes)}
    return targets


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def der_to_raw(signature: bytes) -> bytes:
    """openssl writes an ECDSA signature as DER (SEQUENCE of two INTEGERs); JWS ES256 wants r || s, 32 bytes each."""
    if signature[0] != 0x30:
        raise Failure("unexpected ECDSA signature from openssl")
    index = 3 if signature[1] & 0x80 else 2
    parts = []
    for _ in range(2):
        if signature[index] != 0x02:
            raise Failure("unexpected ECDSA signature from openssl")
        length = signature[index + 1]
        value = signature[index + 2:index + 2 + length].lstrip(b"\0")
        if len(value) > 32:
            raise Failure("unexpected ECDSA signature from openssl")
        parts.append(value.rjust(32, b"\0"))
        index += 2 + length
    return b"".join(parts)


def token(key_id: str, issuer: str, key_path: Path) -> str:
    now = int(time.time())
    header = b64url(json.dumps({"alg": "ES256", "kid": key_id, "typ": "JWT"}).encode())
    payload = b64url(json.dumps({"iss": issuer, "iat": now, "exp": now + 1200, "aud": "appstoreconnect-v1"}).encode())
    signing_input = f"{header}.{payload}".encode()
    result = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key_path)], input=signing_input, capture_output=True, check=False)
    if result.returncode:
        raise Failure(f"openssl could not sign with {key_path}: {result.stderr.decode().strip()}")
    return f"{header}.{payload}.{b64url(der_to_raw(result.stdout))}"


class Client:
    # tokens live 20 minutes and screenshot processing waits can run longer, so sign a fresh one after 15
    TOKEN_LIFETIME = 900

    def __init__(self, sign, bundle_id: str, platform: str = "IOS"):
        self.sign = sign
        self.bundle_id = bundle_id
        self.platform = platform
        self.signed_at = 0.0
        self.token = ""

    @property
    def bearer(self) -> str:
        if time.monotonic() - self.signed_at > self.TOKEN_LIFETIME:
            self.token = self.sign()
            self.signed_at = time.monotonic()
        return self.token

    def request(self, method: str, path: str, body: dict | None = None, retries: int = 0, **query: str) -> dict:
        url = API + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": f"Bearer {self.bearer}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as response:
                text = response.read()
        except urllib.error.HTTPError as error:
            if error.code >= 500 and retries:
                time.sleep(2)
                return self.request(method, path, body, retries - 1, **query)
            try:
                details = "; ".join(e.get("detail") or e.get("title", "") for e in json.loads(error.read()).get("errors", []))
            except ValueError:
                details = ""
            raise Failure(f"{method} {path}: HTTP {error.code} {details}".rstrip()) from None
        except (urllib.error.URLError, TimeoutError) as error:
            if retries:
                time.sleep(2)
                return self.request(method, path, body, retries - 1, **query)
            raise Failure(f"{method} {path}: {getattr(error, 'reason', error)}; run the command again (it sends only what still differs)") from None
        return json.loads(text) if text else {}

    def get(self, path: str, **query: str) -> list[dict]:
        # App Store Connect answers reads with an occasional transient 500 or timeout; writes are not retried
        return self.request("GET", path, retries=2, **query)["data"]


def connect(conf_path: Path, platform_override: str | None = None) -> tuple[Client, dict[str, str]]:
    conf = read_conf(conf_path)
    key_id = os.environ.get("ASC_KEY_ID") or conf.get("ASC_KEY_ID")
    issuer = os.environ.get("ASC_ISSUER_ID") or conf.get("ASC_ISSUER_ID")
    bundle_id = os.environ.get("BUNDLE_ID") or conf.get("BUNDLE_ID")
    if not bundle_id:
        raise Failure(f"BUNDLE_ID missing (set it in {conf_path} or BUNDLE_ID env var)")
    if not issuer:
        raise Failure(f"ASC_ISSUER_ID missing (set it in {conf_path} or ASC_ISSUER_ID env var)")
    if not key_id:
        raise Failure(f"ASC_KEY_ID missing (set it in {conf_path} or ASC_KEY_ID env var)")
    platform = resolve_platform(conf, platform_override)
    raw_key_path = os.environ.get("ASC_KEY_PATH") or conf.get("ASC_KEY_PATH")
    key_path = Path(raw_key_path).expanduser() if raw_key_path else Path.home() / ".appstoreconnect" / "private_keys" / f"AuthKey_{key_id}.p8"
    if not key_path.is_file():
        raise Failure(f"the App Store Connect API key is not at {key_path} (set ASC_KEY_PATH or ASC_KEY_ID)")
    return Client(lambda: token(key_id, issuer, key_path), bundle_id, platform=platform), conf


def state(resource: dict) -> str:
    attributes = resource["attributes"]
    return attributes.get("appVersionState") or attributes.get("state") or attributes.get("appStoreState") or ""


def find_app(client: Client) -> str:
    apps = client.get("/apps", **{"filter[bundleId]": client.bundle_id})
    if not apps:
        raise Failure(f"no app with bundle ID {client.bundle_id} for this API key")
    return apps[0]["id"]


def find_version(client: Client, app: str, version: str | None) -> dict:
    versions = client.get(f"/apps/{app}/appStoreVersions", **{"filter[platform]": client.platform, "limit": "200"})
    if version:
        matches = [v for v in versions if v["attributes"]["versionString"] == version]
        if not matches:
            known = ", ".join(v["attributes"]["versionString"] for v in versions[:5])
            raise Failure(f"no {client.platform} version {version} in App Store Connect (newest: {known}); create it there first")
        return matches[0]
    live = [v for v in versions if state(v) in LIVE_STATES]
    if not live:
        raise Failure("no live version; pass --version")
    return live[0]


def find_app_info(client: Client, app: str, editable: bool) -> dict:
    """An app has one live appInfo and, while a version is being prepared, a second one that takes the next name and subtitle."""
    infos = client.get(f"/apps/{app}/appInfos")
    preferred = [i for i in infos if (state(i) not in LIVE_STATES) == editable]
    return (preferred or infos)[0]


def remote_localizations(client: Client, version: dict, app_info: dict) -> dict[str, dict]:
    """locale -> {"appInfo": resource, "version": resource}"""
    result: dict[str, dict] = {}
    for kind, path in (("appInfo", f"/appInfos/{app_info['id']}/appInfoLocalizations"),
                       ("version", f"/appStoreVersions/{version['id']}/appStoreVersionLocalizations")):
        for resource in client.get(path, limit="200"):
            result.setdefault(resource["attributes"]["locale"], {})[kind] = resource
    return result


def remote_values(resources: dict) -> dict[str, str]:
    values = {}
    for field, (kind, attribute, _) in FIELDS.items():
        value = resources.get(kind, {}).get("attributes", {}).get(attribute)
        if value is not None:
            values[field] = value
    return values


def plan_changes(local: dict[str, str], resources: dict) -> dict[str, dict[str, str]]:
    """kind -> {attribute: new value} for the fields whose local text differs from App Store Connect."""
    remote = remote_values(resources)
    changes: dict[str, dict[str, str]] = {}
    for field, value in local.items():
        if remote.get(field, "") != value:
            kind, attribute, _ = FIELDS[field]
            changes.setdefault(kind, {})[attribute] = value
    return changes


def pull(client: Client, root: Path, version_string: str | None, only: list[str]) -> None:
    app = find_app(client)
    version = find_version(client, app, version_string)
    app_info = find_app_info(client, app, editable=bool(version_string) and state(version) not in LIVE_STATES)
    print(f"pulling {version['attributes']['versionString']} ({state(version)})")
    for locale, resources in sorted(remote_localizations(client, version, app_info).items()):
        if only and locale not in only:
            continue
        values = remote_values(resources)
        write_locale(root / locale, values)
        print(f"  {locale}: {', '.join(sorted(values))}")


def push(client: Client, root: Path, version_string: str, only: list[str], dry_run: bool) -> None:
    app = find_app(client)
    version = find_version(client, app, version_string)
    version_state = state(version)
    app_info = find_app_info(client, app, editable=True)
    remote = remote_localizations(client, version, app_info)
    print(f"{'dry run: ' if dry_run else ''}pushing to {version_string} ({version_state}); app info {state(app_info)}")
    folders = [f for f in locale_dirs(root) if not only or f.name in only]
    missing = sorted(set(only) - {f.name for f in folders})
    if missing:
        raise Failure(f"no folder for {', '.join(missing)}")
    plan = []  # (locale, resources, kind, attributes); every change is validated before the first one is sent
    for folder in folders:
        resources = remote.get(folder.name, {})
        changes = plan_changes(read_locale(folder), resources)
        if not changes:
            print(f"  {folder.name}: up to date")
        for kind, attributes in changes.items():
            print(f"  {folder.name}: {'update' if kind in resources else 'create'} {kind} {', '.join(sorted(attributes))}")
            plan.append((folder.name, resources, kind, attributes))
    for locale, _, kind, attributes in plan:
        if kind == "version" and version_state not in EDITABLE_STATES and set(attributes) != {"promotionalText"}:
            raise Failure(f"{locale}: version {version_string} is {version_state}; only promotional text can change now")
        if kind == "appInfo" and state(app_info) in LIVE_STATES:
            raise Failure(f"{locale}: name and subtitle can change only while a new version is being prepared")
    if dry_run:
        plan = []
    for locale, resources, kind, attributes in plan:
        resource_type = {"appInfo": "appInfoLocalizations", "version": "appStoreVersionLocalizations"}[kind]
        if kind == "appInfo" and kind not in resources:
            # creating a language's version localization also creates its app info localization (with the primary language's name)
            created = {r["attributes"]["locale"]: r for r in client.get(f"/appInfos/{app_info['id']}/appInfoLocalizations", limit="200")}
            if locale in created:
                resources = {**resources, kind: created[locale]}
        if kind in resources:
            body = {"data": {"type": resource_type, "id": resources[kind]["id"], "attributes": attributes}}
            client.request("PATCH", f"/{resource_type}/{resources[kind]['id']}", body)
        else:
            parent = {"appInfo": ("appInfo", "appInfos", app_info["id"]), "version": ("appStoreVersion", "appStoreVersions", version["id"])}[kind]
            body = {"data": {"type": resource_type, "attributes": {"locale": locale, **attributes},
                             "relationships": {parent[0]: {"data": {"type": parent[1], "id": parent[2]}}}}}
            client.request("POST", f"/{resource_type}", body)
    for locale in sorted(set(remote) - {f.name for f in locale_dirs(root)}):
        print(f"  {locale}: in App Store Connect but has no folder here (left alone)")


# Screenshots

def png_size(path: Path) -> tuple[int, int]:
    header = path.read_bytes()[:24]
    if header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        raise Failure(f"{path}: not a PNG")
    return int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big")


def local_screenshots(previews: Path, locale: str, target: str) -> list[tuple[str, Path, str]]:
    """(file name, path, MD5) in display order: the rendered NN_*.png files of the locale's target folder."""
    folder = previews / locale / target
    files = sorted(folder.glob("*.png")) if folder.is_dir() else []
    return [(f.name, f, hashlib.md5(f.read_bytes()).hexdigest()) for f in files]


def check_screenshots(locale: str, target: str, files: list[tuple[str, Path, str]],
                      targets: dict[str, tuple[str, set[tuple[int, int]]]] | None = None) -> list[str]:
    targets = targets or PLATFORM_SCREENSHOT_TARGETS["IOS"]
    display_type, sizes = targets[target]
    where = f"{locale}/{target}"
    problems = [f"{where}: {len(files)} screenshots, limit {MAX_SCREENSHOTS}"] if len(files) > MAX_SCREENSHOTS else []
    for name, path, _ in files:
        if png_size(path) not in sizes:
            problems.append(f"{where}/{name}: {'x'.join(map(str, png_size(path)))}, not a {display_type} size")
    return problems


def screenshot_set(client: Client, localization: dict, display_type: str) -> tuple[dict | None, list[dict]]:
    sets = [s for s in client.get(f"/appStoreVersionLocalizations/{localization['id']}/appScreenshotSets")
            if s["attributes"]["screenshotDisplayType"] == display_type]
    if not sets:
        return None, []
    return sets[0], client.get(f"/appScreenshotSets/{sets[0]['id']}/appScreenshots", limit="200")


def upload_screenshot(client: Client, set_id: str, name: str, path: Path, checksum: str) -> str:
    data = path.read_bytes()
    reserved = client.request("POST", "/appScreenshots", {"data": {
        "type": "appScreenshots", "attributes": {"fileName": name, "fileSize": len(data)},
        "relationships": {"appScreenshotSet": {"data": {"type": "appScreenshotSets", "id": set_id}}}}})["data"]
    for operation in reserved["attributes"]["uploadOperations"]:
        part = data[operation["offset"]:operation["offset"] + operation["length"]]
        headers = {h["name"]: h["value"] for h in operation.get("requestHeaders") or []}
        req = urllib.request.Request(operation["url"], data=part, method=operation["method"], headers=headers)
        try:
            urllib.request.urlopen(req, timeout=120).close()
        except (urllib.error.URLError, TimeoutError) as error:
            raise Failure(f"uploading {name}: {getattr(error, 'reason', error)}; run the command again") from None
    # committing and ordering set the same values when repeated, so unlike the other writes they retry a transient error
    client.request("PATCH", f"/appScreenshots/{reserved['id']}", {"data": {
        "type": "appScreenshots", "id": reserved["id"], "attributes": {"uploaded": True, "sourceFileChecksum": checksum}}}, retries=2)
    return reserved["id"]


def delivery_state(screenshot: dict) -> str | None:
    return (screenshot["attributes"].get("assetDeliveryState") or {}).get("state")


def set_matches(current: list[dict], files: list[tuple[str, Path, str]]) -> bool:
    """The same images in the same order, by checksum; file names may differ (a set reordered in place keeps the names it was uploaded
    with). App Store Connect reports the checksum only once an upload is processed, so a committed upload still processing
    (UPLOAD_COMPLETE) matches by name; re-uploading it would only restart processing."""
    if len(current) != len(files):
        return False
    return all(s["attributes"].get("sourceFileChecksum") == checksum
               or (s["attributes"].get("sourceFileChecksum") is None and delivery_state(s) == "UPLOAD_COMPLETE"
                   and s["attributes"]["fileName"] == name)
               for s, (name, _, checksum) in zip(current, files))


def reordered_ids(current: list[dict], files: list[tuple[str, Path, str]]) -> list[str] | None:
    """The ids of the set's screenshots in the local order when the set holds the exact local images (by checksum) in another order;
    None when anything must be uploaded or removed. A screenshot without a checksum yet (still processing) never matches."""
    if len(current) != len(files):
        return None
    by_checksum: dict[str, list[str]] = {}
    for screenshot in current:
        checksum = screenshot["attributes"].get("sourceFileChecksum")
        if checksum is None:
            return None
        by_checksum.setdefault(checksum, []).append(screenshot["id"])
    ids = []
    for _, _, checksum in files:
        if not by_checksum.get(checksum):
            return None
        ids.append(by_checksum[checksum].pop(0))
    return ids or None


def wait_for_processing(client: Client, ids: list[str], timeout: float = 600) -> tuple[list[str], list[str]]:
    """Apple processes uploads asynchronously; returns (failures, ids still processing at the timeout)."""
    pending, problems, deadline = set(ids), [], time.time() + timeout
    while pending and time.time() < deadline:
        for screenshot_id in sorted(pending):
            delivery = client.request("GET", f"/appScreenshots/{screenshot_id}", retries=2)["data"]["attributes"]
            status = (delivery.get("assetDeliveryState") or {}).get("state")
            if status == "COMPLETE":
                pending.discard(screenshot_id)
            elif status == "FAILED":
                pending.discard(screenshot_id)
                errors = (delivery.get("assetDeliveryState") or {}).get("errors") or []
                problems.append(f"{delivery.get('fileName')}: processing failed {'; '.join(e.get('description', '') for e in errors)}".rstrip())
        if pending:
            time.sleep(5)
    return problems, sorted(pending)


def screenshots(client: Client, root: Path, previews: Path, version_string: str, only: list[str], dry_run: bool,
                targets: dict[str, tuple[str, set[tuple[int, int]]]] | None = None) -> None:
    targets = targets or PLATFORM_SCREENSHOT_TARGETS[client.platform]
    app = find_app(client)
    version = find_version(client, app, version_string)
    if state(version) not in EDITABLE_STATES:
        raise Failure(f"version {version_string} is {state(version)}; screenshots can change only while it is being prepared")
    localizations = {r["attributes"]["locale"]: r for r in client.get(f"/appStoreVersions/{version['id']}/appStoreVersionLocalizations", limit="200")}
    locales = [f.name for f in locale_dirs(root) if not only or f.name in only]
    missing = sorted(set(only) - set(locales))
    if missing:
        raise Failure(f"no folder for {', '.join(missing)}")
    print(f"{'dry run: ' if dry_run else ''}screenshots for {version_string} ({state(version)}) from {previews}")
    # (label, localization, display type, set, current screenshots, files, reorder); everything is checked before the first write
    plan, problems = [], []
    for locale in locales:
        for target, (display_type, _) in targets.items():
            label = f"{locale} {target}"
            files = local_screenshots(previews, locale, target)
            if not files:
                print(f"  {label}: no renders (App Store Connect shows the primary language's screenshots)")
                continue
            problems += check_screenshots(locale, target, files, targets=targets)
            if locale not in localizations:
                problems.append(f"{locale}: no localization in {version_string}; run push first")
                continue
            current_set, current = screenshot_set(client, localizations[locale], display_type)
            if set_matches(current, files):
                processing = sum(delivery_state(s) == "UPLOAD_COMPLETE" for s in current)
                print(f"  {label}: up to date" + (f" ({processing} still processing in App Store Connect)" if processing else ""))
                continue
            order = reordered_ids(current, files)
            if order:
                print(f"  {label}: reorder {len(order)} (nothing to upload)")
            else:
                print(f"  {label}: replace {len(current)} with {len(files)} ({', '.join(n for n, _, _ in files)})")
            plan.append((label, localizations[locale], display_type, current_set, current, files, order))
    if problems:
        raise Failure("\n".join(problems))
    if dry_run:
        return
    if plan:
        _ = client.bearer  # ensure we have a freshly signed token before deleting any existing screenshots
    uploaded = []  # every language is uploaded before waiting, so one slow image does not hold up the rest
    for label, localization, display_type, current_set, current, files, order in plan:
        if order:
            client.request("PATCH", f"/appScreenshotSets/{current_set['id']}/relationships/appScreenshots",
                           {"data": [{"type": "appScreenshots", "id": i} for i in order]}, retries=2)
            print(f"  {label}: reordered {len(order)}")
            continue
        if current_set is None:
            current_set = client.request("POST", "/appScreenshotSets", {"data": {
                "type": "appScreenshotSets", "attributes": {"screenshotDisplayType": display_type},
                "relationships": {"appStoreVersionLocalization": {"data": {"type": "appStoreVersionLocalizations", "id": localization["id"]}}}}})["data"]
        for screenshot in current:
            client.request("DELETE", f"/appScreenshots/{screenshot['id']}")
        ids = [upload_screenshot(client, current_set["id"], name, path, checksum) for name, path, checksum in files]
        client.request("PATCH", f"/appScreenshotSets/{current_set['id']}/relationships/appScreenshots",
                       {"data": [{"type": "appScreenshots", "id": i} for i in ids]}, retries=2)
        uploaded += ids
        print(f"  {label}: uploaded {len(ids)}")
    if not uploaded:
        return
    print(f"waiting for App Store Connect to process {len(uploaded)} screenshots")
    failed, pending = wait_for_processing(client, uploaded)
    if pending:
        print(f"  {len(pending)} still processing; run with --dry-run later: it reports them until they finish", file=sys.stderr)
    if failed:
        raise Failure("; ".join(failed) + "; run the command again to replace those sets")


# Header and search results art: one image per placement per localization, kept in the app's Asset Library
BANNER_PLACEMENTS = {
    "header": ("PRODUCT_PAGE_HEADER_ASSET", {(3840, 1646)}),
    "search": ("APP_STORE_SEARCH_RESULTS_ASSET", {(w, w * 2 // 3) for w in range(1920, 3841, 3)}),
}
BANNER_PROCESSING = {"AWAITING_UPLOAD", "UPLOAD_COMPLETE"}


def banner_name(kind: str, path: Path) -> str:
    # the checksum in the name is how a later run recognises an image that is already in place
    return f"{kind}-{hashlib.md5(path.read_bytes()).hexdigest()[:12]}.png"


def current_banners(client: Client, localization: dict) -> dict[str, tuple[dict, dict | None]]:
    placements = client.get(f"/appStoreVersionLocalizations/{localization['id']}/placements", limit="200")
    found = {}
    for kind, (placement_type, _) in BANNER_PLACEMENTS.items():
        for placement in placements:
            if placement["attributes"]["placementType"] == placement_type:
                # the image relationship cannot be fetched directly, only included
                included = client.request("GET", f"/appAssetLibraryPlacements/{placement['id']}", retries=2, include="image").get("included") or []
                found[kind] = (placement, included[0] if included else None)
    return found


def upload_banner(client: Client, library: str, name: str, path: Path) -> str:
    data = path.read_bytes()
    started = time.time()
    print(f"    {name}: uploading {len(data) / 1e6:.1f} MB", flush=True)
    reserved = client.request("POST", "/appAssetLibraryImages", {"data": {
        "type": "appAssetLibraryImages", "attributes": {"category": "CREATIVE_ASSETS", "fileName": name, "fileSize": len(data)},
        "relationships": {"assetLibrary": {"data": {"type": "appAssetLibraries", "id": library}}}}})["data"]
    for operation in reserved["attributes"]["uploadOperations"]:
        part = data[operation["offset"]:operation["offset"] + operation["length"]]
        headers = {h["name"]: h["value"] for h in operation.get("requestHeaders") or []}
        req = urllib.request.Request(operation["url"], data=part, method=operation["method"], headers=headers)
        try:
            urllib.request.urlopen(req, timeout=120).close()
        except (urllib.error.URLError, TimeoutError) as error:
            raise Failure(f"uploading {name}: {getattr(error, 'reason', error)}; run the command again") from None
    client.request("PATCH", f"/appAssetLibraryImages/{reserved['id']}", {"data": {
        "type": "appAssetLibraryImages", "id": reserved["id"], "attributes": {"uploaded": True}}}, retries=2)
    print(f"    {name}: uploaded in {time.time() - started:.0f} s", flush=True)
    return reserved["id"]


def wait_for_banners(client: Client, names: dict[str, str], timeout: float = 1800) -> list[str]:
    """Processing a single image can take minutes, so every image is uploaded before any is waited for."""
    pending, problems, started = dict(names), [], time.time()
    while pending:
        for image_id, name in sorted(pending.items()):
            image = client.request("GET", f"/appAssetLibraryImages/{image_id}", retries=2)["data"]["attributes"]
            status = image.get("state")
            if status in BANNER_PROCESSING:
                continue
            del pending[image_id]
            print(f"    {name}: {status} after {time.time() - started:.0f} s ({len(pending)} left)", flush=True)
            if "FAIL" in str(status):
                problems.append(f"{name}: processing failed ({status}) {json.dumps(image.get('stateDetails') or '')}")
        if pending and time.time() - started > timeout:
            raise Failure(f"{len(pending)} images still processing after {timeout / 60:.0f} minutes; run the command again later "
                          "(already uploaded images are uploaded again, since they are not placed yet)")
        if pending:
            time.sleep(10)
    return problems


def banners(client: Client, root: Path, art: Path, version_string: str, only: list[str], dry_run: bool) -> None:
    if client.platform != "IOS":
        raise Failure(f"banners are supported only for IOS apps (current platform: {client.platform})")
    locales = [f.name for f in locale_dirs(root) if not only or f.name in only]
    missing = sorted(set(only) - set(locales))
    if missing:
        raise Failure(f"no folder for {', '.join(missing)}")
    app = find_app(client)
    version = find_version(client, app, version_string)
    if state(version) not in EDITABLE_STATES:
        raise Failure(f"version {version_string} is {state(version)}; banners can change only while it is being prepared")
    localizations = {r["attributes"]["locale"]: r for r in client.get(f"/appStoreVersions/{version['id']}/appStoreVersionLocalizations", limit="200")}
    print(f"{'dry run: ' if dry_run else ''}banners for {version_string} ({state(version)}) from {art}")
    plan, problems = [], []
    for locale in locales:
        current = None
        for kind, (placement_type, sizes) in BANNER_PLACEMENTS.items():
            path = art / locale / f"{kind}.png"
            if not path.is_file():
                continue
            if png_size(path) not in sizes:
                problems.append(f"{path}: {png_size(path)} is not a {kind} size")
                continue
            if locale not in localizations:
                problems.append(f"{locale}: no localization in {version_string}; run push first")
                continue
            if current is None:
                current = current_banners(client, localizations[locale])
            name = banner_name(kind, path)
            placement, image = current.get(kind, (None, None))
            if image and image["attributes"].get("fileName") == name:
                print(f"  {locale} {kind}: up to date ({image['attributes'].get('state')})")
                continue
            print(f"  {locale} {kind}: {'replace' if placement else 'add'} {name}")
            plan.append((locale, kind, placement_type, localizations[locale], placement, name, path))
    if problems:
        raise Failure("\n".join(problems))
    if dry_run or not plan:
        return
    library = client.request("GET", f"/apps/{app}/assetLibrary")["data"]["id"]
    uploaded = [(item, upload_banner(client, library, item[5], item[6])) for item in plan]
    print(f"waiting for App Store Connect to process {len(uploaded)} images", flush=True)
    failed = wait_for_banners(client, {image_id: item[5] for item, image_id in uploaded})
    if failed:
        raise Failure("; ".join(failed) + "; nothing was placed for those, run the command again")
    for (locale, kind, placement_type, localization, placement, name, path), image_id in uploaded:
        if placement:  # placements cannot be edited, only replaced
            client.request("DELETE", f"/appAssetLibraryPlacements/{placement['id']}")
        client.request("POST", "/appAssetLibraryPlacements", {"data": {
            "type": "appAssetLibraryPlacements",
            "attributes": {"placementType": placement_type, "placementGroup": "DEFAULT_PROFILE"},
            "relationships": {"appStoreVersionLocalization": {"data": {"type": "appStoreVersionLocalizations", "id": localization["id"]}},
                              "image": {"data": {"type": "appAssetLibraryImages", "id": image_id}}}}})
        print(f"  {locale} {kind}: placed {name}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="app-store-listing", description=__doc__.split("\n")[0])
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="listing directory (default: current directory)")
    parser.add_argument("--conf", type=Path, default=None, help="config file (default: <root>/app-store.conf)")
    parser.add_argument("--platform", choices=sorted(PLATFORM_SCREENSHOT_TARGETS), default=None,
                        help="App Store platform (overrides PLATFORM in app-store.conf; default: IOS)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    pull_parser = commands.add_parser("pull")
    pull_parser.add_argument("--version")
    pull_parser.add_argument("--locale", action="append", default=[])
    push_parser = commands.add_parser("push")
    push_parser.add_argument("--version", required=True)
    push_parser.add_argument("--locale", action="append", default=[])
    push_parser.add_argument("--dry-run", action="store_true")
    shots_parser = commands.add_parser("screenshots")
    shots_parser.add_argument("--version", required=True)
    shots_parser.add_argument("--previews", type=Path, required=True,
                              help="store-previews output folder (<locale>/<target>/NN_*.png)")
    shots_parser.add_argument("--locale", action="append", default=[])
    shots_parser.add_argument("--dry-run", action="store_true")
    banners_parser = commands.add_parser("banners")
    banners_parser.add_argument("--version", required=True)
    banners_parser.add_argument("--art", type=Path, required=True, help="banner folder (<locale>/header.png and search.png)")
    banners_parser.add_argument("--locale", action="append", default=[])
    banners_parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    root = args.root.expanduser().resolve()
    conf_path = args.conf.expanduser().resolve() if args.conf else root / "app-store.conf"
    try:
        if args.command == "pull":
            client, _ = connect(conf_path, args.platform)
            pull(client, root, args.version, args.locale)
            return 0
        if args.command == "banners":
            client, _ = connect(conf_path, args.platform)
            banners(client, root, args.art.expanduser(), args.version, args.locale, args.dry_run)
            return 0
        if args.command == "screenshots":
            client, conf = connect(conf_path, args.platform)
            targets = screenshot_targets_for(client.platform, conf)
            screenshots(client, root, args.previews.expanduser(), args.version, args.locale, args.dry_run, targets=targets)
            return 0
        problems = check(root)
        for problem in problems:
            print(problem, file=sys.stderr)
        if problems:
            return 1
        if args.command == "check":
            print(f"{len(locale_dirs(root))} locales pass")
            return 0
        client, _ = connect(conf_path, args.platform)
        push(client, root, args.version, args.locale, args.dry_run)
        return 0
    except Failure as failure:
        print(f"error: {failure}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
