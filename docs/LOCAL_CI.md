# Local CI and releases

The checks in `.github/workflows/` can run on your own machine. This matters for
repos with few CI minutes (private repos) and gives faster feedback before a push.

## One-time setup

```bash
brew install gitleaks trivy
```

You also need Python 3.12, because CI uses it. The script finds `python3.12` on
`PATH`, or you can set `CI_PYTHON=/path/to/python3.12`. On its first run it
creates `.venv-ci/`, which is git-ignored. It rebuilds that folder whenever the
`requirements*.txt` files change.

To run the fast checks before every push:

```bash
git config core.hooksPath .githooks
```

To skip the hook for one push, use `git push --no-verify`. To turn it off again,
run `git config --unset core.hooksPath`.

## Checks: `scripts/ci-local.sh`

| Command | Runs |
|---|---|
| `scripts/ci-local.sh --fast` | Both pytest suites (same coverage limits as CI), bandit, gitleaks |
| `scripts/ci-local.sh` | The fast checks, plus pip-audit and `trivy fs` (CRITICAL/HIGH, fixed only) |
| `scripts/ci-local.sh --image` | The full checks, plus a Docker image build and a `trivy image` scan (report only, as in CI) |
| `scripts/ci-local.sh --image --amd64` | The same, but builds for `linux/amd64` like CI. This is slow on Apple Silicon. |

Every check runs even after an earlier one fails. A summary at the end lists the
failures, and the exit code is non-zero if anything failed.

Keep the tool versions in this script (`pip-audit`, `bandit`) in step with
`security.yml`.

## Releases: `scripts/release-local.sh`

The script does locally what `release.yml` does in CI: it builds the source
archive, `SHA256SUMS`, the CycloneDX SBOM and the amd64 image. It reads the
version from `VERSION` and uses the tag `v<VERSION>`. Its output goes to
`dist/release/<tag>/`.

```bash
scripts/release-local.sh --no-image   # dry run without the image build
scripts/release-local.sh              # dry run with the amd64 image build (no push)
scripts/release-local.sh --publish    # tag, push the image, push the tag, create the GitHub release
```

Before you use `--publish`, run `gh auth login` and `docker login ghcr.io`. The
GHCR login needs a token with the `write:packages` scope. The image name defaults
to `ghcr.io/<owner>/<repo>`. Set `IMAGE=...` to use a different name.

`--publish` won't run in a repo where `release.yml` already releases when a tag is
pushed, such as this public repo, because that would create the release twice.
It's meant for repos that release from a workstation.

On Apple Silicon the amd64 image builds under emulation and takes a while. A
remote amd64 buildx builder (for example a VM on Proxmox) would speed it up:
`docker buildx create --name pve --use ssh://user@host`.
