#!/bin/bash
# Build the release zip from COMMITTED files only and publish a GitHub release.
#
#   scripts/release.sh                 test, build, push, create release v<VERSION>
#   scripts/release.sh --build-only    just build dist/pi-dashboard-<VERSION>.zip
#   scripts/release.sh --notes-file F  use F as the release notes (default: auto)
#   scripts/release.sh --draft         create the release as a draft
#
# The version comes from VERSION in server.py (tag = v<VERSION>). Bump it and
# commit first. Needs git, python3 and (to publish) an authenticated `gh`.
set -euo pipefail

cd "$(dirname "$0")/.."
REPO="${PI_DASHBOARD_REPO:-Maldewka/pi-dashboard}"
BUILD_ONLY=0
DRAFT=0
NOTES_FILE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --build-only) BUILD_ONLY=1 ;;
    --draft) DRAFT=1 ;;
    --notes-file) NOTES_FILE="${2:?--notes-file needs a path}"; shift ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
  shift
done

VERSION="$(python3 - <<'PY'
import re, pathlib
m = re.search(r'^VERSION\s*=\s*"([^"]+)"', pathlib.Path("server.py").read_text(), re.M)
print(m.group(1) if m else "")
PY
)"
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Could not read a x.y.z VERSION from server.py" >&2; exit 1; }
TAG="v$VERSION"
ZIP="dist/pi-dashboard-$VERSION.zip"

if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo "Uncommitted changes to tracked files. Commit first so the zip matches the tag." >&2
  exit 1
fi

echo "Running tests…"
python3 -m unittest discover -s tests >/dev/null

# Refuse to ship personal data even if .gitignore was edited.
bad="$(git ls-files | grep -E '^(config\.json(\.bak)?|cache/|screenshots/)|^photos/[^.]|^calendars/[^.]|\.ics$' || true)"
if [[ -n "$bad" ]]; then
  echo "Refusing to release; these tracked files look like personal data:" >&2
  echo "$bad" >&2
  exit 1
fi

mkdir -p dist
rm -f "$ZIP"
git archive --format=zip --prefix=pi-dashboard/ -o "$ZIP" HEAD

python3 - "$ZIP" "$VERSION" <<'PY'
import re, sys, zipfile
path, version = sys.argv[1:3]
with zipfile.ZipFile(path) as z:
    names = z.namelist()
    assert z.testzip() is None, "corrupt zip"
    for need in ("pi-dashboard/server.py", "pi-dashboard/updater.py", "pi-dashboard/static/index.html",
                 "pi-dashboard/static/settings.html", "pi-dashboard/config.example.json", "pi-dashboard/install.sh"):
        assert need in names, "missing " + need
    for n in names:
        assert not re.search(r"(^|/)(config\.json(\.bak)?|__pycache__|cache|screenshots|scripts)(/|$)", n), "should not ship: " + n
    found = re.search(r'^VERSION\s*=\s*"([^"]+)"', z.read("pi-dashboard/server.py").decode(), re.M).group(1)
    assert found == version, f"zip has {found}, expected {version}"
    print(f"{path}: {len(names)} files, version {found}")
PY

if [[ "$BUILD_ONLY" -eq 1 ]]; then
  echo "Built $ZIP (not published)."
  exit 0
fi

command -v gh >/dev/null || { echo "gh is required to publish" >&2; exit 1; }
if gh release view "$TAG" --repo "$REPO" >/dev/null 2>&1; then
  echo "Release $TAG already exists on $REPO. Bump VERSION in server.py." >&2
  exit 1
fi

git push origin HEAD
args=(release create "$TAG" "$ZIP" --repo "$REPO" --target "$(git rev-parse HEAD)" --title "Pi Dashboard $VERSION")
if [[ -n "$NOTES_FILE" ]]; then args+=(--notes-file "$NOTES_FILE"); else args+=(--generate-notes); fi
[[ "$DRAFT" -eq 1 ]] && args+=(--draft)
gh "${args[@]}"
echo "Released $TAG: https://github.com/$REPO/releases/tag/$TAG"
