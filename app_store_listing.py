#!/usr/bin/env python3
"""Keep an iOS or macOS App Store listing (every language) in Git and sync it with App Store Connect.

Each language is a folder named by its App Store Connect locale (`en-US`, `de-DE`, `ja`, ...) with one text file per field (FIELDS below).
A missing file leaves that field alone in App Store Connect; a language folder that is missing leaves that language alone.

  app-store-listing check
  app-store-listing pull [--version 1.4.0] [--locale en-US ...]
  app-store-listing push --version 1.4.0 [--locale de-DE ...] [--dry-run]
  app-store-listing screenshots --version 1.4.0 --previews ./previews [--locale ...] [--target ...] [--dry-run]
  app-store-listing banners --version 1.4.0 --art ./banners [--locale ...] [--dry-run]

Configuration comes from `app-store.conf` in the listing directory (or `--conf`) and environment variables:
  BUNDLE_ID, PLATFORM (config) / ASC_PLATFORM (env; IOS or MAC_OS, default IOS), ASC_ISSUER_ID, ASC_KEY_ID,
  optional ASC_KEY_PATH (default: ~/.appstoreconnect/private_keys/AuthKey_<ASC_KEY_ID>.p8).

Standard library only; signs JWTs with openssl.
"""
import argparse
import base64
import hashlib
import http.client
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
# Platform -> {store-previews target folder: App Store Connect placement group}. The sizes and the limit of a group come from App Store
# Connect. Folders of the same group are one row of screenshots there, in this order: iPhone Duo has one group for both of its displays.
PLATFORM_SCREENSHOT_TARGETS: dict[str, dict[str, str]] = {
    "IOS": {
        "iphone-6.9-lg": "IPHONE_DYNAMIC_ISLAND_LARGE_PROFILE",
        "ipad-13": "IPAD_13_PROFILE",
        "iphone-duo-outer": "IPHONE_DUO_PROFILE",
        "iphone-duo-inner": "IPHONE_DUO_PROFILE",
    },
    "MAC_OS": {
        "mac-16": "MAC_PROFILE",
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


class NotFound(Failure):
    """What the request is about does not exist (any more)."""


class Unanswered(Failure):
    """No clear answer to a request, so it may have been carried out."""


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


def screenshot_targets_for(platform: str, conf: dict[str, str] | None = None) -> dict[str, str]:
    custom_target = (conf or {}).get("SCREENSHOT_TARGET")
    if custom_target and platform == "MAC_OS":
        return {custom_target: PLATFORM_SCREENSHOT_TARGETS["MAC_OS"]["mac-16"]}
    return dict(PLATFORM_SCREENSHOT_TARGETS[platform])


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
            kind = Unanswered if error.code >= 500 else NotFound if error.code == 404 else Failure
            raise kind(f"{method} {path}: HTTP {error.code} {details}".rstrip()) from None
        except (OSError, http.client.HTTPException) as error:
            if retries:
                time.sleep(2)
                return self.request(method, path, body, retries - 1, **query)
            raise Unanswered(f"{method} {path}: {getattr(error, 'reason', error)}; run the command again (it sends only what still differs)") from None
        return json.loads(text) if text else {}

    def get(self, path: str, **query: str) -> list[dict]:
        # App Store Connect answers reads with an occasional transient 500 or timeout; writes are not retried
        return self.request("GET", path, retries=2, **query)["data"]

    def get_all(self, path: str, **query: str) -> tuple[list[dict], dict[str, dict]]:
        """Every page of a list, and the resources included with it by id."""
        data, included = [], {}
        while True:
            page = self.request("GET", path, retries=2, **query)
            data += page["data"]
            included.update({r["id"]: r for r in page.get("included") or []})
            following = (page.get("links") or {}).get("next")
            if not following:
                return data, included
            if not following.startswith(API + "/"):  # the token goes nowhere else
                raise Failure(f"GET {path}: unexpected next page {following}")
            path, query = following[len(API):], {}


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


SCREENSHOT_CATEGORY = "APP_SCREENSHOTS_AND_PREVIEWS"
IMAGE_PROCESSING = {"AWAITING_UPLOAD", "UPLOAD_COMPLETE"}
REJECTED_ADVICE = "change the image, or resolve the rejection in App Store Connect"
USABLE_IMAGES = {"UPLOAD_COMPLETE", "PREPARE_FOR_SUBMISSION", "READY_FOR_REVIEW", "WAITING_FOR_REVIEW", "IN_REVIEW", "ACCEPTED", "APPROVED"}


def checksum_of(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()[:12]


def digest(path: Path) -> str:
    return checksum_of(path.read_bytes())


def local_screenshots(previews: Path, locale: str, target: str) -> list[tuple[str, Path, str]]:
    """(library file name, path, checksum) in display order: the rendered NN_*.png files of the locale's target folder. The Asset Library
    reports no checksum, so the name carries it: that is how a later run recognises an image that is already there."""
    folder = previews / locale / target
    files = sorted(folder.glob("*.png")) if folder.is_dir() else []
    return [(f"{target}-{f.stem}-{checksum}.png", f, checksum) for f in files for checksum in [digest(f)]]


def screenshot_specs(client: Client) -> dict[str, tuple[set[tuple[int, int]], int]]:
    """placement group -> (accepted sizes, most screenshots in it), as App Store Connect lists them now."""
    data = client.get("/appAssetLibraryRefData")[0]["attributes"]
    sizes = {s["specId"]: (s["dimensions"]["maxWidth"], s["dimensions"]["maxHeight"]) for s in data["imageSpecs"]}
    limits = {group: limit["maxCount"]
              for feature in data["features"] if feature["featureId"] == "APP_STORE_VERSIONS"
              for policy in feature["placementPolicies"] if policy["placementType"] == "APP_SCREENSHOT"
              for limit in policy["groupLimits"] for group in limit["groupIds"]}
    return {mapping["placementGroupId"]: ({sizes[s] for s in mapping["specs"] if s in sizes}, limits[mapping["placementGroupId"]])
            for kind in data["placementTypes"] if kind["placementTypeId"] == "APP_SCREENSHOT"
            for mapping in kind["specMappings"] if mapping["placementGroupId"] in limits}


def check_screenshots(where: str, files: list[tuple[str, Path, str]], sizes: set[tuple[int, int]], limit: int) -> list[str]:
    problems = [f"{where}: {len(files)} screenshots, limit {limit}"] if len(files) > limit else []
    for _, path, _ in files:
        if png_size(path) not in sizes:
            accepted = ", ".join(f"{w}x{h}" for w, h in sorted(sizes))
            problems.append(f"{where}/{path.name}: {'x'.join(map(str, png_size(path)))}, not one of {accepted}")
    return problems


def name_checksum(name: str | None) -> str | None:
    match = re.search(r"-([0-9a-f]{12})\.png$", name or "")
    return match[1] if match else None


def old_checksums(client: Client, localization: dict) -> dict[tuple[str, int], str | None]:
    """(file name, size) -> checksum of the screenshots uploaded before their names carried it. Only the deprecated screenshot sets still
    report it; without them those screenshots are uploaded once more. None when two different images share a name and size."""
    found: dict[tuple[str, int], str | None] = {}
    try:
        for screenshot_set in client.get(f"/appStoreVersionLocalizations/{localization['id']}/appScreenshotSets"):
            for screenshot in client.get(f"/appScreenshotSets/{screenshot_set['id']}/appScreenshots", limit="200"):
                attributes = screenshot["attributes"]
                key, checksum = (attributes["fileName"], attributes["fileSize"]), (attributes.get("sourceFileChecksum") or "")[:12] or None
                found[key] = checksum if found.get(key, checksum) == checksum else None
    except Failure as failure:
        print(f"  no checksums for earlier uploads ({failure})", file=sys.stderr)
        return {}
    return found


def current_screenshots(client: Client, localization: dict) -> dict[str, list[tuple[str, str | None, str | None]]]:
    """placement group -> (placement id, checksum or None when unknown, state of the image) in display order."""
    placements, images = client.get_all(f"/appStoreVersionLocalizations/{localization['id']}/placements", limit="200", include="image",
                                        sort="placementGroupPosition", **{"filter[placementType]": "APP_SCREENSHOT"})
    found: dict[str, list[tuple[str, str | None, str | None]]] = {}
    earlier = None
    for placement in placements:
        image = images.get(((placement["relationships"].get("image") or {}).get("data") or {}).get("id"))
        checksum = None
        if image and image["attributes"].get("state") not in ("AWAITING_UPLOAD", "FAILED"):
            checksum = name_checksum(image["attributes"].get("fileName"))
            if checksum is None:
                if earlier is None:
                    earlier = old_checksums(client, localization)
                checksum = earlier.get((image["attributes"].get("fileName"), image["attributes"].get("fileSize")))
        image_state = image["attributes"].get("state") if image else None
        found.setdefault(placement["attributes"]["placementGroup"], []).append((placement["id"], checksum, image_state))
    return found


def match_screenshots(current: list[tuple[str, str | None, str | None]], files: list[tuple[str, Path, str]]) -> tuple[list[str | None], list[str]]:
    """The placement to keep for each local file (None: a new one is needed), and the placements to remove."""
    unused = list(current)
    kept: list[str | None] = []
    for _, _, checksum in files:
        placement = next((p for p in unused if p[1] == checksum), None)
        if placement:
            unused.remove(placement)
        kept.append(placement[0] if placement else None)
    return kept, [placement_id for placement_id, _, _ in unused]


def upload_image(client: Client, library: str, name: str, path: Path, category: str) -> str:
    data = path.read_bytes()
    if checksum_of(data) != name_checksum(name):  # under this name a later run would take the other content for the planned one
        raise Failure(f"{path} changed while the command was running; nothing in the listing was changed, run the command again")
    started = time.time()
    print(f"    {name}: uploading {len(data) / 1e6:.1f} MB", flush=True)
    reserved = client.request("POST", "/appAssetLibraryImages", {"data": {
        "type": "appAssetLibraryImages", "attributes": {"category": category, "fileName": name, "fileSize": len(data)},
        "relationships": {"assetLibrary": {"data": {"type": "appAssetLibraries", "id": library}}}}})["data"]
    for operation in reserved["attributes"]["uploadOperations"]:
        part = data[operation["offset"]:operation["offset"] + operation["length"]]
        headers = {h["name"]: h["value"] for h in operation.get("requestHeaders") or []}
        req = urllib.request.Request(operation["url"], data=part, method=operation["method"], headers=headers)
        try:
            urllib.request.urlopen(req, timeout=120).close()
        except (OSError, http.client.HTTPException) as error:
            raise Failure(f"uploading {name}: {getattr(error, 'reason', error)}; run the command again") from None
    # committing sets the same value when repeated, so unlike most other writes it retries a transient error
    client.request("PATCH", f"/appAssetLibraryImages/{reserved['id']}", {"data": {
        "type": "appAssetLibraryImages", "id": reserved["id"], "attributes": {"uploaded": True}}}, retries=2)
    print(f"    {name}: uploaded in {time.time() - started:.0f} s", flush=True)
    return reserved["id"]


def wait_for_images(client: Client, names: dict[str, str], timeout: float = 1800) -> list[str]:
    """Processing a single image can take minutes, so every image is uploaded before any is waited for."""
    pending, problems, started = dict(names), [], time.time()
    while pending:
        for image_id, name in sorted(pending.items()):
            image = client.request("GET", f"/appAssetLibraryImages/{image_id}", retries=2)["data"]["attributes"]
            status = image.get("state")
            if status in IMAGE_PROCESSING:
                continue
            del pending[image_id]
            print(f"    {name}: {status} after {time.time() - started:.0f} s ({len(pending)} left)", flush=True)
            if "FAIL" in str(status):
                problems.append(f"{name}: processing failed ({status}) {json.dumps(image.get('stateDetails') or '')}")
        if pending and time.time() - started > timeout:
            raise Failure(f"{len(pending)} images still processing after {timeout / 60:.0f} minutes; nothing was placed, "
                          "run the command again later")
        if pending:
            time.sleep(10)
    return problems


def place_image(client: Client, localization: dict, placement_type: str, group: str, image_id: str) -> str:
    return client.request("POST", "/appAssetLibraryPlacements", {"data": {
        "type": "appAssetLibraryPlacements", "attributes": {"placementType": placement_type, "placementGroup": group},
        "relationships": {"appStoreVersionLocalization": {"data": {"type": "appStoreVersionLocalizations", "id": localization["id"]}},
                          "image": {"data": {"type": "appAssetLibraryImages", "id": image_id}}}}})["data"]["id"]


def group_placements(client: Client, localization: dict, placement_type: str, group: str) -> list[tuple[str, str | None]]:
    """(placement id, image id) in display order."""
    placements, _ = client.get_all(f"/appStoreVersionLocalizations/{localization['id']}/placements", limit="200", include="image",
                                   sort="placementGroupPosition", **{"filter[placementType]": placement_type})
    return [(p["id"], ((p["relationships"].get("image") or {}).get("data") or {}).get("id"))
            for p in placements if p["attributes"]["placementGroup"] == group]


def remove_placement(client: Client, placement_id: str) -> bool:
    """False when somebody else had removed it already."""
    try:
        client.request("DELETE", f"/appAssetLibraryPlacements/{placement_id}")
    except NotFound:
        return False
    return True


def order_placements(client: Client, localization: dict, group: str, order: list[str]) -> None:
    client.request("POST", "/appAssetLibraryPlacementOrderingRequests", {"data": {
        "type": "appAssetLibraryPlacementOrderingRequests", "attributes": {"placementGroup": group},
        "relationships": {"appStoreVersionLocalization": {"data": {"type": "appStoreVersionLocalizations", "id": localization["id"]}},
                          "orderedPlacements": {"data": [{"type": "appAssetLibraryPlacements", "id": i} for i in order]}}}}, retries=2)


class Changes:
    """What one run did to a group, so that undoing it leaves alone what somebody else changed at the same time."""

    def __init__(self) -> None:
        self.placed: list[str] = []  # the placements that show the new images, in their order
        self.own: list[str] = []  # those of them that this run certainly made
        self.removed: list[str] = []


def add_placements(client: Client, localization: dict, placement_type: str, group: str, limit: int, known: list[str], image_ids: list[str],
                   obsolete: list[str], changes: Changes) -> None:
    """Places the images in a group that holds the `known` placements now. A full group takes no more, so there an obsolete placement goes
    just before each new one, and is taken off the `obsolete` list."""
    count = len(known)
    for image_id in image_ids:
        if count >= limit and obsolete:
            placement_id = obsolete.pop(0)
            try:
                if remove_placement(client, placement_id):
                    changes.removed.append(placement_id)
            except Unanswered:
                changes.removed.append(placement_id)
                raise
            count -= 1
        try:
            changes.placed.append(place_image(client, localization, placement_type, group, image_id))
            changes.own.append(changes.placed[-1])
        except Unanswered:
            # It may be there all the same. If the group shows the image now, that is what this run wants, whoever placed it; but nothing
            # tells who did, so it does not count as this run's own.
            found = [placement_id for placement_id, shown in group_placements(client, localization, placement_type, group)
                     if shown == image_id and placement_id not in known and placement_id not in changes.placed]
            if not found:
                raise
            changes.placed.append(found[0])
        count += 1


def replace_placements(client: Client, label: str, localization: dict, placement_type: str, group: str, limit: int, image_ids: list[str],
                       removed: list[str]) -> list[str]:
    """Places the images and removes the `removed` placements; returns the new placements. If an image cannot be placed, what was done
    so far is undone."""
    if not image_ids and not removed:
        return []
    before, obsolete, changes = group_placements(client, localization, placement_type, group), list(removed), Changes()
    try:
        add_placements(client, localization, placement_type, group, limit, [placement_id for placement_id, _ in before], image_ids, obsolete, changes)
    except Failure as failure:
        try:
            others = undo_changes(client, localization, placement_type, group, limit, before, changes)
        except Failure as second:
            raise Failure(f"{label}: {failure}; putting the earlier images back failed too ({second}), so some may be missing: "
                          "check App Store Connect and run the command again") from None
        advice = (f"new images that may be somebody else's were left there: {others}. The next run removes what has no local file, "
                  "so check App Store Connect first" if others else "run the command again")
        raise Failure(f"{label}: {failure}; its earlier images are back in place; {advice}") from None
    for placement_id in obsolete:  # if this fails, the next run removes the rest
        remove_placement(client, placement_id)
    return changes.placed


def undo_changes(client: Client, localization: dict, placement_type: str, group: str, limit: int, before: list[tuple[str, str | None]],
                 changes: Changes) -> int:
    """Removes what this run certainly placed and places again what it removed. Returns how many other new placements there are."""
    now = [placement_id for placement_id, _ in group_placements(client, localization, placement_type, group)]
    own = [placement_id for placement_id in now if placement_id in changes.own]
    others = [placement_id for placement_id in now if placement_id not in dict(before) and placement_id not in own]
    lost = [(placement_id, image_id) for placement_id, image_id in before if placement_id in changes.removed and placement_id not in now]
    if any(image_id is None for _, image_id in lost):
        raise Failure("App Store Connect did not say which image a removed placement had")
    again = Changes()
    add_placements(client, localization, placement_type, group, limit, now, [image_id for _, image_id in lost if image_id], own, again)
    for placement_id in own:
        remove_placement(client, placement_id)
    if lost:
        # Only the images that came back need a place: after the one they followed before. The rest keeps the order it has now, which
        # somebody else may have changed.
        replaced = dict(zip([placement_id for placement_id, _ in lost], again.placed))
        gone = {*changes.own, *changes.removed, *again.placed}
        order = [placement_id for placement_id, _ in group_placements(client, localization, placement_type, group) if placement_id not in gone]
        previous = None
        for old_id, _ in before:
            placement_id = replaced.get(old_id, old_id)
            if old_id in replaced:
                order.insert(order.index(previous) + 1 if previous else 0, placement_id)
            if placement_id in order:
                previous = placement_id
        if len(order) > 1:
            order_placements(client, localization, group, order)
    return len(others)


def library_images(client: Client, library: str) -> dict[str, tuple[str, str]]:
    """checksum -> (image id, state) of the screenshots in the library that can be placed as they are."""
    images, _ = client.get_all(f"/appAssetLibraries/{library}/images", limit="200", **{"filter[category]": SCREENSHOT_CATEGORY})
    return {checksum: (image["id"], image["attributes"]["state"]) for image in images for checksum in [name_checksum(image["attributes"].get("fileName"))]
            if checksum and image["attributes"].get("state") in USABLE_IMAGES}


def screenshots(client: Client, root: Path, previews: Path, version_string: str, only: list[str], dry_run: bool,
                targets: dict[str, str] | None = None, only_targets: list[str] | None = None) -> None:
    targets = targets or PLATFORM_SCREENSHOT_TARGETS[client.platform]
    unknown = sorted(set(only_targets or []) - set(targets))
    if unknown:
        raise Failure(f"unknown target {', '.join(unknown)} (expected one of: {', '.join(targets)})")
    groups: dict[str, list[str]] = {}
    for target, group in targets.items():
        groups.setdefault(group, []).append(target)
    if only_targets:  # a group is synced as a whole: leaving out one of its folders would remove that folder's screenshots
        groups = {group: folders for group, folders in groups.items() if set(folders) & set(only_targets)}
    locales = [f.name for f in locale_dirs(root) if not only or f.name in only]
    missing = sorted(set(only) - set(locales))
    if missing:
        raise Failure(f"no folder for {', '.join(missing)}")
    app = find_app(client)
    version = find_version(client, app, version_string)
    if state(version) not in EDITABLE_STATES:
        raise Failure(f"version {version_string} is {state(version)}; screenshots can change only while it is being prepared")
    specs = screenshot_specs(client)
    unavailable = sorted(set(groups) - set(specs))
    if unavailable:
        raise Failure(f"App Store Connect no longer lists {', '.join(unavailable)}; update app-store-listing")
    localizations = {r["attributes"]["locale"]: r for r in client.get(f"/appStoreVersions/{version['id']}/appStoreVersionLocalizations", limit="200")}
    print(f"{'dry run: ' if dry_run else ''}screenshots for {version_string} ({state(version)}) from {previews}")
    local = {(locale, group): [f for target in folders for f in local_screenshots(previews, locale, target)]
             for locale in locales for group, folders in groups.items()}
    for group, folders in list(groups.items()):
        if not any(local[locale, group] for locale in locales):
            print(f"  {', '.join(folders)}: no renders (left alone)")
            del groups[group]
    # (label, localization, group, files, kept placements, placements to remove); everything is checked before the first write
    plan, problems = [], []
    for locale in locales:
        current = None
        for group, folders in groups.items():
            label = f"{locale} {'+'.join(folders)}"
            files = local[locale, group]
            if not files:
                print(f"  {label}: no renders (App Store Connect shows the primary language's screenshots)")
                continue
            problems += check_screenshots(f"{locale}/{'+'.join(folders)}", files, *specs[group])
            if locale not in localizations:
                problems.append(f"{locale}: no localization in {version_string}; run push first")
                continue
            if current is None:
                current = current_screenshots(client, localizations[locale])
            placed = current.get(group, [])
            kept, removed = match_screenshots(placed, files)
            states = {placement_id: image_state for placement_id, _, image_state in placed}
            rejected = [path.name for (_, path, _), placement in zip(files, kept) if placement and states[placement] == "REJECTED"]
            if rejected:
                print(f"  {label}: App Review rejected {', '.join(rejected)}; {REJECTED_ADVICE}")
            if kept == list(states):
                processing = list(states.values()).count("UPLOAD_COMPLETE")
                print(f"  {label}: {'nothing to change' if rejected else 'up to date'}"
                      + (f" ({processing} still processing in App Store Connect)" if processing else ""))
                continue
            new = [name for (name, _, _), placement in zip(files, kept) if placement is None]
            if new or removed:
                print(f"  {label}: add {len(new)}, remove {len(removed)}, keep {len(files) - len(new)}" + (f" ({', '.join(new)})" if new else ""))
            else:
                print(f"  {label}: reorder {len(files)} (nothing to upload)")
            plan.append((label, localizations[locale], group, files, kept, removed))
    if problems:
        raise Failure("\n".join(problems))
    if dry_run or not plan:
        return
    # Every image is in the library and processed before the first placement changes, so a failed upload leaves the listing as it was.
    # An image is uploaded once, however many languages show it, and one that an earlier run uploaded is used again.
    needed = {checksum: (name, path) for _, _, _, files, kept, _ in plan
              for (name, path, checksum), placement in zip(files, kept) if placement is None}
    images: dict[str, str] = {}
    if needed:
        library = client.request("GET", f"/apps/{app}/assetLibrary", retries=2)["data"]["id"]
        available = library_images(client, library)
        waiting = {}
        for checksum, (name, path) in needed.items():
            image_id, image_state = available.get(checksum, (None, None))
            if image_id is None:
                image_id = upload_image(client, library, name, path, SCREENSHOT_CATEGORY)
            images[checksum] = image_id
            if image_state is None or image_state in IMAGE_PROCESSING:
                waiting[image_id] = name
        if waiting:
            print(f"waiting for App Store Connect to process {len(waiting)} screenshots", flush=True)
        failed = wait_for_images(client, waiting)
        if failed:
            raise Failure("; ".join(failed) + "; no screenshots were changed, run the command again")
    for label, localization, group, files, kept, removed in plan:
        added = iter(replace_placements(client, label, localization, "APP_SCREENSHOT", group, specs[group][1],
                                        [images[checksum] for (_, _, checksum), placement in zip(files, kept) if placement is None], removed))
        order = [placement or next(added) for placement in kept]
        others = [placement_id for placement_id, _ in group_placements(client, localization, "APP_SCREENSHOT", group) if placement_id not in {*order, *removed}]
        order_placements(client, localization, group, order + others)
        print(f"  {label}: placed {kept.count(None)}, removed {len(removed)}, {len(order)} in order"
              + (f"; left {len(others)} that somebody else added meanwhile, which the next run removes" if others else ""))


# Header and search results art: one image per placement per localization, kept in the app's Asset Library
BANNER_PLACEMENTS = {
    "header": ("PRODUCT_PAGE_HEADER_ASSET", {(3840, 1646)}),
    "search": ("APP_STORE_SEARCH_RESULTS_ASSET", {(w, w * 2 // 3) for w in range(1920, 3841, 3)}),
}


def banner_name(kind: str, path: Path) -> str:
    # the checksum in the name is how a later run recognises an image that is already in place
    return f"{kind}-{digest(path)}.png"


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
                image_state = image["attributes"].get("state")
                print(f"  {locale} {kind}: " + (f"App Review rejected it; {REJECTED_ADVICE}" if image_state == "REJECTED" else f"up to date ({image_state})"))
                continue
            print(f"  {locale} {kind}: {'replace' if placement else 'add'} {name}")
            plan.append((locale, kind, placement_type, localizations[locale], placement, name, path))
    if problems:
        raise Failure("\n".join(problems))
    if dry_run or not plan:
        return
    library = client.request("GET", f"/apps/{app}/assetLibrary")["data"]["id"]
    uploaded = [(item, upload_image(client, library, item[5], item[6], "CREATIVE_ASSETS")) for item in plan]
    print(f"waiting for App Store Connect to process {len(uploaded)} images", flush=True)
    failed = wait_for_images(client, {image_id: item[5] for item, image_id in uploaded})
    if failed:
        raise Failure("; ".join(failed) + "; nothing was placed for those, run the command again")
    for (locale, kind, placement_type, localization, placement, name, path), image_id in uploaded:
        # placements cannot be edited, only replaced, and there is room for one
        replace_placements(client, f"{locale} {kind}", localization, placement_type, "DEFAULT_PROFILE", 1, [image_id], [placement["id"]] if placement else [])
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
    shots_parser.add_argument("--target", action="append", default=[],
                              help="sync only this target folder's screenshots (iPhone Duo: always both displays)")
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
            screenshots(client, root, args.previews.expanduser(), args.version, args.locale, args.dry_run, targets=targets,
                        only_targets=args.target)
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
