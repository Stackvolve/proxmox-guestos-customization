#!/usr/bin/env bash
# Run the same checks as .github/workflows/tests.yml and security.yml on this machine.
#
#   scripts/ci-local.sh            tests + bandit + pip-audit + gitleaks + trivy fs
#   scripts/ci-local.sh --fast     tests + bandit + gitleaks (used by the pre-push hook)
#   scripts/ci-local.sh --image    full run, plus build the image and scan it with trivy
#   scripts/ci-local.sh --image --amd64   build the image for linux/amd64 like CI (slow on arm64)
#
# Python checks run in .venv-ci with Python 3.12 (same as CI). Override with CI_PYTHON=/path/to/python.
# Needs gitleaks and trivy on PATH:  brew install gitleaks trivy
set -uo pipefail

FAST=0
IMAGE=0
PLATFORM=""
for arg in "$@"; do
  case "$arg" in
    --fast)  FAST=1 ;;
    --image) IMAGE=1 ;;
    --amd64) PLATFORM="linux/amd64" ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done

ROOT="$(git rev-parse --show-toplevel)" || exit 2
cd "$ROOT" || exit 2

if [ -t 1 ]; then B=$'\033[1m'; R=$'\033[31m'; G=$'\033[32m'; Y=$'\033[33m'; N=$'\033[0m'; else B= R= G= Y= N=; fi

# Tool pins: keep in step with .github/workflows/security.yml
PIP_AUDIT_PIN='pip-audit==2.9.0'
BANDIT_PIN='bandit[toml]==1.8.3'

# --- Python 3.12 venv -------------------------------------------------------
PY="${CI_PYTHON:-python3.12}"
VENV="$ROOT/.venv-ci"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "${R}Python 3.12 not found ($PY). Install it or set CI_PYTHON.${N}" >&2
  exit 2
fi
STAMP="$(cat requirements.txt requirements-dev.txt; echo "$PIP_AUDIT_PIN $BANDIT_PIN"; "$PY" -V)"
STAMP="$(printf '%s' "$STAMP" | shasum -a 256 | cut -d' ' -f1)"
if [ ! -x "$VENV/bin/python" ] || [ "$(cat "$VENV/.stamp" 2>/dev/null)" != "$STAMP" ]; then
  echo "${B}==> Preparing $VENV ($("$PY" -V))${N}"
  rm -rf "$VENV"
  "$PY" -m venv "$VENV" || exit 2
  "$VENV/bin/pip" install -q --upgrade pip || exit 2
  "$VENV/bin/pip" install -q -r requirements-dev.txt "$PIP_AUDIT_PIN" "$BANDIT_PIN" || exit 2
  echo "$STAMP" > "$VENV/.stamp"
fi
export PATH="$VENV/bin:$PATH"

# --- step runner ------------------------------------------------------------
FAILED=()
PASSED=()
step() {
  local name="$1"; shift
  echo
  echo "${B}==> $name${N}"
  if "$@"; then
    PASSED+=("$name")
  else
    echo "${R}FAILED: $name${N}"
    FAILED+=("$name")
  fi
}
need() {
  command -v "$1" >/dev/null 2>&1 && return 0
  echo "${R}$1 is not installed. Install it with: brew install $1${N}"
  return 1
}

# Folders that exist on a dev machine but not in a CI checkout.
TRIVY_SKIP=(--skip-dirs venv --skip-dirs .venv-ci --skip-dirs tmp --skip-dirs dist
            --skip-dirs instance --skip-dirs screenshots --skip-dirs .claude --skip-files 'guestos-*.tar.gz')

# --- checks (same commands as the workflows) --------------------------------
step "pytest: web + core (not api)" \
  pytest -q -m "not api" --cov=app --cov-report=term --cov-fail-under=55 --cov-config=tests/coveragerc.not_api
step "pytest: api" \
  pytest -q -m api --cov=app --cov-report=term --cov-fail-under=40 --cov-config=tests/coveragerc.api
step "bandit (Python SAST)" \
  bandit -q -r app -c .bandit -ll -ii
step "gitleaks (secrets in git history)" \
  bash -c 'command -v gitleaks >/dev/null || { echo "gitleaks is not installed. Install it with: brew install gitleaks"; exit 1; }; gitleaks detect --source . --redact --no-banner'

if [ "$FAST" = 0 ]; then
  step "pip-audit (dependency CVEs)" \
    pip-audit -r requirements.txt --progress-spinner off
  step "trivy fs (CRITICAL/HIGH, fixed only)" \
    bash -c 'command -v trivy >/dev/null || { echo "trivy is not installed. Install it with: brew install trivy"; exit 1; }; trivy fs --quiet --severity CRITICAL,HIGH --ignore-unfixed --exit-code 1 "$@" .' _ "${TRIVY_SKIP[@]}"
fi

if [ "$IMAGE" = 1 ]; then
  build_args=(build -t guestos-ci:local .)
  [ -n "$PLATFORM" ] && build_args=(buildx build --platform "$PLATFORM" --load -t guestos-ci:local .)
  step "docker build ${PLATFORM:-native}" docker "${build_args[@]}"
  # CI reports image findings without failing the build (exit-code 0); same here.
  step "trivy image (report only)" \
    bash -c 'command -v trivy >/dev/null || { echo "trivy is not installed. Install it with: brew install trivy"; exit 1; }; trivy image --quiet --scanners vuln --severity CRITICAL,HIGH --ignore-unfixed --exit-code 0 guestos-ci:local'
fi

# --- summary ----------------------------------------------------------------
echo
echo "${B}==> Summary${N}"
for s in "${PASSED[@]+"${PASSED[@]}"}"; do echo "  ${G}ok${N}    $s"; done
for s in "${FAILED[@]+"${FAILED[@]}"}"; do echo "  ${R}FAIL${N}  $s"; done
if [ "${#FAILED[@]}" -gt 0 ]; then
  echo "${R}${#FAILED[@]} check(s) failed.${N}"
  exit 1
fi
echo "${G}All checks passed.${N}"
[ "$FAST" = 1 ] && echo "${Y}(fast mode: pip-audit and trivy were skipped)${N}"
exit 0
