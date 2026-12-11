#!/bin/sh
cd "$(dirname "$0")" || exit 1

# Forward a supervisor stop to the current child, including the sleep between runs.
child=
stop() {
  trap '' INT TERM HUP
  if [ -n "$child" ]; then
    kill -TERM "$child" 2>/dev/null
    wait "$child" 2>/dev/null
  fi
  exit 0
}
trap stop INT TERM HUP

while :; do
  python=python3
  if [ -x .venv/bin/python ]; then python=.venv/bin/python; fi
  "$python" -m app.worker &
  child=$!
  wait "$child"
  code=$?
  child=
  printf '%s Worker exited with code %s. Retrying in 10 minutes.\n' "$(date)" "$code"
  sleep 600 &
  child=$!
  wait "$child" || exit 1
  child=
done
