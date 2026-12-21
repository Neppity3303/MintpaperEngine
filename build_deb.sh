#!/bin/bash
# Builds dist/mintpaper-engine_<version>_all.deb from a commit.
# usage: ./build_deb.sh [commit]     (default: HEAD)
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
REF="${1:-HEAD}"
CODE=(main.py engine plugins ui assets VERSION README.md LICENSE NOTICE)
MAX_KB=5000

die() { echo "build_deb: $*" >&2; exit 1; }

if [ "$REF" = HEAD ] && [ -n "$(git status --porcelain -- "${CODE[@]}" presets packaging)" ]; then
    git status --short -- "${CODE[@]}" presets packaging >&2
    die "commit or undo these changes first (the package is built from the commit)"
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
SRC="$WORK/src"; PKG="$WORK/pkg"; APP="$PKG/usr/share/mintpaper-engine"
mkdir -p "$SRC" "$APP/presets" "$PKG/DEBIAN" "$PKG/usr/bin" "$PKG/usr/share/applications" \
         "$PKG/usr/share/pixmaps" "$PKG/usr/share/doc/mintpaper-engine"

# Only files that are in the commit can end up in the package.
git archive "$REF" | tar -x -C "$SRC"
VERSION="$(cat "$SRC/VERSION")"
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]] || die "bad VERSION: $VERSION"
SOURCE_DATE_EPOCH="$(git log -1 --format=%ct "$REF^{commit}" 2>/dev/null || git log -1 --format=%ct)"
export SOURCE_DATE_EPOCH

for f in "${CODE[@]}"; do cp -r "$SRC/$f" "$APP/"; done
while read -r p || [ -n "$p" ]; do
    p="${p%$'\r'}"
    [[ -z "$p" || "$p" == \#* ]] && continue
    [ -f "$SRC/presets/$p/preset.json" ] || die "preset $p is not in $REF"
    cp -r "$SRC/presets/$p" "$APP/presets/"
    echo "preset: $p"
done < "$SRC/packaging/presets.list"
[ -d "$APP/presets/circle" ] || die "circle is the default wallpaper and has to ship"

install -m755 "$SRC/packaging/mintpaper-engine" "$PKG/usr/bin/"
install -m644 "$SRC/packaging/mintpaper-engine.desktop" "$PKG/usr/share/applications/"
install -m644 "$SRC/assets/mpe.png" "$PKG/usr/share/pixmaps/mintpaper-engine.png"
{
    echo "Mintpaper Engine: https://github.com/Neppity3303/MintpaperEngine"
    echo
    cat "$SRC/NOTICE"
    echo
    cat "$SRC/LICENSE"
} > "$PKG/usr/share/doc/mintpaper-engine/copyright"

# Fixed modes and times, so the same commit always gives the same file.
find "$PKG" -type d -exec chmod 755 {} +
find "$PKG" -type f -exec chmod 644 {} +
chmod 755 "$PKG/usr/bin/mintpaper-engine"
install -m755 "$SRC/packaging/postinst" "$SRC/packaging/prerm" "$PKG/DEBIAN/"
SIZE="$(find "$PKG/usr" -type f -printf '%s\n' | awk '{s+=int(($1+1023)/1024)} END {print s}')"
sed -e "s/@VERSION@/$VERSION/" -e "s/@SIZE@/$SIZE/" "$SRC/packaging/control.in" > "$PKG/DEBIAN/control"
chmod 644 "$PKG/DEBIAN/control"
find "$PKG" -exec touch -h -d "@$SOURCE_DATE_EPOCH" {} +

# Checks
[ "$SIZE" -le "$MAX_KB" ] || die "package holds ${SIZE} KB, more than $MAX_KB; did something big sneak in?"
bash -n "$PKG/usr/bin/mintpaper-engine"; sh -n "$PKG/DEBIAN/postinst"; sh -n "$PKG/DEBIAN/prerm"
python3 - "$APP" <<'PY'
import pathlib, sys
for f in pathlib.Path(sys.argv[1]).rglob("*.py"):
    compile(f.read_bytes(), str(f), "exec")
PY
if command -v desktop-file-validate >/dev/null; then
    desktop-file-validate "$PKG/usr/share/applications/mintpaper-engine.desktop"
fi

mkdir -p dist
OUT="dist/mintpaper-engine_${VERSION}_all.deb"
dpkg-deb --root-owner-group -Zxz --build "$PKG" "$OUT" >/dev/null
BAD="$(dpkg-deb --fsys-tarfile "$OUT" | tar -t | grep -iE '\.(mp3|mp4|ogg|wav|pyc|log)$|__pycache__|/(tests|tools|docs|venv[^/]*|\.claude|\.git)(/|$)|CLAUDE\.md|config\.json|frieren|mintgirl' || true)"
[ -z "$BAD" ] || { rm -f "$OUT"; die "these must not ship: $BAD"; }
(cd dist && sha256sum "$(basename "$OUT")" > SHA256SUMS)
git rev-parse -q --verify "refs/tags/v$VERSION" >/dev/null || echo "note: no git tag v$VERSION yet"
echo "built $OUT ($(du -k "$OUT" | cut -f1) KB)"
