#!/usr/bin/env bash
# One-line macOS / Linux installer for swax:
#   curl -fsSL https://raw.githubusercontent.com/OTE22/swax/main/scripts/install.sh | bash
set -euo pipefail

if ! command -v uv >/dev/null 2>&1; then
  echo "Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

echo "Installing swax globally via uv..."
uv tool install --force git+https://github.com/OTE22/swax.git
echo ""
echo "swax installed! Try:"
echo '  swax -p "explain this repo"'
echo "  swax"
