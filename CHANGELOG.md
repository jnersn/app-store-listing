# Changelog

The project uses semantic versioning. Before 1.0.0, a minor version may change the command line interface, the `app-store.conf` format or the listing folder layout.

## 0.1.0

First release.

- `app-store-listing check`: offline check of field limits, keyword rules and required fields.
- `app-store-listing pull` and `push`: sync the listing text for every language between plain text files and App Store Connect, with `--version`, `--locale` and `--dry-run`. Missing files and locale folders are left untouched; `push` creates missing locales.
- `app-store-listing screenshots`: syncs localized screenshots from the `store-previews` output layout for iOS and macOS. Only sets whose images (by checksum) or order differ are touched, and a set holding the same images in a different order is reordered in place without uploading.
- `app-store-listing banners`: syncs iOS header and search-results art. It is iOS-only and validates `--locale` against the listing folder before making any requests.
- `app-store.conf` accepts quoted values and trailing `#` comments. `ASC_PLATFORM` and `BUNDLE_ID` can be set from the environment.
- Needs no Python dependencies; `install.sh` links the command into `~/.local/bin`.
