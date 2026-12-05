# BOTpuenteAgenteIA — Puente Telegram → Antigravity CLI (`agy`)

Bot privado de Telegram en Python para enviar instrucciones desde tu teléfono al agente de terminal **`agy` (Antigravity CLI)** en modo headless (`--output-format stream-json`), con animación de espera en vivo, control anti-reposo (`systemd-inhibit`) para salir dejando la pantalla bloqueada y servicio opcional `systemd --user`.

## Características

- **Whitelist estricta** por `ALLOWED_USER_ID` (mensajes y botones inline).
- **Panel de control interactivo (`/panel` / `/panel pin`)**: tarjeta sobria auto-actualizable con nodo (`NODE_NAME`), uptime, carpeta, rama Git, modo, modelo, hilo y batería; botonera para saltar entre repos de `REPOS_ROOT` en 1 toque, cambiar de modo (`plan`/`auto`/`accept-edits`/`YOLO`), ver `git status`/`diff` en 0 tokens, consultar historial, alternar anti-reposo o cancelar tareas.
- **Estado persistente y auditoría ([state_store.py](file:///home/bry/Documentos/Repositorios/BOTpuenteAgenteIA/state_store.py))**:
  - `state.json` (escritura atómica, `chmod 600`): conserva carpeta actual, modo, modelo, persona, hilos `/c` por carpeta y el panel fijado aunque se reinicie el servicio.
  - `talos.db` (`sqlite3` en modo WAL): registra cada ejecución (repo, rama, duración, pasos, archivos modificados, tokens) consultable desde `/history` y listo como backend desacoplado para un futuro dashboard web.
- **Anclaje de contexto y confirmación inteligente en YOLO**: cada orden lleva el nodo, ruta absoluta y rama Git con restricción explícita de alcance; `/cd` y el selector se bloquean mientras hay una tarea en curso, y en modo `YOLO` (`YOLO_CONFIRM=true`) pide confirmación con botón antes de ejecutar.
- **Animación de espera detallada**: `ChatAction.TYPING` + tarjeta sobria cada 4 s con tiempo, paso, contador de ops, acción actual y últimas acciones completadas; timeout por defecto de **45 minutos** (`TIMEOUT_SEC=2700`).
- **Anti-reposo inteligente (`/awake`)**: bloqueo `systemd-inhibit` (`idle:sleep` por defecto) respaldado por pipe — puedes bloquear pantalla (`Super+L`) y seguir operando desde el móvil.
- **Formateador Markdown → Telegram HTML + política de alta señal**: convierte encabezados, negritas, cursivas, listas, checkboxes, citas, tablas, enlaces (`file://` → `<code>`) y bloques de código; si supera ~3500 caracteres adjunta `talos_output.txt` y deja solo el cierre esencial en el chat.
- **Identidad nativa de Talos ([agents/talos/agent.md](file:///home/bry/Documentos/Repositorios/BOTpuenteAgenteIA/agents/talos/agent.md))**: agente custom global de `agy` (`--agent talos`, enlazado en `~/.gemini/config/agents/talos/agent.md`) usable tanto desde Telegram como directamente en Warp (`agy --agent talos` o `/agents`), más avatar propio en [assets/talos-avatar.jpg](file:///home/bry/Documentos/Repositorios/BOTpuenteAgenteIA/assets/talos-avatar.jpg) (`/persona on|off` alterna entre `talos` y el agente por defecto).

---

## Configuración rápida (5 minutos)

### 1. Crea tu bot y obtén tu ID en Telegram

1. Abre **@BotFather**, ejecuta `/newbot` y copia el `BOT_TOKEN`.
2. Abre **@userinfobot** (o **@raw_data_bot**) y copia tu `Id` numérico.

### 2. Crea tu archivo `.env`

```bash
cp .env.example .env
```

Edita `.env` y completa al menos:

```env
BOT_TOKEN=123456789:ABC-tu-token-real
ALLOWED_USER_ID=123456789
DEFAULT_WORKDIR=/home/bry/Documentos/Repositorios
KEEP_AWAKE=true
KEEP_AWAKE_WHAT=idle:sleep
```

### 3. Verifica `agy` autenticado

```bash
agy -p "di hola en una línea"
```

### 4. Arranca el bot

**Opción A — Manual en una pestaña de Warp:**

```bash
./run.sh
```

**Opción B — En segundo plano sin depender de Warp (`systemd --user` + `linger`):**

```bash
./install-service.sh
```

Con la Opción B el bot sigue vivo aunque cierres Warp, bloquees la pantalla o cierres sesión. Para ver su estado, logs o desinstalarlo:

```bash
./install-service.sh --status
journalctl --user -u agy-telegram-bot.service -f
./install-service.sh --uninstall
```

---

## Salir de casa con el portátil bloqueado (Anti-reposo vs Suspensión)

- **Bloquear pantalla (`Super+L` / `Ctrl+Alt+L`) + `KEEP_AWAKE=true`**: la pantalla queda bloqueada con contraseña (y se apaga por ahorro de pantalla), pero `systemd-inhibit --what=idle:sleep` impide que el sistema se suspenda por inactividad. El bot sigue escuchando tus mensajes desde la calle.
- **Si quieres cerrar la tapa en un escritorio**: envía `/awake lid` desde Telegram (o configura `KEEP_AWAKE_WHAT=idle:sleep:handle-lid-switch`). Asegúrate de dejar el portátil ventilado (no lo metas cerrado en una mochila así).
- **Cuando termines desde fuera**: envía `/awake off` para liberar el inhibidor y permitir que el portátil entre en reposo normal y ahorre batería.
- **¿Se puede despertar si ya se suspendió?** Una vez que Linux entra en suspensión, la CPU y el Wi-Fi se apagan y Telegram no puede despertarlo por sí solo (para eso haría falta Wake-on-LAN por cable Ethernet desde un router/dispositivo encendido en tu red local). Mantenerlo despierto con `/awake` mientras trabajas y apagarlo con `/awake off` al terminar es la forma fiable sin hardware extra.

---

## Comandos disponibles en Telegram

| Comando | Descripción |
| --- | --- |
| `<texto normal>` | Ejecuta una nueva instrucción anclada al repo actual |
| `/panel [pin]` | Abre el panel interactivo de control (y lo fija con `pin`) |
| `/pwd` | Muestra nodo, carpeta, rama Git, modo, modelo, hilo, energía |
| `/git` | Muestra `git status -sb` + `git diff --stat` en ~0.1 s (0 tokens) |
| `/open` | Muestra los comandos para abrir esa sesión directamente en Warp |
| `/history [repo\|N]` | Muestra las últimas ejecuciones registradas en `talos.db` |
| `/c <instrucción>` | Continúa la última conversación en la carpeta actual |
| `/new` | Olvida el hilo guardado para la carpeta actual |
| `/cd <ruta>` | Cambia el directorio de trabajo (bloqueado si hay tarea activa) |
| `/ls [ruta]` | Lista carpetas y archivos |
| `/awake [on\|lid\|off]` | Controla el bloqueo anti-reposo (`systemd-inhibit`) y muestra batería/AC |
| `/persona [on\|off]` | Activa/desactiva el perfil y tono de `PERSONA.md` en hilos nuevos |
| `/yolo` | Activa/desactiva `--dangerously-skip-permissions` |
| `/confirm [on\|off]` | Activa/desactiva el botón de confirmación previa en modo YOLO |
| `/mode [default\|auto\|accept-edits\|plan]` | Cambia `--mode` de `agy` |
| `/model [slug\|default]` | Fija un modelo específico o vuelve al modelo por defecto |
| `/models` | Lista los modelos disponibles en `agy` |
| `/cancel` | Cancela la tarea en ejecución |
| `/help` | Muestra la ayuda rápida |

---

## Abrir sesiones de Talos directamente en Warp (`talos`)

Talos corre `agy` en modo headless (sin ventana gráfica abierta), pero `agy` persiste cada sesión con su `conversation_id`. Desde cualquier pestaña de Warp tienes disponible el comando **`talos`** (`~/.local/bin/talos`):

```bash
talos                  # abre en Warp la última sesión interactiva de agy (con /diff y /rewind)
talos open <ID>        # abre en Warp una ejecución concreta del historial
talos diff [ID]        # muestra git status + diff completo con color del repo tocado
talos status           # nodo, repo, Git, servicio, tarea en curso y última ejecución
talos log [N]          # tabla de las últimas N ejecuciones desde talos.db
talos watch            # consola espejo continua en Warp (déjala abierta antes de salir)
talos watch --logs     # logs crudos del servicio systemd (journalctl -f)
cd "$(talos path)"     # salta en tu shell actual al directorio donde está apuntando Talos
```

---

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```
