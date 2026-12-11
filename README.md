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
app-store-listing banners --version 1.4.0 --art ./banners --dry-run
app-store-listing banners --version 1.4.0 --art ./banners             # header & search results art sync
```

### Screenshots

Expects `<previews>/<locale>/<target>/*.png` (the output layout of `store-previews`):

- **`IOS`**: `iphone-6.9-lg` (`APP_IPHONE_67`) and `ipad-13` (`APP_IPAD_PRO_3GEN_129`)
- **`MAC_OS`**: `mac-16` (`APP_DESKTOP`, or override with `SCREENSHOT_TARGET` in `app-store.conf`)

Only sets whose image checksums or order differ are touched:

- If a set already holds the exact same images (by MD5 checksum) in a different order, it is reordered in place via `PATCH` without re-uploading.
- Otherwise, every local image is validated and a fresh API token is signed before any remote screenshots are deleted, and all languages are uploaded before waiting for App Store Connect to process them. Note that because App Store Connect caps each set at 10 screenshots, replacing a set deletes the old screenshots before uploading the new ones; if a network error interrupts an upload midway, re-run the command to finish replacing that set.

### Banners

`banners` syncs iOS header and search-results art (`<art>/<locale>/header.png` and `search.png`) via App Store Connect's Asset Library. It is iOS-only and validates `--locale` against your listing directory before making any requests.

## Tests

```sh
python3 -m unittest discover -s tests
```

MIT licensed.
