#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_NAME="agy-telegram-bot.service"
USER_UNIT_DIR="$HOME/.config/systemd/user"
TARGET_UNIT="$USER_UNIT_DIR/$SERVICE_NAME"
TEMPLATE="$SCRIPT_DIR/systemd/$SERVICE_NAME.template"

case "${1:-install}" in
  --status|status)
    systemctl --user status "$SERVICE_NAME" --no-pager || true
    echo "---"
    loginctl show-user "$USER" -p Linger || true
    echo "---"
    systemd-inhibit --list | grep -E "WHO|BOTpuenteAgenteIA" || true
    exit 0
    ;;
  --uninstall|uninstall)
    systemctl --user disable --now "$SERVICE_NAME" 2>/dev/null || true
    rm -f "$TARGET_UNIT"
    systemctl --user daemon-reload
    echo "✅ Servicio $SERVICE_NAME desinstalado."
    exit 0
    ;;
  install|--install)
    ;;
  *)
    echo "Uso: $0 [install|--status|--uninstall]"
    exit 1
    ;;
esac

if [[ ! -f "$SCRIPT_DIR/.env" ]]; then
  echo "❌ Falta $SCRIPT_DIR/.env"
  echo "   Primero copia y completa tus credenciales:"
  echo "   cp .env.example .env && nano .env"
  exit 1
fi

if grep -q "reemplaza-con-tu-token" "$SCRIPT_DIR/.env"; then
  echo "❌ BOT_TOKEN en .env todavía tiene el valor de ejemplo. Edita .env primero."
  exit 1
fi

if [[ ! -x "$SCRIPT_DIR/.venv/bin/python" ]]; then
  echo "⚙️ Creando .venv e instalando dependencias..."
  python3 -m venv "$SCRIPT_DIR/.venv"
  "$SCRIPT_DIR/.venv/bin/pip" install -r "$SCRIPT_DIR/requirements.txt"
fi

mkdir -p "$USER_UNIT_DIR"
sed \
  -e "s|/home/bry/Documentos/Repositorios/BOTpuenteAgenteIA|$SCRIPT_DIR|g" \
  -e "s|/home/bry/.local/bin|$HOME/.local/bin|g" \
  "$TEMPLATE" > "$TARGET_UNIT"

systemctl --user daemon-reload
systemctl --user enable --now "$SERVICE_NAME"

LINGER_STATE="$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || echo "no")"
if [[ "$LINGER_STATE" != "yes" ]]; then
  echo "⚙️ Activando linger para que el servicio siga vivo incluso fuera de sesión gráfica..."
  if ! loginctl enable-linger "$USER" 2>/dev/null; then
    echo "⚠️ No se pudo activar linger automáticamente. Ejecuta manualmente:"
    echo "   sudo loginctl enable-linger $USER"
  fi
fi

mkdir -p "$HOME/.local/bin"
ln -sfn "$SCRIPT_DIR/talos_cli.py" "$HOME/.local/bin/talos"

if [[ -f "$SCRIPT_DIR/agents/talos/agent.md" ]]; then
  mkdir -p "$HOME/.gemini/config/agents/talos"
  ln -sfn "$SCRIPT_DIR/agents/talos/agent.md" "$HOME/.gemini/config/agents/talos/agent.md"
fi

echo ""
echo "✅ Servicio instalado y en marcha ($SERVICE_NAME)."
echo "   Agente agy:     agy --agent talos (instalado en ~/.gemini/config/agents/talos/agent.md)"
echo "   CLI en Warp:    talos  |  talos diff  |  talos status  |  talos watch"
echo "   Ver estado:     ./install-service.sh --status"
echo "   Ver logs vivo:  journalctl --user -u $SERVICE_NAME -f"
echo "   Desinstalar:    ./install-service.sh --uninstall"
