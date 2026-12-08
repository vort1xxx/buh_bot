#!/bin/sh
set -eu
IFS= read -r buh_python < /opt/playerok-analytics/.updates/base-python
test -x "$buh_python" || { echo '[buh update] Не найден базовый Python; повторите установку.' >&2; exit 1; }
exec "$buh_python" /usr/local/lib/buh/update.py "$@"
