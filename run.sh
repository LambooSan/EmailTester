#!/bin/sh
# Запуск EmailTester на macOS/Linux: создаёт venv при первом старте,
# ставит Flask и открывает UI в браузере.
#
#   ./run.sh            # веб-UI на http://127.0.0.1:8765
#   ./run.sh --port 9000
set -eu

cd "$(dirname "$0")"

VENV=".venv"
PY="$VENV/bin/python"

if [ ! -x "$PY" ]; then
  echo "Создаю виртуальное окружение…"
  python3 -m venv "$VENV"
fi

if ! "$PY" -c "import flask" >/dev/null 2>&1; then
  echo "Ставлю Flask…"
  "$VENV/bin/pip" install --quiet --upgrade pip
  "$VENV/bin/pip" install --quiet flask
fi

exec "$PY" app.py "$@"