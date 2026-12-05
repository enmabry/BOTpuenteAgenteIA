#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PATH="$HOME/.local/bin:$PATH"

if [[ ! -f "$SCRIPT_DIR/.env" ]]; then
  echo "❌ Falta el archivo .env en $SCRIPT_DIR"
  echo "   Copia la plantilla y edítala:"
  echo "   cp .env.example .env"
  exit 1
fi

if [[ ! -x "$SCRIPT_DIR/.venv/bin/python" ]]; then
  echo "⚙️ Creando entorno virtual e instalando dependencias..."
  python3 -m venv "$SCRIPT_DIR/.venv"
  "$SCRIPT_DIR/.venv/bin/pip" install -r "$SCRIPT_DIR/requirements.txt"
fi

exec "$SCRIPT_DIR/.venv/bin/python" "$SCRIPT_DIR/bot.py"
