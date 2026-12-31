#!/bin/sh
# Install the swarm CLI and its local TLS 1.2 proxy.
#
# - builds the Blood package (swarm.main) with `blood build --release`
# - installs the binary to ~/.local/bin/swarm
# - copies the proxy script and the systemd user unit to
#   ~/.local/share/swarm/proxy/ (where the binary looks for them)
#
# Usage: ./install.sh
set -eu

BLOOD="${BLOOD:-blood}"
BIN_DIR="$HOME/.local/bin"
SHARE_DIR="$HOME/.local/share/swarm"
PROXY_DIR="$SHARE_DIR/proxy"

if ! command -v "$BLOOD" >/dev/null 2>&1; then
    echo "error: '$BLOOD' not found in PATH" >&2
    echo "install Blood 0.0.28 first: curl -fsSL https://blood-lang.org/install.sh | sh" >&2
    exit 1
fi

cd "$(dirname "$0")"

echo "building swarm.main (release)..."
mkdir -p "$BIN_DIR"
"$BLOOD" build --release swarm.main -o "$BIN_DIR/swarm"

echo "installing proxy to $PROXY_DIR..."
mkdir -p "$PROXY_DIR"
cp proxy/adaption_proxy.py "$PROXY_DIR/adaption_proxy.py"
cp proxy/swarm-proxy.service "$PROXY_DIR/swarm-proxy.service"
chmod +x "$PROXY_DIR/adaption_proxy.py"

echo
echo "done."
echo "  binary: $BIN_DIR/swarm"
echo "  proxy:  $PROXY_DIR/adaption_proxy.py"
echo
echo "make sure $BIN_DIR is in your PATH, then authenticate with:"
echo "  export ADAPTION_API_KEY=\"your-api-key\""
echo "or write the key (single line) to ~/.config/adaption/api_key"
