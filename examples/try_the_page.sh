#!/usr/bin/env bash
# Try the upload page on your own computer, with a demo customer and a sample file. From the project folder:
#   bash examples/try_the_page.sh
# It makes a scratch folder (nothing in the project changes), prints an invitation link and the sample file to upload, and starts the
# service on http://127.0.0.1:8765 (change the port with PORT=9000). Open the link: the page shows your token and a button that opens the
# upload page. There, choose the sample file, keep the name leads.csv, press Send, open "Make a new job", choose lead_generation, name the job, press Make the job, then Run. The run uses the real model (the key in .env):
# about a third of a cent. Stop the service with Ctrl-C. Needs the project's .venv (see the README).
set -euo pipefail
cd "$(dirname "$0")/.."
PORT="${PORT:-8765}"
WORK="$(mktemp -d)"
cp -R config "$WORK/config"
cp config.toml "$WORK/config.toml"
rm -f "$WORK"/config/jobs/*.json
echo '{"customer": "demo", "description": "try the page"}' > "$WORK/config/customers/demo.json"
.venv/bin/python - "$WORK/leads.csv" <<'PY'
import csv, sys
products, countries = ["Auto", "Gesundheit", "Leben", "Haus"], ["DE", "IT", "FR", ""]
with open(sys.argv[1], "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["ref", "mail", "product", "created", "cc", "gdpr_ok"])
    for i in range(300):
        w.writerow([f"L{i}", f"Person{i}@Example.com", products[i % 4], f"2026-11-{1 + i % 28:02d} 10:15:00", countries[i % 4], "ja" if i % 2 else "nein"])
PY
ARGS=(--config "$WORK/config.toml" --config-dir "$WORK/config" --store "$WORK/store" --state "$WORK/state" --out "$WORK/out")
echo
.venv/bin/python -m transformer invite create demo --label "try the page" --base-url "http://127.0.0.1:$PORT" "${ARGS[@]}"
echo "Sample file to upload: $WORK/leads.csv"
echo "Scratch folder: $WORK (delete it when you are done)"
echo
export TRANSFORMER_API_TOKEN="$(.venv/bin/python -c 'import secrets; print(secrets.token_hex(16))')"
exec .venv/bin/python -m transformer serve "${ARGS[@]}" --port "$PORT"
