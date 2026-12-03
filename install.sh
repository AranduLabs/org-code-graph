#!/usr/bin/env bash
# org-code-graph installer for macOS and Linux.
#
#   ./install.sh                      # from a clone: installs this checkout
#   ./install.sh --with-model         # also pre-downloads the embedding model (~130 MB)
#   ./install.sh --source 'git+ssh://git@github.com/AranduLabs/org-code-graph.git'
#   ./install.sh --uninstall
#
# What it does:
#   1. installs system deps: git + Universal Ctags (brew / apt / dnf / yum / pacman / apk / zypper)
#   2. installs uv (https://docs.astral.sh/uv/) if missing
#   3. installs the `org-code-graph` CLI as an isolated uv tool (Python 3.12 managed by uv; override with ORG_CODE_GRAPH_PYTHON)
#   4. runs `org-code-graph doctor`
set -euo pipefail

SOURCE="${ORG_CODE_GRAPH_SOURCE:-}"
DEFAULT_SOURCE="git+https://github.com/AranduLabs/org-code-graph.git"
SYSTEM_DEPS=1
WITH_MODEL=0
EDITABLE=0
UNINSTALL=0

usage() { sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --source) SOURCE="$2"; shift 2 ;;
    --no-system-deps) SYSTEM_DEPS=0; shift ;;
    --with-model) WITH_MODEL=1; shift ;;
    --editable) EDITABLE=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

if [ -t 1 ]; then B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; R=$'\033[31m'; N=$'\033[0m'; else B=; G=; Y=; R=; N=; fi
step() { printf '%s==>%s %s\n' "$B" "$N" "$*"; }
ok()   { printf '   %s✓%s %s\n' "$G" "$N" "$*"; }
warn() { printf '   %s!%s %s\n' "$Y" "$N" "$*"; }
die()  { printf '%serror:%s %s\n' "$R" "$N" "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

ORIG_PATH="$PATH"
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

if [ "$UNINSTALL" = 1 ]; then
  step "Uninstalling org-code-graph"
  have uv && uv tool uninstall org-code-graph || warn "org-code-graph was not installed with uv"
  echo "Caches are kept: remove ./.org-code-graph in your workspaces to drop mirrors, models and the graph."
  exit 0
fi

OS="$(uname -s)"
SUDO=""
if [ "$(id -u)" != 0 ]; then have sudo && SUDO="sudo"; fi

universal_ctags() {
  for c in "${ORG_CODE_GRAPH_CTAGS:-}" "$(command -v ctags 2>/dev/null || true)" \
           "$(command -v universal-ctags 2>/dev/null || true)" /opt/homebrew/bin/ctags /usr/local/bin/ctags /usr/bin/ctags; do
    [ -n "$c" ] && [ -x "$c" ] && "$c" --version 2>/dev/null | grep -q "Universal Ctags" && { echo "$c"; return 0; }
  done
  return 1
}

install_system_deps() {
  step "System dependencies (git, Universal Ctags)"
  if have git && universal_ctags >/dev/null; then
    ok "git and Universal Ctags already installed ($(universal_ctags))"
    return
  fi
  case "$OS" in
    Darwin)
      have brew || die "Homebrew is required on macOS: https://brew.sh (or install git + universal-ctags yourself and use --no-system-deps)"
      brew install git universal-ctags ;;
    Linux)
      if have apt-get; then
        $SUDO apt-get update -qq
        $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git curl ca-certificates universal-ctags
      elif have dnf; then $SUDO dnf install -y git curl ctags
      elif have yum; then $SUDO yum install -y git curl ctags
      elif have pacman; then $SUDO pacman -Sy --noconfirm --needed git curl ctags
      elif have apk; then $SUDO apk add --no-cache git curl ctags
      elif have zypper; then $SUDO zypper --non-interactive install git curl ctags
      else die "unsupported package manager: install git and Universal Ctags manually, then re-run with --no-system-deps"
      fi ;;
    *) die "unsupported OS: $OS (macOS and Linux only)" ;;
  esac
  have git || die "git installation failed"
  universal_ctags >/dev/null || die "Universal Ctags not found after install (your distro may ship Exuberant Ctags; build from https://github.com/universal-ctags/ctags)"
  ok "git $(git --version | awk '{print $3}'), $(universal_ctags)"
}

install_uv() {
  step "uv"
  if have uv; then ok "uv $(uv --version | awk '{print $2}')"; return; fi
  have curl || die "curl is required to install uv"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
  have uv || die "uv installation failed"
  ok "uv $(uv --version | awk '{print $2}')"
}

resolve_source() {
  if [ -n "$SOURCE" ]; then return; fi
  local here
  here="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
  if [ -n "$here" ] && [ -f "$here/pyproject.toml" ] && grep -q '^name = "org-code-graph"' "$here/pyproject.toml"; then
    SOURCE="$here"
  else
    SOURCE="$DEFAULT_SOURCE"
  fi
}

install_cli() {
  resolve_source
  step "org-code-graph CLI (from $SOURCE)"
  local args=(tool install --force --python "${ORG_CODE_GRAPH_PYTHON:-3.12}")
  if [ "$EDITABLE" = 1 ] && [ -d "$SOURCE" ]; then args+=(--editable); fi
  uv "${args[@]}" "$SOURCE"
  local bin_dir
  bin_dir="$(uv tool dir --bin 2>/dev/null || echo "$HOME/.local/bin")"
  export PATH="$bin_dir:$PATH"
  have org-code-graph || die "org-code-graph not found on PATH after install"
  ok "installed $(command -v org-code-graph)"
  case ":$ORIG_PATH:" in
    *":$bin_dir:"*) ;;
    *) warn "$bin_dir is not on your PATH: run \`uv tool update-shell\` (or add it to your shell profile) and open a new terminal" ;;
  esac
}

[ "$SYSTEM_DEPS" = 1 ] && install_system_deps || step "Skipping system dependencies (--no-system-deps)"
install_uv
install_cli

step "Checking the installation"
doctor_args=(doctor --download-grammars)  # tree-sitter grammars for call extraction (python, typescript, go, java, ...)
[ "$WITH_MODEL" = 1 ] && doctor_args+=(--download-model)
org-code-graph "${doctor_args[@]}" || warn "doctor reported problems (see above)"

cat <<EOF

${G}org-code-graph is ready.${N} Next steps:
  org-code-graph init                       # creates org-code-graph.yaml (edit the sources)
  export GITHUB_TOKEN=...                   # and/or GITLAB_TOKEN
  org-code-graph sync                       # first sync (downloads the embedding model once)
  org-code-graph overlap "what you are about to build"
  org-code-graph viz org                    # interactive graph of the organization
EOF
