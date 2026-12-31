# app-store-listing

Keep an iOS or macOS App Store listing (every language) as plain text files in Git and sync it with App Store Connect — metadata, localized screenshots, and header/search banners.

Zero Python dependencies (standard library + `openssl` for ES256 JWT signing). Works smoothly alongside [store-previews](https://github.com/jnersn/store-previews).

## Layout

Each language is a folder named by its App Store Connect locale (`en-US`, `de-DE`, `ja`, ...) containing one `.txt` file per field:

| File | App Store Connect field | Limit |
|---|---|---|
| `name.txt` | Name | 30 |
| `subtitle.txt` | Subtitle | 30 |
| `promotional_text.txt` | Promotional Text (editable anytime) | 170 |
| `description.txt` | Description | 4000 |
| `keywords.txt` | Keywords (comma-separated, no spaces, no duplicates or title words) | 100 |
| `whats_new.txt` | What's New in This Version | 4000 |
| `support_url.txt`, `marketing_url.txt`, `privacy_policy_url.txt` | URLs (`https://`) | — |

Missing files or missing locale folders are left untouched in App Store Connect.

## Install

```sh
git clone https://github.com/jnersn/app-store-listing.git app-store-listing
app-store-listing/install.sh        # links ~/.local/bin/app-store-listing
```

## Configure

Place an `app-store.conf` file in your listing directory (or pass `--conf`):

```ini
BUNDLE_ID=com.example.myapp
PLATFORM=IOS          # IOS or MAC_OS
ASC_KEY_ID=YOURKEYID1
ASC_ISSUER_ID=00000000-0000-0000-0000-000000000000
```

Place the matching App Store Connect API key (App Manager role) at `~/.appstoreconnect/private_keys/AuthKey_<ASC_KEY_ID>.p8`, or override with `ASC_KEY_PATH`, `ASC_KEY_ID`, `ASC_ISSUER_ID`, `ASC_PLATFORM`, or `BUNDLE_ID` environment variables.

## Commands

Run from your listing directory (or pass `--root path/to/listing`):

```sh
app-store-listing check                                               # offline: limits, keyword rules, required fields
app-store-listing pull [--version 1.4.0] [--locale en-US ...]         # App Store Connect -> local files
app-store-listing push --version 1.4.0 --dry-run                      # preview changes
app-store-listing push --version 1.4.0 [--locale de-DE ...]           # create missing locales & update changed fields
app-store-listing screenshots --version 1.4.0 --previews ./previews --dry-run
app-store-listing screenshots --version 1.4.0 --previews ./previews   # checksum-diffed screenshot sync
app-store-listing screenshots --version 1.4.0 --previews ./previews --target iphone-duo-outer   # one device only
app-store-listing banners --version 1.4.0 --art ./banners --dry-run
app-store-listing banners --version 1.4.0 --art ./banners             # header & search results art sync
```

### Screenshots

Expects `<previews>/<locale>/<target>/*.png` (the output layout of `store-previews`):

| Platform | Target folder | App Store Connect group |
|---|---|---|
| `IOS` | `iphone-6.9-lg` | `IPHONE_DYNAMIC_ISLAND_LARGE_PROFILE` |
| `IOS` | `ipad-13` | `IPAD_13_PROFILE` |
| `IOS` | `iphone-duo-outer`, `iphone-duo-inner` | `IPHONE_DUO_PROFILE` |
| `MAC_OS` | `mac-16` (or `SCREENSHOT_TARGET` in `app-store.conf`) | `MAC_PROFILE` |

Screenshots go through App Store Connect's [App Asset Library](https://developer.apple.com/documentation/appstoreconnectapi/understanding-the-app-asset-library). The accepted sizes and the limit of each group are read from App Store Connect on every run.

- iPhone Duo has one group for both displays, so its limit (10 on 2026-12-31) counts the outer and inner screenshots together. The outer ones come first.
- `--target` (repeatable) syncs only the group that folder belongs to. For iPhone Duo that is always both displays.
- Only what differs is touched: unchanged screenshots stay in place, a new order needs no upload, and an image that several languages share is uploaded once.
- Every image is uploaded and processed before the first screenshot is replaced, so a failed upload leaves the listing as it was. Run the command again to continue: images that already arrived are used.
- New screenshots are placed before old ones are removed. In a full group they are swapped one at a time. If App Store Connect refuses one, the run undoes what it changed in that group. What somebody else changed in App Store Connect meanwhile is left alone, but App Store Connect has no lock, so avoid editing the same screenshots during a run. The next run removes whatever has no local file.
- Screenshots that App Review rejected are listed by name on every run, also when nothing else differs.
- The library reports no checksum, so uploads are named `<target>-<file>-<checksum>.png`. For screenshots uploaded by 0.1.0 the checksum still comes from the deprecated screenshot sets; once Apple removes those, such screenshots are uploaded once more.
- Replaced images stay in the library, where earlier versions may still show them.

### Banners

`banners` syncs iOS header and search-results art (`<art>/<locale>/header.png` and `search.png`) via App Store Connect's Asset Library. It is iOS-only and validates `--locale` against your listing directory before making any requests.

## Tests

```sh
python3 -m unittest discover -s tests
```

MIT licensed.
