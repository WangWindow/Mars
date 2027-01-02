#!/usr/bin/env bash
# Regenerate .SRCINFO for every package in this PKGBUILD repository.
# Requires makepkg (run inside an Arch Linux environment).
set -euo pipefail

cd "$(dirname "$0")/.."

shopt -s nullglob
pkgbuilds=(*/PKGBUILD)
if ((${#pkgbuilds[@]} == 0)); then
  echo "no PKGBUILD found" >&2
  exit 0
fi

for pkgbuild in "${pkgbuilds[@]}"; do
  dir=${pkgbuild%/PKGBUILD}
  tmp="$dir/.SRCINFO.tmp"
  if ! (cd "$dir" && makepkg --printsrcinfo) >"$tmp"; then
    rm -f "$tmp"
    exit 1
  fi
  mv "$tmp" "$dir/.SRCINFO"
done
