#!/usr/bin/env bash
# Give scripts a key of their own (DEV-1052): adds SCRIPT_API_KEY to the .env
# file that holds the server's ADMIN_API_KEY. The key is never printed.
#
#   bash scripts/add_script_key.sh /path/to/.env            # adds it when missing
#   bash scripts/add_script_key.sh /path/to/.env --rotate   # replaces it
#
# Restart the server afterwards: bash scripts/redeploy.sh --restart-only
set -euo pipefail
FILE="${1:?usage: add_script_key.sh /path/to/.env [--rotate]}"
[ -f "$FILE" ] && [ -w "$FILE" ] || { echo "cannot write $FILE" >&2; exit 1; }
grep -q '^ADMIN_API_KEY=..*' "$FILE" || { echo "$FILE has no ADMIN_API_KEY; wrong file?" >&2; exit 1; }
if grep -q '^SCRIPT_API_KEY=..*' "$FILE" && [ "${2:-}" != "--rotate" ]; then
  echo "SCRIPT_API_KEY is already set in $FILE; nothing changed (--rotate replaces it)"; exit 0
fi
# Written in place, so the file keeps its owner, mode and ACL.
python3 - "$FILE" <<'PY'
import re, secrets, sys
path = sys.argv[1]
with open(path, "r+") as f:
    text = f.read()
    kept = re.sub(r"^SCRIPT_API_KEY=.*\n?", "", text, flags=re.M)
    new = kept + ("" if kept.endswith("\n") or not kept else "\n") + f"SCRIPT_API_KEY={secrets.token_urlsafe(32)}\n"
    f.seek(0); f.write(new); f.truncate()
PY
echo "SCRIPT_API_KEY written to $FILE. Restart the server to use it."
