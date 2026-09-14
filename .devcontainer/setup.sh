#!/usr/bin/env bash
# One-time setup for a Codespace (or any devcontainer) running Familiar Studio.
#
# The point of this environment is to take heavy work off a laptop without
# giving anything up: the same Python version, the same locked dependencies,
# and the same system packages the CI matrix installs, so a suite that is green
# here is green there.
#
# Runs as onCreateCommand, which is executed once when the container is built
# and is included in a prebuild — put slow, cacheable work here rather than in
# postAttachCommand, which runs on every connect.
set -euo pipefail

echo "==> System packages"
# ripgrep: the Grep tool prefers it. bubblewrap: the linux_bwrap sandbox needs
# it. tmux: the *-native harnesses multiplex through it, and their absence is
# exactly what makes them unusable on a Windows host -- having them here is
# half the reason to run in a container at all.
sudo apt-get update -qq
sudo apt-get install -y -qq ripgrep bubblewrap tmux

# Ubuntu 24.04 blocks the unprivileged user namespaces bubblewrap needs. The
# container is ephemeral, so relaxing it here has no reach beyond this box.
sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0 >/dev/null 2>&1 || \
  echo "    (apparmor sysctl unavailable; the bwrap sandbox may be unusable)"

echo "==> uv"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

echo "==> Python dependencies (locked)"
# --frozen so the lockfile decides, never a resolver run: an environment that
# quietly resolves differently from CI is worse than no environment.
uv sync --frozen --extra all --group test

echo "==> Web dependencies"
# The SPA is only needed when you intend to build or test the frontend; skip it
# when pnpm is unavailable rather than failing the whole setup over it.
if command -v corepack >/dev/null 2>&1; then
  corepack enable >/dev/null 2>&1 || true
  corepack prepare pnpm@latest --activate >/dev/null 2>&1 || true
fi
if command -v pnpm >/dev/null 2>&1; then
  pnpm install --frozen-lockfile --filter web || \
    echo "    (pnpm install failed; run it by hand if you need the web bundle)"
else
  echo "    (pnpm unavailable; skipping web dependencies)"
fi

echo "==> Done"
