# Changelog

The project uses semantic versioning. Before 1.0.0, a minor version may change the command line interface, the `app-store.conf` format or the listing folder layout.

## Unreleased

- `screenshots` uses App Store Connect's App Asset Library instead of the screenshot sets, which App Store Connect API 4.5.1 deprecates. Existing screenshots are recognised and not uploaded again.
- `screenshots` uploads iPhone Duo screenshots from the `iphone-duo-outer` and `iphone-duo-inner` folders. Both displays share one group and its limit.
- `screenshots --target` syncs one device only.
- `screenshots` replaces only the images that changed, uploads an image shared by several languages once, and changes nothing in the listing until every image is processed.
- `screenshots` and `banners` put the earlier images back when a new one cannot be placed, stop when a file changes while they run, and report images that App Review rejected.
- Accepted screenshot sizes and limits are read from App Store Connect instead of being built in.

## 0.1.0

First release.

- `app-store-listing check`: offline check of field limits, keyword rules and required fields.
- `app-store-listing pull` and `push`: sync the listing text for every language between plain text files and App Store Connect, with `--version`, `--locale` and `--dry-run`. Missing files and locale folders are left untouched; `push` creates missing locales.
- `app-store-listing screenshots`: syncs localized screenshots from the `store-previews` output layout for iOS and macOS. Only sets whose images (by checksum) or order differ are touched, and a set holding the same images in a different order is reordered in place without uploading.
- `app-store-listing banners`: syncs iOS header and search-results art. It is iOS-only and validates `--locale` against the listing folder before making any requests.
- `app-store.conf` accepts quoted values and trailing `#` comments. `ASC_PLATFORM` and `BUNDLE_ID` can be set from the environment.
- Needs no Python dependencies; `install.sh` links the command into `~/.local/bin`.
