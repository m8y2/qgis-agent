#!/usr/bin/env bash
# Put qgis-agent on your PATH. Re-run after moving the folder.
set -euo pipefail
HERE="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

for dir in /opt/homebrew/bin /usr/local/bin "$HOME/.local/bin"; do
  if [ -d "$dir" ] && [ -w "$dir" ]; then TARGET="$dir"; break; fi
done
if [ -z "${TARGET:-}" ]; then
  TARGET="$HOME/.local/bin"; mkdir -p "$TARGET"
  echo "note: add $TARGET to your PATH"
fi

ln -sfn "$HERE/qgis-agent" "$TARGET/qgis-agent"
ln -sfn "$HERE/qgis-agent" "$TARGET/qgis"
chmod +x "$HERE/qgis-agent" "$HERE/qgis_agent.py" "$HERE/qgis_mcp_server.py"
echo "installed: $TARGET/qgis and $TARGET/qgis-agent -> $HERE/qgis-agent"

command -v opencode >/dev/null || echo "next: install opencode (brew install sst/tap/opencode) and run 'qgis' then /connect"
