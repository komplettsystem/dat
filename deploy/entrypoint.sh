#!/bin/sh
# Starts the service inside the container. Everything that changes at run time lives in /data (a volume): the customers' and jobs' files,
# the locked mappings, the databases, the upload cache. The shipped schemas and word lists are copied in from the image at every start, so
# a new version brings new ones; plans.json is copied only the first time, because it is yours to edit.
set -e
mkdir -p /data/config/customers /data/config/jobs /data/store /data/state /data/out /data/tmp
cp -r /app/config/schemas /app/config/vocabularies /data/config/
[ -f /data/config/plans.json ] || cp /app/config/plans.json /data/config/plans.json
exec python -m transformer serve --config /app/config.toml --config-dir /data/config --store /data/store --state /data/state --out /data/out \
  --host 0.0.0.0 --port 8000 --mcp-port 8001 --scheduler
