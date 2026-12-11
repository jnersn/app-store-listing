#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
mkdir -p "$HOME/.local/bin"
chmod +x "$ROOT/app_store_listing.py"
ln -sf "$ROOT/app_store_listing.py" "$HOME/.local/bin/app-store-listing"
echo "linked $HOME/.local/bin/app-store-listing -> $ROOT/app_store_listing.py"
