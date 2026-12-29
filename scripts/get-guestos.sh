#!/usr/bin/env bash
# Copy-paste bootstrap for GuestOS.
#
#   curl -fsSL https://raw.githubusercontent.com/Stackvolve/proxmox-guestos-customization/v2.13.0-rc.3/scripts/get-guestos.sh | bash -s -- --ref v2.13.0-rc.3
#
# Checks Docker or Podman + Compose v2, fetches the project, pulls images,
# then starts the interactive CLI installer (scripts/guestos_install.py).
# Does not install Docker or Podman. Does not print secrets.
set -euo pipefail

REPO_SLUG="${GUESTOS_REPO:-Stackvolve/proxmox-guestos-customization}"
REPO_URL="${GUESTOS_REPO_URL:-https://github.com/${REPO_SLUG}.git}"
INSTALL_DIR="${GUESTOS_HOME:-$HOME/guestos}"
DIR_EXPLICIT=0
if [[ -n "${GUESTOS_HOME:-}" ]]; then
  DIR_EXPLICIT=1
fi
REF="${GUESTOS_REF:-}"
CHECK_ONLY=0
SKIP_PULL=0
BUILD_LOCAL=0
INSTALL_ARGS=()

usage() {
  cat <<'EOF'
GuestOS bootstrap

Usage:
  bash scripts/get-guestos.sh [options] [-- installer-args]

Options:
  --dir PATH     Install directory (default: $HOME/guestos or $GUESTOS_HOME)
  --ref REF      Git branch, tag, or commit (default: latest GitHub release)
  --check        Check Docker/Podman, Compose v2, python3, and curl, then exit
  --skip-pull    Do not pull container images
  --build        Build images from the local Dockerfile instead of GHCR
  --help         Show this help

Environment:
  GUESTOS_HOME, GUESTOS_REF, GUESTOS_REPO, GUESTOS_VERSION

A curl | bash one-liner keeps the script pipe on stdin. The interactive
installer reads the terminal separately. Docker or Podman must already
be installed.
EOF
}

say() {
  printf '%s\n' "$*"
}

fail() {
  printf 'FAIL  %s\n' "$*" >&2
  exit 1
}

ok() {
  printf 'OK    %s\n' "$*"
}

info() {
  printf 'INFO  %s\n' "$*"
}

need_cmd() {
  command -v "$1" >/dev/null 2>&1
}

compose_ok() {
  local -a cmd=("$@")
  local text
  if ! need_cmd "${cmd[0]}"; then
    return 1
  fi
  if ! text="$("${cmd[@]}" version 2>&1)"; then
    if ! text="$("${cmd[@]}" --version 2>&1)"; then
      return 1
    fi
  fi
  case "$text" in
    *1.29*) return 1 ;;
  esac
  return 0
}

detect_compose() {
  if compose_ok docker compose; then
    COMPOSE=(docker compose)
    return 0
  fi
  if compose_ok podman compose; then
    COMPOSE=(podman compose)
    return 0
  fi
  if compose_ok podman-compose; then
    COMPOSE=(podman-compose)
    return 0
  fi
  return 1
}

print_runtime_help() {
  cat <<'EOF' >&2
Docker Engine + Compose v2, or Podman with Compose v2, was not found.

Debian / Ubuntu examples:
  sudo apt update
  sudo apt install -y docker.io docker-compose-v2
  # or:
  sudo apt install -y podman podman-compose

Then confirm:
  docker compose version
  # or: podman compose version
  # or: podman-compose --version

Do not use the old Python docker-compose 1.x package.
EOF
}

check_prereqs() {
  local missing=0
  if ! need_cmd curl; then
    printf 'FAIL  curl is required\n' >&2
    missing=1
  else
    ok "curl $(curl --version | head -1 | awk '{print $2}')"
  fi
  if ! need_cmd python3; then
    printf 'FAIL  python3 is required for the CLI installer\n' >&2
    missing=1
  else
    ok "$(python3 --version)"
  fi
  if detect_compose; then
    ok "Compose: ${COMPOSE[*]}"
  else
    print_runtime_help
    missing=1
  fi
  if need_cmd git; then
    ok "$(git --version)"
  else
    info "git is not installed; the bootstrap will download a source tarball"
  fi
  local arch
  arch="$(uname -m)"
  if [[ "$arch" != "x86_64" && "$arch" != "amd64" ]]; then
    info "This host is ${arch}. Published GuestOS images are linux/amd64; use --build on other CPUs if pull fails."
  fi
  return "$missing"
}

have_tty() {
  [[ -c /dev/tty ]] && (exec 3</dev/tty) 2>/dev/null
}

# curl | bash leaves the script on stdin. Never replace that pipe with
# /dev/tty: after main() returns, bash would wait on the terminal for more
# script and never give the shell back.
keep_pipe_stdin() {
  if [[ -t 0 ]]; then
    return 0
  fi
  if have_tty; then
    return 0
  fi
  info "No terminal available; interactive prompts need a TTY"
}

choose_install_dir() {
  local candidate
  if [[ "$DIR_EXPLICIT" -eq 1 ]]; then
    return 0
  fi
  for candidate in \
    /opt/proxmox-guestos-customization \
    /opt/guestos \
    "$HOME/guestos"
  do
    if [[ -f "$candidate/docker-compose.yml" ]]; then
      INSTALL_DIR="$candidate"
      info "Found existing GuestOS install at $INSTALL_DIR"
      return 0
    fi
  done
}

script_repo_root() {
  local src="${BASH_SOURCE[0]:-}"
  if [[ -z "$src" || ! -f "$src" ]]; then
    return 1
  fi
  local dir
  dir="$(cd "$(dirname "$src")/.." && pwd)"
  if [[ -f "$dir/docker-compose.yml" && -f "$dir/scripts/guestos_install.py" ]]; then
    printf '%s\n' "$dir"
    return 0
  fi
  return 1
}

latest_release_ref() {
  local json tag
  json="$(curl -fsSL "https://api.github.com/repos/${REPO_SLUG}/releases/latest" 2>/dev/null || true)"
  tag="$(printf '%s' "$json" | python3 -c 'import json,sys
try:
    data = json.load(sys.stdin)
except Exception:
    data = {}
print(data.get("tag_name") or "")
' 2>/dev/null || true)"
  if [[ -n "$tag" ]]; then
    printf '%s\n' "$tag"
    return 0
  fi
  printf '%s\n' "main"
}

git_in() {
  local dest="$1"
  shift
  # Root updating a checkout owned by another user hits Git's dubious-ownership
  # check. Trust this one directory for the command; do not change global config.
  # Keep Git off the curl pipe / terminal so it cannot swallow the script or hang.
  git -c "safe.directory=$dest" -C "$dest" "$@" </dev/null
}

fetch_project() {
  local dest="$1"
  local ref="$2"
  mkdir -p "$(dirname "$dest")"
  if [[ -d "$dest/.git" ]]; then
    dest="$(cd "$dest" && pwd)"
    info "Updating existing checkout in $dest"
    local changed
    changed="$(git_in "$dest" status --porcelain --untracked-files=no)" \
      || fail "Could not read the state of $dest"
    if [[ -n "$changed" ]]; then
      printf '%s\n' "$changed" >&2
      fail "Files in $dest were changed by hand, and an update would overwrite them. Move Compose changes to docker-compose.override.yml, then undo the edits (git -C $dest checkout -- FILE) and run this again."
    fi
    git_in "$dest" fetch --tags --force origin
    if ! git_in "$dest" checkout "$ref"; then
      git_in "$dest" checkout -B "$ref" "origin/$ref"
    fi
    git_in "$dest" pull --ff-only origin "$ref" 2>/dev/null || true
    return 0
  fi
  if [[ -e "$dest" && ! -d "$dest/.git" ]]; then
    fail "$dest exists and is not a Git checkout. Move it aside or pass --dir."
  fi
  if need_cmd git; then
    info "Cloning $REPO_URL ($ref) into $dest"
    git clone --branch "$ref" --depth 1 "$REPO_URL" "$dest" </dev/null 2>/dev/null \
      || {
        git clone "$REPO_URL" "$dest" </dev/null
        git_in "$dest" checkout "$ref"
      }
    return 0
  fi
  info "Downloading source tarball for $ref"
  local tmp
  tmp="$(mktemp -d)"
  curl -fsSL "https://github.com/${REPO_SLUG}/archive/${ref}.tar.gz" | tar -xz -C "$tmp"
  local extracted
  extracted="$(find "$tmp" -mindepth 1 -maxdepth 1 -type d | head -1)"
  [[ -n "$extracted" ]] || fail "Could not unpack the source tarball"
  mv "$extracted" "$dest"
  rm -rf "$tmp"
}

seed_env_for_pull() {
  local dest="$1"
  if [[ ! -f "$dest/.env" && -f "$dest/.env.example" ]]; then
    cp "$dest/.env.example" "$dest/.env"
    chmod 600 "$dest/.env"
    info "Seeded a temporary .env so Compose can pull images"
  fi
}

guestos_version() {
  local dest="$1"
  if [[ -n "${GUESTOS_VERSION:-}" ]]; then
    printf '%s\n' "$GUESTOS_VERSION"
    return 0
  fi
  if [[ -f "$dest/VERSION" ]]; then
    tr -d '[:space:]' < "$dest/VERSION"
    return 0
  fi
  printf '%s\n' "latest"
}

pull_images() {
  local dest="$1"
  local version
  version="$(guestos_version "$dest")"
  seed_env_for_pull "$dest"
  info "Pulling GuestOS images (GUESTOS_VERSION=$version)"
  (
    cd "$dest"
    export GUESTOS_VERSION="$version"
    "${COMPOSE[@]}" -f docker-compose.yml -f docker-compose.ghcr.yml pull </dev/null
  )
}

run_installer() {
  local dest="$1"
  shift
  local -a installer=(python3 scripts/guestos_install.py)
  if [[ "$BUILD_LOCAL" -eq 0 ]]; then
    installer+=(--ghcr)
  fi
  # Not "$@" on its own: bash before 4.4 calls an empty list unset.
  if [[ $# -gt 0 ]]; then
    installer+=("$@")
  fi
  info "Starting the CLI installer in $dest"
  (
    cd "$dest"
    # Prompts need the terminal. Leave the bootstrap stdin on the curl pipe
    # so bash can finish the script and return to the shell.
    if [[ ! -t 0 ]] && have_tty; then
      "${installer[@]}" </dev/tty
    else
      "${installer[@]}"
    fi
  )
}

main() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --help|-h)
        usage
        exit 0
        ;;
      --dir)
        INSTALL_DIR="${2:-}"
        [[ -n "$INSTALL_DIR" ]] || fail "--dir needs a path"
        DIR_EXPLICIT=1
        shift 2
        ;;
      --ref)
        REF="${2:-}"
        [[ -n "$REF" ]] || fail "--ref needs a branch, tag, or commit"
        shift 2
        ;;
      --check)
        CHECK_ONLY=1
        shift
        ;;
      --skip-pull)
        SKIP_PULL=1
        shift
        ;;
      --build)
        BUILD_LOCAL=1
        shift
        ;;
      --)
        shift
        INSTALL_ARGS+=("$@")
        break
        ;;
      *)
        INSTALL_ARGS+=("$1")
        shift
        ;;
    esac
  done

  keep_pipe_stdin
  if [[ "$CHECK_ONLY" -eq 1 ]]; then
    check_prereqs
    exit $?
  fi

  check_prereqs || fail "Install the missing tools, then run the bootstrap again."

  LOCAL_ROOT=""
  if LOCAL_ROOT="$(script_repo_root)"; then
    INSTALL_DIR="$LOCAL_ROOT"
    info "Using this checkout: $INSTALL_DIR"
  else
    choose_install_dir
    if [[ -z "$REF" ]]; then
      REF="$(latest_release_ref)"
      info "Using release $REF"
    fi
    fetch_project "$INSTALL_DIR" "$REF"
  fi

  if [[ "$BUILD_LOCAL" -eq 0 && "$SKIP_PULL" -eq 0 ]]; then
    pull_images "$INSTALL_DIR"
  elif [[ "$BUILD_LOCAL" -eq 1 ]]; then
    info "Skipping GHCR pull; Compose will build from the local Dockerfile"
  fi

  if [[ ${#INSTALL_ARGS[@]} -gt 0 ]]; then
    run_installer "$INSTALL_DIR" "${INSTALL_ARGS[@]}"
  else
    run_installer "$INSTALL_DIR"
  fi
}

# Keep this call last. curl | bash must be able to read the rest of the
# script from the pipe after main() returns.
main "$@"
exit $?
