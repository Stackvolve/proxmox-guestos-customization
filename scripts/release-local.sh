#!/usr/bin/env bash
# Build a release on this machine, as .github/workflows/release.yml does in CI.
# Meant for repos without CI release minutes (e.g. a private repo).
#
#   scripts/release-local.sh                 dry run: checks, archive, SHA256SUMS, SBOM, amd64 image build (no push)
#   scripts/release-local.sh --no-image      dry run without the (slow on arm64) image build
#   scripts/release-local.sh --publish       also tag, push the image to GHCR, push the tag, create the GitHub release
#   scripts/release-local.sh --skip-checks   don't run scripts/ci-local.sh first
#
# The version comes from the VERSION file; the tag is v<VERSION>.
# Image defaults to ghcr.io/<owner>/<repo> from `gh repo view`; override with IMAGE=ghcr.io/org/name.
# Before --publish:  gh auth login   and   docker login ghcr.io  (token with write:packages)
set -euo pipefail

PUBLISH=0
BUILD_IMAGE=1
CHECKS=1
for arg in "$@"; do
  case "$arg" in
    --publish)     PUBLISH=1 ;;
    --no-image)    BUILD_IMAGE=0 ;;
    --skip-checks) CHECKS=0 ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"
die() { echo "error: $*" >&2; exit 1; }
say() { echo; echo "==> $*"; }

VERSION="$(tr -d '[:space:]' < VERSION)"
[ -n "$VERSION" ] || die "VERSION file is empty"
TAG="v$VERSION"

REPO_FULL="$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null || true)"
[ -n "$REPO_FULL" ] || die "can't read the GitHub repo; run 'gh auth login' first"
REPO_NAME="${REPO_FULL#*/}"
IMAGE="${IMAGE:-ghcr.io/$(echo "$REPO_FULL" | tr '[:upper:]' '[:lower:]')}"
OUT="$ROOT/dist/release/$TAG"

# --- preflight ----------------------------------------------------------------
if [ "$PUBLISH" = 1 ]; then
  if grep -qsE "tags:" .github/workflows/release.yml; then
    die "this repo already publishes releases in CI when a tag is pushed (.github/workflows/release.yml).
Publishing locally too would create the release twice. Push the tag instead, or remove that workflow first."
  fi
  [ -z "$(git status --porcelain --untracked-files=no)" ] || die "tracked files have uncommitted changes"
  git fetch -q origin --tags
  if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
    [ "$(git rev-parse "$TAG^{commit}")" = "$(git rev-parse HEAD)" ] || die "tag $TAG already exists on another commit"
  fi
  if [ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main 2>/dev/null)" ]; then
    echo "warning: HEAD is not origin/main"
    read -r -p "Release $TAG from $(git rev-parse --short HEAD) anyway? [y/N] " ans
    [ "$ans" = y ] || [ "$ans" = Y ] || exit 1
  fi
fi

echo "Release $TAG of $REPO_FULL"
echo "  image:  $IMAGE:{$VERSION,$TAG,latest}"
echo "  output: ${OUT#"$ROOT"/}"
echo "  mode:   $([ "$PUBLISH" = 1 ] && echo PUBLISH || echo dry run)"

if [ "$CHECKS" = 1 ]; then
  say "Running local CI checks"
  scripts/ci-local.sh
fi
export PATH="$ROOT/.venv-ci/bin:$PATH"

# --- archive, checksums, SBOM -------------------------------------------------
rm -rf "$OUT"; mkdir -p "$OUT"
REF=HEAD
if [ "$PUBLISH" = 1 ]; then
  git rev-parse -q --verify "refs/tags/$TAG" >/dev/null || git tag -a "$TAG" -m "Release $TAG"
  REF="$TAG"
fi
ARCHIVE="$REPO_NAME-$TAG.tar.gz"
say "Source archive $ARCHIVE (from $REF)"
git archive --format=tar.gz --prefix="$REPO_NAME-$TAG/" -o "$OUT/$ARCHIVE" "$REF"
(cd "$OUT" && shasum -a 256 "$ARCHIVE" | tee SHA256SUMS)

say "CycloneDX SBOM"
python -c 'import cyclonedx_py' 2>/dev/null || pip install -q 'cyclonedx-bom==5.1.1'
cyclonedx-py requirements requirements.txt -o "$OUT/sbom.cdx.json" --of JSON

# --- image ----------------------------------------------------------------------
if [ "$BUILD_IMAGE" = 1 ] || [ "$PUBLISH" = 1 ]; then
  say "Building linux/amd64 image$([ "$PUBLISH" = 1 ] && echo ' and pushing to GHCR')"
  docker buildx build --platform linux/amd64 \
    -t "$IMAGE:$VERSION" -t "$IMAGE:$TAG" -t "$IMAGE:latest" \
    --label "org.opencontainers.image.title=$REPO_NAME" \
    --label "org.opencontainers.image.description=Stackvolve GuestOS - guest OS customization for Proxmox VE" \
    --label "org.opencontainers.image.source=https://github.com/$REPO_FULL" \
    --label "org.opencontainers.image.version=$VERSION" \
    --label "org.opencontainers.image.revision=$(git rev-parse "$REF^{commit}")" \
    $([ "$PUBLISH" = 1 ] && echo --push || echo --load) .
fi

if [ "$PUBLISH" = 0 ]; then
  say "Dry run done. Artifacts are in ${OUT#"$ROOT"/}. Nothing was tagged or pushed."
  exit 0
fi

# --- tag + GitHub release -------------------------------------------------------
say "Pushing tag $TAG"
git push origin "refs/tags/$TAG"

say "Creating GitHub release $TAG"
NOTES="$OUT/notes.md"
cat > "$NOTES" <<EOF
## Container image (GHCR)

Pre-built amd64 image (same image for \`web\`, \`worker\`, and \`verify-worker\`):

\`\`\`text
$IMAGE:<version>
\`\`\`

Example for this tag (strip or keep the leading \`v\`; both are published):

\`\`\`bash
export GUESTOS_VERSION=$TAG
docker compose -f docker-compose.yml -f docker-compose.ghcr.yml pull
docker compose -f docker-compose.yml -f docker-compose.ghcr.yml up -d --no-build
\`\`\`
EOF
gh release create "$TAG" --verify-tag --generate-notes --notes-file "$NOTES" \
  "$OUT/$ARCHIVE" "$OUT/SHA256SUMS" "$OUT/sbom.cdx.json"
say "Released $TAG"
