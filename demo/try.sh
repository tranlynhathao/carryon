#!/bin/sh
# One agent, two machines: save on the first, lose it, carry on on the second.
# Needs `docker compose up -d --wait` and uv. Everything it writes is in one temporary folder.
set -eu
cd "$(dirname "$0")/.."
uv sync --quiet --extra server

export DATABASE_URL=postgresql://carryon:carryon-dev@127.0.0.1:55433/carryon
export S3_ENDPOINT=http://127.0.0.1:58334 S3_ACCESS_KEY=carryon-dev S3_SECRET_KEY=carryon-dev-secret
export CARRYON_KEY="try-$$-$(date +%s)" CARRYON_SERVER=http://127.0.0.1:58091 CARRYON_WORKSPACE=try
work=$(mktemp -d)
carryon=.venv/bin/carryon

CARRYON_BOOTSTRAP_KEY=$CARRYON_KEY $carryon serve --port 58091 >"$work/server.log" 2>&1 &
server=$!
trap 'kill $server 2>/dev/null || true' EXIT
tries=0
until curl -sf "$CARRYON_SERVER/healthz" >/dev/null; do
  tries=$((tries + 1))
  if [ "$tries" -gt 150 ]; then cat "$work/server.log" >&2; exit 1; fi
  sleep 0.2
done

say() { printf '\n== %s\n' "$*"; }

say "machine A: an agent has a workspace of 4 MB"
mkdir -p "$work/a/src"
head -c 4000000 /dev/urandom >"$work/a/model.bin"
echo 'print("hello")' >"$work/a/src/main.py"
$carryon save "$work/a" --note "turn 1" >/dev/null

say "machine A: turn 2 changes one line"
echo 'print("fixed")' >>"$work/a/src/main.py"
$carryon save "$work/a" --note "turn 2" >/dev/null
cp -R "$work/a" "$work/expected"

say "machine A is gone"
mv "$work/a" "$work/lost"

say "machine B: carry on from the last turn"
$carryon restore @-1 "$work/b"
diff -r -x .carryon "$work/expected" "$work/b"
echo "every byte is back"
echo 'print("and on")' >>"$work/b/src/main.py"
$carryon save "$work/b" --note "turn 3, on machine B" >/dev/null

say "the workspace's history"
$carryon log
printf '\nThe files are in %s\n' "$work"
