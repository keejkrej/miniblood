#!/bin/sh
# Install the prebuilt worker and its matching catalog outside the workspace.
set -eu
cd "$(dirname "$0")"
dest=${1:-"$HOME/.local/share/miniblood/managed-tools"}
node=${NODE:-$(command -v node)}
case "$dest" in /*) ;; *) echo "Use an absolute installation directory" >&2; exit 1 ;; esac
"$node" -e 'const [major,minor] = process.versions.node.split(".").map(Number); if (major < 22 || major === 22 && minor < 19) throw Error("Node 22.19+ required")'
install -d -m700 "$dest"
install -m600 dist/worker.cjs dist/managed.json dist/LICENSE-* "$dest/"
install -m700 "$node" "$dest/node"
cat > "$dest/managed" <<'EOF'
#!/bin/sh
set -eu
unset NODE_OPTIONS NODE_PATH
exec "${0%/*}/node" "${0%/*}/worker.cjs" "$@"
EOF
chmod 700 "$dest/managed"
printf 'Installed managed tools. Set MINIBLOOD_MANAGED_TOOLS=%s/managed\n' "$dest"
