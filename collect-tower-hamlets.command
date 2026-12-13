#!/bin/zsh
set -eu
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
unset PLANNING_DB
if [[ ! -x .venv/bin/planning ]]; then
    uv sync --locked --all-packages
fi
.venv/bin/planning db migrate
echo 'Syncing Tower Hamlets. Completed applications are saved individually to data/planning.sqlite.'
.venv/bin/planning sync tower_hamlets
.venv/bin/python - <<'PY'
import sqlite3
with sqlite3.connect("file:data/planning.sqlite?mode=ro", uri=True) as db:
    count = db.execute("SELECT count(*) FROM v_current_applications WHERE authority_id='tower_hamlets'").fetchone()[0]
    print(f"{count} Tower Hamlets applications with details saved.")
PY
