"""Talos — Telegram control bridge for Antigravity CLI (`agy`)."""

from __future__ import annotations

import asyncio
import html
import io
import logging
import os
import secrets
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from agy_bridge import (
    DEFAULT_TIMEOUT_SEC,
    VALID_MODES,
    AgyResult,
    StreamState,
    agent_is_installed,
    build_agy_cmd,
    build_anchored_prompt,
    clean_console_text,
    format_duration,
    format_telegram_html,
    load_persona_text,
    resolve_agy_binary,
    resolve_target_dir,
    run_agy,
    split_markdown_chunks,
    terminate_process,
)
from power_guard import (
    AWAKE_PRESETS,
    PowerGuard,
    normalize_inhibit_what,
    read_power_status,
)
from state_store import (
    ActiveRun,
    ActiveRunStore,
    ExecutionHistory,
    GitInfo,
    PersistedState,
    RunRecord,
    StateStore,
    format_short_path,
    get_git_info,
    get_git_report,
    get_node_name,
    get_uptime_short,
    list_projects,
)

BASE_DIR = Path(__file__).resolve().parent
FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
MAX_TELEGRAM_HTML_LEN = 3500
EXCERPT_RAW_LEN = 1400
SPINNER_INTERVAL_SEC = 4.0
PENDING_YOLO_TTL_SEC = 300.0
MAX_PANEL_PROJECTS = 16
RULE = "──────────────────"

logger = logging.getLogger("talos_bot")


def configure_logging() -> None:
    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        level=logging.INFO,
    )
    # Evita registrar URLs de Telegram (que contienen BOT_TOKEN) en logs HTTP.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


@dataclass
class PendingPrompt:
    prompt: str
    resume: bool
    expected_dir: Path
    created_at: float


@dataclass
class BotConfig:
    bot_token: str
    allowed_user_ids: set[int]
    default_workdir: Path
    repos_root: Path
    node_name: str
    timeout_sec: int
    agy_bin: str | None
    default_mode: str | None
    default_model: str | None
    start_yolo: bool
    yolo_confirm: bool
    keep_awake: bool
    keep_awake_what: str
    persona_file: Path | None
    persona_enabled: bool
    state_file: Path
    history_db: Path
    active_run_file: Path = field(default_factory=lambda: BASE_DIR / "active_run.json")
    agy_agent: str | None = "talos"


@dataclass
class BotState:
    current_dir: Path
    yolo_mode: bool = False
    agy_mode: str | None = None
    agy_model: str | None = None
    persona_enabled: bool = True
    yolo_confirm: bool = True
    conversations_by_dir: dict[str, str] = field(default_factory=dict)
    panel_chat_id: int | None = None
    panel_message_id: int | None = None
    run_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_proc: asyncio.subprocess.Process | None = None
    active_cancel_event: asyncio.Event | None = None
    active_repo_name: str | None = None
    power_guard: PowerGuard = field(default_factory=PowerGuard)
    pending_prompts: dict[str, PendingPrompt] = field(default_factory=dict)

    def current_conversation_id(self) -> str | None:
        return self.conversations_by_dir.get(str(self.current_dir))

    def set_conversation_id(self, workdir: Path, conv_id: str) -> None:
        self.conversations_by_dir[str(workdir)] = conv_id

    def clear_conversation_id(self, workdir: Path) -> str | None:
        return self.conversations_by_dir.pop(str(workdir), None)

    def mode_badge(self) -> str:
        if self.yolo_mode:
            return "YOLO"
        if self.agy_mode:
            return self.agy_mode.upper()
        return "SAFE"

    def to_persisted(self) -> PersistedState:
        return PersistedState(
            cwd=self.current_dir,
            yolo_mode=self.yolo_mode,
            agy_mode=self.agy_mode,
            agy_model=self.agy_model,
            persona_enabled=self.persona_enabled,
            yolo_confirm=self.yolo_confirm,
            conversations_by_dir=dict(self.conversations_by_dir),
            panel_chat_id=self.panel_chat_id,
            panel_message_id=self.panel_message_id,
        )

    @classmethod
    def from_persisted(cls, persisted: PersistedState) -> BotState:
        return cls(
            current_dir=persisted.cwd,
            yolo_mode=persisted.yolo_mode,
            agy_mode=persisted.agy_mode,
            agy_model=persisted.agy_model,
            persona_enabled=persisted.persona_enabled,
            yolo_confirm=persisted.yolo_confirm,
            conversations_by_dir=dict(persisted.conversations_by_dir),
            panel_chat_id=persisted.panel_chat_id,
            panel_message_id=persisted.panel_message_id,
        )


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "si", "sí"}


def _resolve_repo_relative_path(raw: str | None, default_name: str) -> Path:
    val = (raw or "").strip() or default_name
    candidate = Path(val).expanduser()
    if not candidate.is_absolute():
        candidate = (BASE_DIR / candidate).resolve()
    return candidate


def _resolve_persona_path(raw: str | None) -> Path | None:
    if raw is None or not raw.strip():
        default_path = BASE_DIR / "PERSONA.md"
        return default_path if default_path.is_file() else None
    val = raw.strip()
    if val.lower() in {"none", "off", "false"}:
        return None
    candidate = Path(val).expanduser()
    if not candidate.is_absolute():
        candidate = (BASE_DIR / candidate).resolve()
    return candidate


def load_config() -> BotConfig:
    load_dotenv()

    bot_token = (os.getenv("BOT_TOKEN") or "").strip()
    if not bot_token or "reemplaza-con-tu-token" in bot_token:
        raise SystemExit(
            "Falta BOT_TOKEN en .env. Copia .env.example a .env y pega el token de @BotFather."
        )

    raw_ids = (os.getenv("ALLOWED_USER_ID") or "").strip()
    if not raw_ids:
        raise SystemExit("Falta ALLOWED_USER_ID en .env. Obtén tu ID numérico con @userinfobot.")
    try:
        allowed_user_ids = {int(part.strip()) for part in raw_ids.split(",") if part.strip()}
    except ValueError as exc:
        raise SystemExit(f"ALLOWED_USER_ID inválido ({raw_ids!r}): debe ser numérico.") from exc
    if not allowed_user_ids:
        raise SystemExit("ALLOWED_USER_ID no contiene ningún ID válido.")

    raw_workdir = os.getenv("DEFAULT_WORKDIR") or str(Path.home())
    workdir = Path(raw_workdir).expanduser().resolve()
    if not workdir.is_dir():
        logger.warning("DEFAULT_WORKDIR no existe (%s); usando HOME (%s).", workdir, Path.home())
        workdir = Path.home().resolve()

    raw_repos_root = (os.getenv("REPOS_ROOT") or "").strip()
    repos_root = Path(raw_repos_root).expanduser().resolve() if raw_repos_root else workdir
    if not repos_root.is_dir():
        logger.warning("REPOS_ROOT no existe (%s); usando DEFAULT_WORKDIR (%s).", repos_root, workdir)
        repos_root = workdir

    node_name = get_node_name(os.getenv("NODE_NAME"))

    raw_timeout = (os.getenv("TIMEOUT_SEC") or str(DEFAULT_TIMEOUT_SEC)).strip()
    try:
        timeout_sec = max(0, int(raw_timeout))
    except ValueError as exc:
        raise SystemExit(f"TIMEOUT_SEC inválido ({raw_timeout!r}).") from exc

    agy_bin = (os.getenv("AGY_BIN") or "").strip() or None

    raw_mode = (os.getenv("AGY_DEFAULT_MODE") or "").strip().lower() or None
    if raw_mode and raw_mode not in VALID_MODES:
        raise SystemExit(
            f"AGY_DEFAULT_MODE inválido ({raw_mode!r}). Valores permitidos: {', '.join(VALID_MODES)}."
        )

    default_model = (os.getenv("AGY_DEFAULT_MODEL") or "").strip() or None
    start_yolo = _parse_bool(os.getenv("AGY_START_YOLO"), default=False)
    yolo_confirm = _parse_bool(os.getenv("YOLO_CONFIRM"), default=True)
    keep_awake = _parse_bool(os.getenv("KEEP_AWAKE"), default=True)
    raw_awake_what = (os.getenv("KEEP_AWAKE_WHAT") or "idle:sleep").strip()
    try:
        keep_awake_what = normalize_inhibit_what(raw_awake_what)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    raw_agent = os.getenv("AGY_AGENT")
    if raw_agent is None:
        agy_agent: str | None = "talos"
    else:
        cleaned_agent = raw_agent.strip()
        agy_agent = None if cleaned_agent.lower() in {"", "none", "off", "default"} else cleaned_agent

    persona_file = _resolve_persona_path(os.getenv("TALOS_PERSONA_FILE"))
    persona_enabled = _parse_bool(os.getenv("TALOS_PERSONA_ENABLED"), default=True)
    state_file = _resolve_repo_relative_path(os.getenv("STATE_FILE"), "state.json")
    history_db = _resolve_repo_relative_path(os.getenv("HISTORY_DB"), "talos.db")
    active_run_file = _resolve_repo_relative_path(os.getenv("ACTIVE_RUN_FILE"), "active_run.json")

    return BotConfig(
        bot_token=bot_token,
        allowed_user_ids=allowed_user_ids,
        default_workdir=workdir,
        repos_root=repos_root,
        node_name=node_name,
        timeout_sec=timeout_sec,
        agy_bin=agy_bin,
        default_mode=raw_mode,
        default_model=default_model,
        start_yolo=start_yolo,
        yolo_confirm=yolo_confirm,
        keep_awake=keep_awake,
        keep_awake_what=keep_awake_what,
        persona_file=persona_file,
        persona_enabled=persona_enabled,
        state_file=state_file,
        history_db=history_db,
        active_run_file=active_run_file,
        agy_agent=agy_agent,
    )


def _get_config(context: ContextTypes.DEFAULT_TYPE) -> BotConfig:
    return context.application.bot_data["config"]


def _get_state(context: ContextTypes.DEFAULT_TYPE) -> BotState:
    return context.application.bot_data["state"]


def _get_store(context: ContextTypes.DEFAULT_TYPE) -> StateStore:
    return context.application.bot_data["store"]


def _get_history(context: ContextTypes.DEFAULT_TYPE) -> ExecutionHistory:
    return context.application.bot_data["history"]


def _get_active_run_store(context: ContextTypes.DEFAULT_TYPE) -> ActiveRunStore | None:
    return context.application.bot_data.get("active_run_store")


def persist_state(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        _get_store(context).save(_get_state(context).to_persisted())
    except OSError as exc:
        logger.warning("No se pudo guardar state.json: %s", exc)


def is_authorized(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if not user:
        return False
    config = _get_config(context)
    if user.id in config.allowed_user_ids:
        return True
    logger.warning(
        "Acceso rechazado para user_id=%s username=%s",
        user.id,
        user.username or "(sin username)",
    )
    return False


async def reply_html_safe(
    message,
    html_text: str,
    plain_fallback: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
):
    """Send HTML to Telegram and fall back to plain text if Telegram rejects formatting."""
    try:
        return await message.reply_text(
            html_text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=reply_markup,
        )
    except BadRequest as exc:
        logger.warning("Telegram rechazó HTML (%s); enviando texto plano.", exc)
        fallback = (plain_fallback if plain_fallback is not None else html_text)[:4000]
        return await message.reply_text(
            fallback,
            disable_web_page_preview=True,
            reply_markup=reply_markup,
        )


def _format_run_time(iso_ts: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_ts)
        return dt.strftime("%d/%m %H:%M")
    except ValueError:
        return iso_ts[:16]


def _format_history_lines(records: list[RunRecord], title: str) -> str:
    if not records:
        return f"<b>{html.escape(title, quote=False)}</b>\n{RULE}\nSin ejecuciones registradas todavía."

    lines = [f"<b>{html.escape(title, quote=False)}</b>", RULE]
    for rec in records:
        icon = "✓" if rec.status == "SUCCESS" else ("■" if rec.status == "CANCELED" else "×")
        dur = format_duration(rec.elapsed_sec)
        when = _format_run_time(rec.created_at)
        branch = f" ({rec.git_branch})" if rec.git_branch and rec.git_branch != "sin git" else ""
        files_part = f" · {len(rec.files_modified)}Δ" if rec.files_modified else ""
        prompt_preview = " ".join(rec.prompt.split())
        if len(prompt_preview) > 58:
            prompt_preview = prompt_preview[:57].rstrip() + "…"
        lines.append(
            f"<b>#{rec.id} {icon}</b> <code>{html.escape(rec.repo_name + branch, quote=False)}</code>"
            f" · {dur}{files_part} · <i>{when}</i>\n"
            f"└ {html.escape(prompt_preview, quote=False)}"
        )
    return "\n".join(lines)


def _build_panel_card_html(
    config: BotConfig,
    state: BotState,
    git_info: GitInfo,
) -> str:
    uptime = get_uptime_short()
    short_path = format_short_path(state.current_dir)
    busy_text = f"OCUPADO ({state.active_repo_name})" if state.run_lock.locked() and state.active_repo_name else (
        "OCUPADO" if state.run_lock.locked() else "libre"
    )
    perm_text = "YOLO" if state.yolo_mode else "SAFE"
    if state.yolo_mode and state.yolo_confirm:
        perm_text = "YOLO (confirm)"
    mode_text = state.agy_mode or "default"
    model_text = state.agy_model or "default"
    timeout_text = format_duration(config.timeout_sec) if config.timeout_sec > 0 else "sin límite"
    conv_id = state.current_conversation_id()
    conv_text = conv_id[:8] if conv_id else "—"
    native_agent = config.agy_agent if (state.persona_enabled and agent_is_installed(config.agy_agent)) else None
    has_persona = bool(native_agent or load_persona_text(config.persona_file))
    if not (state.persona_enabled and has_persona):
        identity_text = "persona OFF"
    elif native_agent:
        identity_text = f"agente {native_agent}"
    else:
        identity_text = "persona ON"
    awake_text = state.power_guard.current_what or "OFF"
    power_text = read_power_status().format_short()

    body = "\n".join(
        [
            f"NODE   {config.node_name} · up {uptime}",
            f"PATH   {short_path}",
            f"GIT    {git_info.summary}",
            f"MODE   {perm_text} · {mode_text} · {busy_text}",
            f"MODEL  {model_text} · {timeout_text}",
            f"HILO   {conv_text} · {identity_text}",
            f"PWR    {awake_text} · {power_text}",
        ]
    )
    return f"<b>TALOS · PANEL</b>\n<pre>{html.escape(body, quote=False)}</pre>"


def _build_panel_main_keyboard(state: BotState) -> InlineKeyboardMarkup:
    mode_btn = f"Modo: {state.mode_badge()}"
    awake_btn = "Awake: ON" if state.power_guard.is_active else "Awake: OFF"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Proyectos", callback_data="panel:projects"),
                InlineKeyboardButton(mode_btn, callback_data="panel:modes"),
            ],
            [
                InlineKeyboardButton("Git", callback_data="panel:git"),
                InlineKeyboardButton("Historial", callback_data="panel:history:all"),
            ],
            [
                InlineKeyboardButton(awake_btn, callback_data="panel:awake"),
                InlineKeyboardButton("Nuevo hilo", callback_data="panel:new"),
            ],
            [
                InlineKeyboardButton("Actualizar", callback_data="panel:refresh"),
                InlineKeyboardButton("Cancelar", callback_data="panel:cancel"),
            ],
        ]
    )


def _build_projects_view(config: BotConfig, state: BotState) -> tuple[str, InlineKeyboardMarkup]:
    projects = list_projects(config.repos_root)[:MAX_PANEL_PROJECTS]
    rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []

    for idx, proj in enumerate(projects):
        is_current = proj == state.current_dir
        label = f"▸ {proj.name}" if is_current else proj.name
        if len(label) > 26:
            label = label[:25] + "…"
        pair.append(InlineKeyboardButton(label, callback_data=f"panel:cd:{idx}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)

    rows.append([InlineKeyboardButton("← Volver", callback_data="panel:refresh")])
    text = (
        "<b>TALOS · PROYECTOS</b>\n"
        f"{RULE}\n"
        f"Raíz: <code>{html.escape(format_short_path(config.repos_root), quote=False)}</code>\n"
        f"Activo: <code>{html.escape(state.current_dir.name, quote=False)}</code>\n"
        "Elige destino:"
    )
    return text, InlineKeyboardMarkup(rows)


def _build_modes_view(state: BotState) -> tuple[str, InlineKeyboardMarkup]:
    def _mark(active: bool, label: str) -> str:
        return f"● {label}" if active else label

    rows = [
        [
            InlineKeyboardButton(_mark(state.agy_mode == "plan", "plan"), callback_data="panel:mode:plan"),
            InlineKeyboardButton(_mark(state.agy_mode == "auto", "auto"), callback_data="panel:mode:auto"),
        ],
        [
            InlineKeyboardButton(
                _mark(state.agy_mode == "accept-edits", "accept-edits"),
                callback_data="panel:mode:accept-edits",
            ),
            InlineKeyboardButton(
                _mark(state.agy_mode is None, "default"),
                callback_data="panel:mode:default",
            ),
        ],
        [
            InlineKeyboardButton(
                f"YOLO: {'ON' if state.yolo_mode else 'OFF'}",
                callback_data="panel:toggle_yolo",
            ),
            InlineKeyboardButton(
                f"Confirm YOLO: {'ON' if state.yolo_confirm else 'OFF'}",
                callback_data="panel:toggle_confirm",
            ),
        ],
        [InlineKeyboardButton("← Volver", callback_data="panel:refresh")],
    ]
    text = (
        "<b>TALOS · MODO Y PERMISOS</b>\n"
        f"{RULE}\n"
        f"Modo CLI: <code>{html.escape(state.agy_mode or 'default', quote=False)}</code>\n"
        f"YOLO: <b>{'ON' if state.yolo_mode else 'OFF'}</b> · "
        f"Confirmación YOLO: <b>{'ON' if state.yolo_confirm else 'OFF'}</b>\n"
        "<i>plan = solo arquitectura/lectura · auto = sandbox seguro · YOLO = sin confirmación</i>"
    )
    return text, InlineKeyboardMarkup(rows)


async def _render_panel_main_from_data(bot_data: dict) -> tuple[str, InlineKeyboardMarkup]:
    config: BotConfig = bot_data["config"]
    state: BotState = bot_data["state"]
    git_info = await asyncio.to_thread(get_git_info, state.current_dir)
    return _build_panel_card_html(config, state, git_info), _build_panel_main_keyboard(state)


async def _render_panel_main(context: ContextTypes.DEFAULT_TYPE) -> tuple[str, InlineKeyboardMarkup]:
    return await _render_panel_main_from_data(context.application.bot_data)


async def _refresh_saved_panel_app(app: Application) -> None:
    """Silently keep the user's saved/pinned `/panel` message synchronized with live state."""
    state: BotState = app.bot_data["state"]
    if state.panel_chat_id is None or state.panel_message_id is None:
        return
    try:
        panel_html, markup = await _render_panel_main_from_data(app.bot_data)
        await app.bot.edit_message_text(
            chat_id=state.panel_chat_id,
            message_id=state.panel_message_id,
            text=panel_html,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        err = str(exc).lower()
        if "message is not modified" in err:
            return
        if "not found" in err or "can't be edited" in err:
            state.panel_chat_id = None
            state.panel_message_id = None
            try:
                app.bot_data["store"].save(state.to_persisted())
            except OSError:
                pass
    except TelegramError:
        pass


async def refresh_saved_panel(context: ContextTypes.DEFAULT_TYPE) -> None:
    await _refresh_saved_panel_app(context.application)


def _render_progress_card(
    frame: str,
    elapsed_sec: float,
    stream_state: StreamState,
    node_name: str,
    workdir_name: str,
    git_branch_label: str,
    mode_badge: str,
) -> str:
    elapsed_str = format_duration(elapsed_sec)
    stats = [f"<code>{elapsed_str}</code>"]
    if stream_state.step_count > 0:
        stats.append(f"paso <b>{stream_state.step_count}</b>")
    if stream_state.tool_calls_count > 0:
        stats.append(f"<b>{stream_state.tool_calls_count}</b> ops")
    if stream_state.model:
        stats.append(f"<i>{html.escape(stream_state.model, quote=False)}</i>")

    branch_part = f" ({git_branch_label})" if git_branch_label and git_branch_label != "sin git" else ""
    lines = [
        f"{frame} <b>TALOS</b> · <code>{html.escape(node_name, quote=False)}</code> · "
        f"<code>{html.escape(workdir_name + branch_part, quote=False)}</code>  [<b>{html.escape(mode_badge, quote=False)}</b>]",
        " · ".join(stats),
        RULE,
        f"<code>{html.escape(stream_state.current_activity or 'trabajando', quote=False)}</code>",
    ]

    if stream_state.recent_actions:
        for action in stream_state.recent_actions:
            lines.append(f"│ {html.escape(action, quote=False)}")

    return "\n".join(lines)


async def animate_wait(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    status_msg,
    stop_event: asyncio.Event,
    stream_state: StreamState,
    node_name: str,
    workdir_name: str,
    git_branch_label: str,
    mode_badge: str,
    on_tick=None,
) -> None:
    """Animate progress card while staying comfortably under Telegram edit limits."""
    start = time.monotonic()
    frame_idx = 0
    last_text = ""

    while not stop_event.is_set():
        elapsed = time.monotonic() - start
        frame = FRAMES[frame_idx % len(FRAMES)]
        text = _render_progress_card(
            frame, elapsed, stream_state, node_name, workdir_name, git_branch_label, mode_badge
        )

        if on_tick is not None:
            try:
                on_tick()
            except Exception:
                pass

        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except TelegramError:
            pass

        if text != last_text:
            try:
                await status_msg.edit_text(text, parse_mode=ParseMode.HTML)
                last_text = text
            except RetryAfter as exc:
                await asyncio.sleep(float(exc.retry_after) + 0.5)
            except TelegramError:
                pass

        frame_idx += 1
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=SPINNER_INTERVAL_SEC)
        except asyncio.TimeoutError:
            pass


def _build_status_header(
    result: AgyResult,
    mode_badge: str,
    workdir_name: str = "",
    node_name: str = "",
    git_summary: str = "",
) -> str:
    elapsed_str = format_duration(result.elapsed_sec)
    if result.ok:
        prefix = "✓"
        state_str = elapsed_str
    elif result.status == "CANCELED":
        prefix = "■"
        state_str = f"CANCELADO · {elapsed_str}"
    elif result.status == "TIMEOUT":
        prefix = "×"
        state_str = f"TIMEOUT · {elapsed_str}"
    else:
        prefix = "×"
        state_str = f"{result.status} (exit {result.returncode}) · {elapsed_str}"

    target_parts: list[str] = []
    if node_name:
        target_parts.append(node_name)
    if workdir_name:
        target_parts.append(workdir_name)
    target_str = " · ".join(target_parts)
    target_html = f"<code>{html.escape(target_str, quote=False)}</code> · " if target_str else ""

    meta = [mode_badge]
    if git_summary and git_summary != "sin git":
        meta.append(git_summary)
    if result.step_count > 0:
        meta.append(f"{result.step_count} pasos")
    if result.tool_calls_count > 0:
        meta.append(f"{result.tool_calls_count} ops")
    elif result.tools_used:
        meta.append(f"{len(result.tools_used)} tools")
    if result.conversation_id:
        meta.append(result.conversation_id[:8])
    if result.usage and isinstance(result.usage.get("total_tokens"), int):
        total = result.usage["total_tokens"]
        if total > 0:
            meta.append(f"{total:,} tok")

    lines = [
        f"<b>{prefix}</b> {target_html}<b>{html.escape(state_str, quote=False)}</b>",
        " · ".join(f"<code>{html.escape(item, quote=False)}</code>" for item in meta),
    ]

    if result.files_modified:
        shown = result.files_modified[:6]
        extra = f" (+{len(result.files_modified) - 6})" if len(result.files_modified) > 6 else ""
        files_str = ", ".join(shown) + extra
        lines.append(f"Δ <code>{html.escape(files_str, quote=False)}</code>")

    if result.commands_run:
        lines.append(f"▸ cmds: <code>{len(result.commands_run)}</code>")

    return "\n".join(lines)


async def _send_result_output(message, result: AgyResult) -> None:
    """High-signal delivery: crisp message in chat; anything long goes to an attachment."""
    full_output = result.combined_output()
    rendered_html = format_telegram_html(full_output)

    if len(rendered_html) <= MAX_TELEGRAM_HTML_LEN:
        await reply_html_safe(message, rendered_html, plain_fallback=full_output)
        return

    log_file = io.BytesIO(full_output.encode("utf-8"))
    log_file.name = "talos_output.txt"
    await message.reply_document(
        document=log_file,
        caption=f"Salida completa adjunta ({len(full_output):,} chars).",
    )

    chunks = split_markdown_chunks(full_output, max_chars=EXCERPT_RAW_LEN)
    excerpt_raw = chunks[-1] if chunks else full_output[-EXCERPT_RAW_LEN:]
    excerpt_html = format_telegram_html(excerpt_raw)
    prefix = "<b>Cierre / resumen</b>\n"
    if len(prefix) + len(excerpt_html) <= MAX_TELEGRAM_HTML_LEN:
        await reply_html_safe(message, prefix + excerpt_html, plain_fallback=excerpt_raw)
    else:
        await reply_html_safe(
            message,
            prefix + html.escape(excerpt_raw[: MAX_TELEGRAM_HTML_LEN - len(prefix)], quote=False),
            plain_fallback=excerpt_raw,
        )


def _prune_pending_prompts(state: BotState) -> None:
    now = time.monotonic()
    expired = [k for k, v in state.pending_prompts.items() if now - v.created_at > PENDING_YOLO_TTL_SEC]
    for k in expired:
        state.pending_prompts.pop(k, None)


async def request_or_execute_prompt(
    message,
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    prompt: str,
    *,
    resume: bool = False,
) -> None:
    """Gate YOLO prompts behind a 1-tap confirmation button when `yolo_confirm` is ON."""
    config = _get_config(context)
    state = _get_state(context)

    if state.run_lock.locked():
        await message.reply_text("Hay una tarea activa. Espera o lanza /cancel.")
        return

    if state.yolo_mode and state.yolo_confirm:
        _prune_pending_prompts(state)
        token = secrets.token_hex(4)
        workdir = state.current_dir
        git_info = await asyncio.to_thread(get_git_info, workdir)
        conv_id = state.current_conversation_id() if resume else None
        hilo_str = f"continuar {conv_id[:8]}" if (resume and conv_id) else ("continuar último" if resume else "nuevo")
        state.pending_prompts[token] = PendingPrompt(
            prompt=prompt,
            resume=resume,
            expected_dir=workdir,
            created_at=time.monotonic(),
        )

        preview = " ".join(prompt.split())
        if len(preview) > 220:
            preview = preview[:219].rstrip() + "…"

        card = (
            "<b>CONFIRMAR · YOLO</b>\n"
            f"<pre>NODE  {html.escape(config.node_name, quote=False)}\n"
            f"PATH  {html.escape(format_short_path(workdir), quote=False)}\n"
            f"GIT   {html.escape(git_info.summary, quote=False)}\n"
            f"HILO  {html.escape(hilo_str, quote=False)}</pre>\n"
            f"<code>{html.escape(preview, quote=False)}</code>"
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"▸ Ejecutar en {workdir.name}",
                        callback_data=f"yolo:run:{token}",
                    ),
                    InlineKeyboardButton("× Cancelar", callback_data=f"yolo:cancel:{token}"),
                ]
            ]
        )
        await reply_html_safe(message, card, reply_markup=markup)
        return

    await execute_agy_prompt(message, chat_id, context, prompt, resume=resume)


async def execute_agy_prompt(
    message,
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    prompt: str,
    *,
    resume: bool = False,
) -> None:
    config = _get_config(context)
    state = _get_state(context)

    if state.run_lock.locked():
        await message.reply_text("Hay una tarea activa. Espera o lanza /cancel.")
        return

    try:
        executable = resolve_agy_binary(config.agy_bin)
    except FileNotFoundError as exc:
        await message.reply_text(f"× {exc}")
        return

    workdir = state.current_dir
    conv_id = state.current_conversation_id() if resume else None
    mode_badge = state.mode_badge()
    git_before = await asyncio.to_thread(get_git_info, workdir)
    branch_label = git_before.branch if git_before.is_repo else "sin git"

    native_agent = config.agy_agent if (state.persona_enabled and agent_is_installed(config.agy_agent)) else None
    use_prompt_persona = (not resume) and state.persona_enabled and (native_agent is None)
    persona_text = load_persona_text(config.persona_file) if use_prompt_persona else None
    effective_prompt = build_anchored_prompt(
        prompt,
        node_name=config.node_name,
        cwd=workdir,
        git_summary=git_before.summary,
        persona_text=persona_text,
        include_persona=use_prompt_persona,
    )

    cmd = build_agy_cmd(
        executable,
        effective_prompt,
        yolo_mode=state.yolo_mode,
        mode=state.agy_mode,
        model=state.agy_model,
        agent=native_agent,
        resume=resume,
        conversation_id=conv_id,
        timeout_sec=config.timeout_sec,
    )

    logger.info(
        "Iniciando tarea | node=%s | repo=%s | git=%s | agent=%s | resume=%s | mode=%s | timeout=%ss",
        config.node_name,
        workdir.name,
        git_before.summary,
        native_agent or "default",
        resume,
        mode_badge,
        config.timeout_sec,
    )

    async with state.run_lock:
        state.active_repo_name = workdir.name
        stream_state = StreamState(current_activity="conectando con agy")
        cancel_event = asyncio.Event()
        state.active_cancel_event = cancel_event
        active_store = _get_active_run_store(context)
        started_iso = datetime.now().astimezone().isoformat(timespec="seconds")

        def _sync_active_run() -> None:
            proc = state.active_proc
            if active_store is None or proc is None or proc.returncode is not None:
                return
            active_store.write(
                ActiveRun(
                    pid=proc.pid,
                    node_name=config.node_name,
                    cwd=str(workdir),
                    repo_name=workdir.name,
                    git_branch=branch_label,
                    mode=mode_badge,
                    model=stream_state.model or state.agy_model,
                    prompt=prompt[:500],
                    started_at=started_iso,
                    conversation_id=stream_state.conversation_id or conv_id,
                    step_count=stream_state.step_count,
                    tool_calls_count=stream_state.tool_calls_count,
                    current_activity=stream_state.current_activity,
                    recent_actions=list(stream_state.recent_actions),
                    files_modified=list(stream_state.files_modified),
                )
            )

        status_msg = await message.reply_text(
            _render_progress_card(
                "⠋", 0, stream_state, config.node_name, workdir.name, branch_label, mode_badge
            ),
            parse_mode=ParseMode.HTML,
        )
        asyncio.create_task(refresh_saved_panel(context))

        stop_event = asyncio.Event()
        spinner_task = asyncio.create_task(
            animate_wait(
                context,
                chat_id,
                status_msg,
                stop_event,
                stream_state,
                config.node_name,
                workdir.name,
                branch_label,
                mode_badge,
                on_tick=_sync_active_run,
            )
        )

        def _on_proc_start(proc: asyncio.subprocess.Process) -> None:
            state.active_proc = proc
            _sync_active_run()

        try:
            result = await run_agy(
                cmd,
                workdir,
                timeout_sec=config.timeout_sec,
                state=stream_state,
                on_process_start=_on_proc_start,
                cancel_event=cancel_event,
            )
        finally:
            stop_event.set()
            await spinner_task
            state.active_proc = None
            state.active_cancel_event = None
            state.active_repo_name = None
            if active_store is not None:
                active_store.clear()

        if result.conversation_id:
            state.set_conversation_id(workdir, result.conversation_id)
            persist_state(context)

        git_after = await asyncio.to_thread(get_git_info, workdir)
        total_tokens = (
            result.usage.get("total_tokens")
            if isinstance(result.usage, dict) and isinstance(result.usage.get("total_tokens"), int)
            else None
        )
        try:
            await asyncio.to_thread(
                _get_history(context).record_run,
                node_name=config.node_name,
                cwd=workdir,
                git_branch=git_after.branch if git_after.is_repo else "sin git",
                mode=mode_badge,
                model=result.model or state.agy_model,
                resume=resume,
                prompt=prompt,
                status=result.status,
                returncode=result.returncode,
                elapsed_sec=result.elapsed_sec,
                step_count=result.step_count,
                tool_calls_count=result.tool_calls_count,
                files_modified=result.files_modified,
                commands_count=len(result.commands_run),
                total_tokens=total_tokens,
                conversation_id=result.conversation_id,
                output_excerpt=result.combined_output()[:1000],
            )
        except Exception as exc:
            logger.warning("No se pudo registrar ejecución en talos.db: %s", exc)

        logger.info(
            "Tarea finalizada | repo=%s | status=%s | elapsed=%s | steps=%d | ops=%d | files=%d",
            workdir.name,
            result.status,
            format_duration(result.elapsed_sec),
            result.step_count,
            result.tool_calls_count,
            len(result.files_modified),
        )

        header_html = _build_status_header(
            result,
            mode_badge,
            workdir.name,
            node_name=config.node_name,
            git_summary=git_after.summary,
        )
        try:
            await status_msg.edit_text(header_html, parse_mode=ParseMode.HTML)
        except TelegramError:
            pass

        await _send_result_output(message, result)

    await refresh_saved_panel(context)


# ---------------------------------------------------------------------------
# Slash commands
# ---------------------------------------------------------------------------


async def cmd_open(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show exact local Warp commands to step into the active/latest session."""
    if not is_authorized(update, context) or not update.message:
        return
    state = _get_state(context)
    workdir = state.current_dir
    conv_id = state.current_conversation_id()

    lines = [
        "<b>TALOS · ABRIR EN WARP</b>",
        RULE,
        f"Repo: <code>{html.escape(format_short_path(workdir), quote=False)}</code>",
    ]
    if state.run_lock.locked():
        lines.append("Tarea activa ahora mismo → en Warp ejecuta:")
        lines.append("<pre>talos watch</pre>")
    lines.append("Abrir esta sesión interactiva en Warp (y ver /diff o /rewind):")
    if conv_id:
        lines.append(
            f"<pre>talos\n\n# o manualmente:\ncd {html.escape(str(workdir), quote=False)}\nagy --conversation {html.escape(conv_id, quote=False)}</pre>"
        )
    else:
        lines.append(
            f"<pre>talos\n\n# o manualmente:\ncd {html.escape(str(workdir), quote=False)}\nagy</pre>"
        )
    lines.append("Ver solo el diff de Git en Warp: <code>talos diff</code>")
    await reply_html_safe(update.message, "\n".join(lines))


async def cmd_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message or not update.effective_chat:
        return
    state = _get_state(context)
    panel_html, markup = await _render_panel_main(context)
    sent = await reply_html_safe(update.message, panel_html, reply_markup=markup)
    if sent is not None:
        state.panel_chat_id = update.effective_chat.id
        state.panel_message_id = sent.message_id
        persist_state(context)
        if context.args and context.args[0].strip().lower() == "pin":
            try:
                await context.bot.pin_chat_message(
                    chat_id=update.effective_chat.id,
                    message_id=sent.message_id,
                    disable_notification=True,
                )
            except TelegramError as exc:
                logger.warning("No se pudo fijar el panel: %s", exc)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    config = _get_config(context)
    timeout_label = format_duration(config.timeout_sec) if config.timeout_sec > 0 else "sin límite"
    text = (
        "<b>TALOS · COMANDOS</b>\n"
        f"{RULE}\n"
        "Texto libre → nueva orden a <code>agy</code> anclada al repo actual.\n\n"
        "<b>Control y visibilidad</b>\n"
        "• /panel <code>[pin]</code> — panel interactivo (proyectos, modo, git, historial)\n"
        "• /pwd — estado actual completo\n"
        "• /git — <code>git status</code> + <code>diff --stat</code> (0 tokens)\n"
        "• /history <code>[repo|N]</code> — historial SQLite de ejecuciones\n\n"
        "<b>Navegación y contexto</b>\n"
        "• /cd <code>&lt;ruta&gt;</code> — cambiar directorio (bloqueado si hay tarea activa)\n"
        "• /ls <code>[ruta]</code> — listar contenido\n"
        "• /c <code>&lt;orden&gt;</code> — continuar hilo del repo actual\n"
        "• /new — descartar hilo actual\n\n"
        "<b>Permisos, modelo y energía</b>\n"
        "• /yolo — alternar <code>--dangerously-skip-permissions</code>\n"
        "• /confirm <code>[on|off]</code> — confirmar con botón antes de YOLO\n"
        "• /mode <code>[default|auto|accept-edits|plan]</code>\n"
        "• /model <code>[slug|default]</code> · /models\n"
        "• /awake <code>[on|lid|off]</code> — anti-reposo y batería\n"
        "• /persona <code>[on|off]</code> — contrato de trato en <code>PERSONA.md</code>\n"
        "• /cancel — abortar tarea activa\n\n"
        f"<i>Nodo: {html.escape(config.node_name, quote=False)} · Timeout: {html.escape(timeout_label, quote=False)}</i>"
    )
    await reply_html_safe(update.message, text)


async def cmd_pwd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    config = _get_config(context)
    state = _get_state(context)
    git_info = await asyncio.to_thread(get_git_info, state.current_dir)
    text = _build_panel_card_html(config, state, git_info)
    await reply_html_safe(update.message, text)


async def cmd_git(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    state = _get_state(context)
    report = await asyncio.to_thread(get_git_report, state.current_dir)
    header = f"<b>GIT ·</b> <code>{html.escape(state.current_dir.name, quote=False)}</code>"
    await reply_html_safe(
        update.message,
        f"{header}\n<pre>{html.escape(report[:3400], quote=False)}</pre>",
        plain_fallback=report[:3800],
    )


async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    state = _get_state(context)
    history = _get_history(context)
    limit = 8
    filter_cwd: Path | None = None

    if context.args:
        arg = context.args[0].strip().lower()
        if arg in {"repo", "here", "local"}:
            filter_cwd = state.current_dir
            if len(context.args) > 1 and context.args[1].isdigit():
                limit = int(context.args[1])
        elif arg.isdigit():
            limit = int(arg)

    records = await asyncio.to_thread(history.recent_runs, limit, filter_cwd)
    title = (
        f"HISTORIAL · {state.current_dir.name}"
        if filter_cwd is not None
        else "HISTORIAL · RECIENTE"
    )
    await reply_html_safe(update.message, _format_history_lines(records, title))


async def cmd_cd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    state = _get_state(context)
    if state.run_lock.locked():
        await update.message.reply_text(
            "Hay una tarea activa. Espera o lanza /cancel antes de cambiar de carpeta."
        )
        return
    if not context.args:
        await reply_html_safe(update.message, "Uso: <code>/cd /ruta/al/repo</code>")
        return

    target = resolve_target_dir(state.current_dir, " ".join(context.args))
    if not target.is_dir():
        await reply_html_safe(
            update.message,
            f"× No existe: <code>{html.escape(str(target), quote=False)}</code>",
        )
        return

    state.current_dir = target
    persist_state(context)
    git_info = await asyncio.to_thread(get_git_info, target)
    conv_id = state.current_conversation_id()
    extra = f" · hilo <code>{conv_id[:8]}</code>" if conv_id else ""
    await reply_html_safe(
        update.message,
        f"▸ <code>{html.escape(format_short_path(target), quote=False)}</code>\n"
        f"git <code>{html.escape(git_info.summary, quote=False)}</code>{extra}",
    )
    await refresh_saved_panel(context)


async def cmd_ls(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    state = _get_state(context)
    target = (
        resolve_target_dir(state.current_dir, " ".join(context.args))
        if context.args
        else state.current_dir
    )
    if not target.is_dir():
        await reply_html_safe(
            update.message,
            f"× No existe: <code>{html.escape(str(target), quote=False)}</code>",
        )
        return

    try:
        entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except PermissionError:
        await update.message.reply_text("× Sin permisos de lectura en ese directorio.")
        return

    lines = [f"{p.name}/" if p.is_dir() else p.name for p in entries[:80]]
    if len(entries) > 80:
        lines.append(f"... (+{len(entries) - 80})")
    body = "\n".join(lines) or "(vacío)"
    await reply_html_safe(
        update.message,
        f"<code>{html.escape(format_short_path(target), quote=False)}</code>\n"
        f"<pre>{html.escape(body, quote=False)}</pre>",
        plain_fallback=f"{target}\n{body}",
    )


async def cmd_yolo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    state = _get_state(context)
    state.yolo_mode = not state.yolo_mode
    persist_state(context)
    if state.yolo_mode:
        confirm_note = (
            " Pedirá confirmación con botón antes de ejecutar."
            if state.yolo_confirm
            else " Sin confirmación previa (/confirm on para activarla)."
        )
        msg = f"<b>YOLO ON</b> (<code>--dangerously-skip-permissions</code>).{confirm_note}"
    else:
        msg = "<b>SAFE</b>. <code>--dangerously-skip-permissions</code> desactivado."
    await reply_html_safe(update.message, msg)
    await refresh_saved_panel(context)


async def cmd_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    state = _get_state(context)
    if not context.args:
        await reply_html_safe(
            update.message,
            f"Confirmación YOLO: <b>{'ON' if state.yolo_confirm else 'OFF'}</b>\n"
            "Uso: <code>/confirm on</code> · <code>/confirm off</code>",
        )
        return

    arg = context.args[0].strip().lower()
    if arg in {"on", "1", "true"}:
        state.yolo_confirm = True
    elif arg in {"off", "0", "false"}:
        state.yolo_confirm = False
    else:
        await reply_html_safe(update.message, "Uso: <code>/confirm on</code> · <code>/confirm off</code>")
        return

    persist_state(context)
    await reply_html_safe(
        update.message,
        f"Confirmación YOLO: <b>{'ON' if state.yolo_confirm else 'OFF'}</b>.",
    )
    await refresh_saved_panel(context)


async def cmd_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    state = _get_state(context)
    if not context.args:
        current = state.agy_mode or "default"
        await reply_html_safe(
            update.message,
            f"Modo: <code>{html.escape(current, quote=False)}</code>\n"
            "Opciones: <code>default</code> · <code>auto</code> · <code>accept-edits</code> · <code>plan</code>",
        )
        return

    chosen = context.args[0].strip().lower()
    if chosen in {"default", "reset", "none"}:
        state.agy_mode = None
        persist_state(context)
        await reply_html_safe(update.message, "Modo: <code>default</code> (settings.json).")
        await refresh_saved_panel(context)
        return

    if chosen not in VALID_MODES:
        await reply_html_safe(
            update.message,
            f"× Modo inválido: <code>{html.escape(chosen, quote=False)}</code>.\n"
            f"Opciones: <code>default</code>, {', '.join(f'<code>{m}</code>' for m in VALID_MODES)}",
        )
        return

    state.agy_mode = chosen
    persist_state(context)
    await reply_html_safe(update.message, f"Modo: <code>{html.escape(chosen, quote=False)}</code>.")
    await refresh_saved_panel(context)


async def cmd_model(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    state = _get_state(context)
    if not context.args:
        current = state.agy_model or "default"
        await reply_html_safe(
            update.message,
            f"Modelo: <code>{html.escape(current, quote=False)}</code>\n"
            "Uso: <code>/model &lt;slug&gt;</code> · <code>/model default</code> · /models",
        )
        return

    chosen = " ".join(context.args).strip()
    if chosen.lower() in {"default", "reset", "none"}:
        state.agy_model = None
        persist_state(context)
        await reply_html_safe(update.message, "Modelo: <code>default</code>.")
        await refresh_saved_panel(context)
        return

    state.agy_model = chosen
    persist_state(context)
    await reply_html_safe(update.message, f"Modelo: <code>{html.escape(chosen, quote=False)}</code>.")
    await refresh_saved_panel(context)


async def cmd_models(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    config = _get_config(context)
    try:
        executable = resolve_agy_binary(config.agy_bin)
    except FileNotFoundError as exc:
        await update.message.reply_text(f"× {exc}")
        return

    try:
        proc = await asyncio.create_subprocess_exec(
            executable,
            "models",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        text = clean_console_text(out_bytes.decode("utf-8", errors="replace")).strip()
    except Exception as exc:
        await update.message.reply_text(f"× Error listando modelos: {exc}")
        return

    await reply_html_safe(
        update.message,
        f"<b>MODELOS</b>\n<pre>{html.escape(text[:3500], quote=False)}</pre>",
        plain_fallback=text[:3800],
    )


async def cmd_persona(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    config = _get_config(context)
    state = _get_state(context)
    has_native = agent_is_installed(config.agy_agent)
    has_text = bool(load_persona_text(config.persona_file))
    source_label = (
        f"--agent {config.agy_agent}"
        if has_native and config.agy_agent
        else (config.persona_file.name if config.persona_file else "(sin perfil)")
    )

    if not context.args:
        status = "ON" if (state.persona_enabled and (has_native or has_text)) else "OFF"
        await reply_html_safe(
            update.message,
            f"Identidad: <b>{status}</b> (<code>{html.escape(source_label, quote=False)}</code>)\n"
            "Uso: <code>/persona on</code> · <code>/persona off</code>",
        )
        return

    arg = context.args[0].strip().lower()
    if arg in {"on", "1", "true"}:
        if not (has_native or has_text):
            await reply_html_safe(
                update.message,
                f"× No hay agente ni archivo de perfil disponible (<code>{html.escape(source_label, quote=False)}</code>).",
            )
            return
        state.persona_enabled = True
        persist_state(context)
        await reply_html_safe(
            update.message,
            f"Identidad <b>ON</b> (<code>{html.escape(source_label, quote=False)}</code>).",
        )
        await refresh_saved_panel(context)
        return

    if arg in {"off", "0", "false"}:
        state.persona_enabled = False
        persist_state(context)
        await reply_html_safe(update.message, "Identidad <b>OFF</b> (usará el agente por defecto de agy).")
        await refresh_saved_panel(context)
        return

    await reply_html_safe(update.message, "Uso: <code>/persona on</code> · <code>/persona off</code>")


async def cmd_continue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message or not update.effective_chat:
        return
    if not context.args:
        await reply_html_safe(update.message, "Uso: <code>/c &lt;orden&gt;</code>")
        return
    await request_or_execute_prompt(
        update.message,
        update.effective_chat.id,
        context,
        " ".join(context.args),
        resume=True,
    )


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    state = _get_state(context)
    removed = state.clear_conversation_id(state.current_dir)
    if removed:
        persist_state(context)
        await reply_html_safe(
            update.message,
            f"Hilo <code>{removed[:8]}</code> descartado para <code>{html.escape(state.current_dir.name, quote=False)}</code>.",
        )
        await refresh_saved_panel(context)
    else:
        await update.message.reply_text("No hay hilo abierto en esta carpeta.")


async def cmd_awake(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    state = _get_state(context)
    power_label = read_power_status().format_short()

    if not context.args:
        what = state.power_guard.current_what
        status_line = f"<b>ON</b> (<code>{html.escape(what, quote=False)}</code>)" if what else "<b>OFF</b>"
        await reply_html_safe(
            update.message,
            f"Anti-reposo: {status_line}\n"
            f"Energía: {html.escape(power_label, quote=False)}\n"
            "Uso: <code>/awake on</code> · <code>/awake lid</code> · <code>/awake off</code>",
        )
        return

    arg = context.args[0].strip().lower()
    if arg in {"off", "0", "false", "stop"}:
        was_active = await asyncio.to_thread(state.power_guard.disable)
        msg = (
            "Anti-reposo <b>OFF</b>. El portátil vuelve a suspenderse normal."
            if was_active
            else "Anti-reposo ya estaba <b>OFF</b>."
        )
        await reply_html_safe(update.message, f"{msg}\n{html.escape(power_label, quote=False)}")
        await refresh_saved_panel(context)
        return

    target_what = AWAKE_PRESETS.get(arg, arg)
    ok, detail = await asyncio.to_thread(state.power_guard.enable, target_what)
    if not ok:
        await reply_html_safe(
            update.message,
            f"× {html.escape(detail, quote=False)}\n"
            "Uso: <code>/awake on</code> · <code>/awake lid</code> · <code>/awake off</code>",
        )
        return

    if "handle-lid-switch" in (state.power_guard.current_what or ""):
        note = "Ignora cierre de tapa — deja el equipo ventilado."
    else:
        note = "Puedes bloquear pantalla; el equipo no entrará en suspensión."

    await reply_html_safe(
        update.message,
        f"<b>{html.escape(detail, quote=False)}</b>\n{note}\n{html.escape(power_label, quote=False)}",
    )
    await refresh_saved_panel(context)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message:
        return
    state = _get_state(context)
    proc = state.active_proc
    if proc and proc.returncode is None:
        if state.active_cancel_event is not None:
            state.active_cancel_event.set()
        await update.message.reply_text("■ Señal de corte enviada.")
        await terminate_process(proc)
    else:
        await update.message.reply_text("Nada en ejecución.")


async def handle_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update, context) or not update.message or not update.effective_chat or not update.message.text:
        return
    prompt = update.message.text.strip()
    if not prompt:
        return
    await request_or_execute_prompt(
        update.message,
        update.effective_chat.id,
        context,
        prompt,
        resume=False,
    )


# ---------------------------------------------------------------------------
# Inline keyboard callback handler (`/panel` & YOLO confirmation)
# ---------------------------------------------------------------------------


async def _edit_query_html(query, html_text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await query.edit_message_text(
            html_text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.warning("Error editando panel (%s)", exc)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not is_authorized(update, context):
        await query.answer("No autorizado.", show_alert=True)
        return

    data = (query.data or "").strip()
    config = _get_config(context)
    state = _get_state(context)

    # --- YOLO confirmation callbacks ---
    if data.startswith("yolo:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            await query.answer("Acción inválida.")
            return
        action, token = parts[1], parts[2]
        _prune_pending_prompts(state)
        pending = state.pending_prompts.pop(token, None)
        if pending is None:
            await query.answer("Confirmación expirada o ya usada.", show_alert=True)
            await _edit_query_html(query, "<i>Confirmación expirada.</i>")
            return

        if action == "cancel":
            await query.answer("Descartado.")
            await _edit_query_html(query, "■ Orden descartada.")
            return

        if action == "run":
            if state.run_lock.locked():
                await query.answer("Hay otra tarea activa.", show_alert=True)
                await _edit_query_html(query, "× No lanzada: hay otra tarea activa.")
                return
            if pending.expected_dir != state.current_dir:
                await query.answer("El repo cambió después de pedir confirmación.", show_alert=True)
                await _edit_query_html(
                    query,
                    f"× Abortado: la carpeta cambió de <code>{html.escape(pending.expected_dir.name, quote=False)}</code> "
                    f"a <code>{html.escape(state.current_dir.name, quote=False)}</code>.",
                )
                return

            await query.answer(f"Ejecutando en {pending.expected_dir.name}")
            await _edit_query_html(
                query,
                f"▸ Confirmado en <code>{html.escape(pending.expected_dir.name, quote=False)}</code>.",
            )
            if query.message and update.effective_chat:
                await execute_agy_prompt(
                    query.message,
                    update.effective_chat.id,
                    context,
                    pending.prompt,
                    resume=pending.resume,
                )
            return

    # --- Control panel callbacks ---
    if query.message and update.effective_chat:
        if (
            state.panel_chat_id != update.effective_chat.id
            or state.panel_message_id != query.message.message_id
        ):
            state.panel_chat_id = update.effective_chat.id
            state.panel_message_id = query.message.message_id
            persist_state(context)

    if data == "panel:refresh":
        await query.answer("Actualizado")
        panel_html, markup = await _render_panel_main(context)
        await _edit_query_html(query, panel_html, markup)
        return

    if data == "panel:projects":
        await query.answer()
        text, markup = _build_projects_view(config, state)
        await _edit_query_html(query, text, markup)
        return

    if data.startswith("panel:cd:"):
        if state.run_lock.locked():
            await query.answer("Hay una tarea activa. Espera o cancela primero.", show_alert=True)
            return
        raw_idx = data.split(":", 2)[2]
        projects = list_projects(config.repos_root)[:MAX_PANEL_PROJECTS]
        if not raw_idx.isdigit() or int(raw_idx) >= len(projects):
            await query.answer("Proyecto no disponible.", show_alert=True)
            panel_html, markup = await _render_panel_main(context)
            await _edit_query_html(query, panel_html, markup)
            return
        chosen = projects[int(raw_idx)]
        state.current_dir = chosen
        persist_state(context)
        await query.answer(f"Repo: {chosen.name}")
        panel_html, markup = await _render_panel_main(context)
        await _edit_query_html(query, panel_html, markup)
        return

    if data == "panel:modes":
        await query.answer()
        text, markup = _build_modes_view(state)
        await _edit_query_html(query, text, markup)
        return

    if data.startswith("panel:mode:"):
        chosen = data.split(":", 2)[2]
        if chosen == "default":
            state.agy_mode = None
        elif chosen in VALID_MODES:
            state.agy_mode = chosen
        else:
            await query.answer("Modo inválido.")
            return
        persist_state(context)
        await query.answer(f"Modo: {chosen}")
        text, markup = _build_modes_view(state)
        await _edit_query_html(query, text, markup)
        return

    if data == "panel:toggle_yolo":
        state.yolo_mode = not state.yolo_mode
        persist_state(context)
        await query.answer(f"YOLO {'ON' if state.yolo_mode else 'OFF'}")
        text, markup = _build_modes_view(state)
        await _edit_query_html(query, text, markup)
        return

    if data == "panel:toggle_confirm":
        state.yolo_confirm = not state.yolo_confirm
        persist_state(context)
        await query.answer(f"Confirmación YOLO {'ON' if state.yolo_confirm else 'OFF'}")
        text, markup = _build_modes_view(state)
        await _edit_query_html(query, text, markup)
        return

    if data == "panel:git":
        await query.answer()
        report = await asyncio.to_thread(get_git_report, state.current_dir)
        text = (
            f"<b>TALOS · GIT ({html.escape(state.current_dir.name, quote=False)})</b>\n"
            f"<pre>{html.escape(report[:3200], quote=False)}</pre>"
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Actualizar", callback_data="panel:git"),
                    InlineKeyboardButton("← Volver", callback_data="panel:refresh"),
                ]
            ]
        )
        await _edit_query_html(query, text, markup)
        return

    if data in {"panel:history:all", "panel:history:repo"}:
        await query.answer()
        repo_only = data.endswith(":repo")
        filter_cwd = state.current_dir if repo_only else None
        records = await asyncio.to_thread(_get_history(context).recent_runs, 8, filter_cwd)
        title = f"TALOS · HISTORIAL ({state.current_dir.name})" if repo_only else "TALOS · HISTORIAL"
        text = _format_history_lines(records, title)
        toggle_btn = (
            InlineKeyboardButton("Ver todos", callback_data="panel:history:all")
            if repo_only
            else InlineKeyboardButton("Solo este repo", callback_data="panel:history:repo")
        )
        markup = InlineKeyboardMarkup(
            [[toggle_btn, InlineKeyboardButton("← Volver", callback_data="panel:refresh")]]
        )
        await _edit_query_html(query, text, markup)
        return

    if data == "panel:awake":
        if state.power_guard.is_active:
            await asyncio.to_thread(state.power_guard.disable)
            await query.answer("Anti-reposo OFF")
        else:
            ok, detail = await asyncio.to_thread(state.power_guard.enable, config.keep_awake_what)
            await query.answer("Anti-reposo ON" if ok else detail, show_alert=not ok)
        panel_html, markup = await _render_panel_main(context)
        await _edit_query_html(query, panel_html, markup)
        return

    if data == "panel:new":
        removed = state.clear_conversation_id(state.current_dir)
        if removed:
            persist_state(context)
            await query.answer(f"Hilo {removed[:8]} descartado")
        else:
            await query.answer("No había hilo abierto")
        panel_html, markup = await _render_panel_main(context)
        await _edit_query_html(query, panel_html, markup)
        return

    if data == "panel:cancel":
        proc = state.active_proc
        if proc and proc.returncode is None:
            if state.active_cancel_event is not None:
                state.active_cancel_event.set()
            await query.answer("Señal de corte enviada")
            await terminate_process(proc)
        else:
            await query.answer("Nada en ejecución")
        panel_html, markup = await _render_panel_main(context)
        await _edit_query_html(query, panel_html, markup)
        return

    await query.answer()


# ---------------------------------------------------------------------------
# App lifecycle
# ---------------------------------------------------------------------------


async def post_init(app: Application) -> None:
    config: BotConfig = app.bot_data["config"]
    state: BotState = app.bot_data["state"]

    if config.keep_awake:
        ok, detail = await asyncio.to_thread(state.power_guard.enable, config.keep_awake_what)
        if ok:
            logger.info("PowerGuard activo: %s", detail)
        else:
            logger.warning("No se pudo activar PowerGuard al inicio: %s", detail)

    await app.bot.set_my_commands(
        [
            BotCommand("panel", "Panel de control interactivo (/panel pin para fijar)"),
            BotCommand("pwd", "Estado actual: nodo, repo, git, energía"),
            BotCommand("git", "git status + diff --stat instantáneo (0 tokens)"),
            BotCommand("open", "Comando para abrir esta sesión en Warp"),
            BotCommand("history", "Historial reciente de ejecuciones"),
            BotCommand("cd", "Cambiar directorio de trabajo"),
            BotCommand("ls", "Listar contenido"),
            BotCommand("c", "Continuar hilo del repo actual"),
            BotCommand("new", "Descartar hilo actual"),
            BotCommand("yolo", "Alternar auto-aprobación total"),
            BotCommand("confirm", "Confirmación antes de YOLO (on/off)"),
            BotCommand("mode", "Modo de agy (default/auto/accept-edits/plan)"),
            BotCommand("model", "Fijar modelo de agy (o default)"),
            BotCommand("models", "Listar modelos disponibles"),
            BotCommand("awake", "Anti-reposo (on/lid/off) y batería"),
            BotCommand("persona", "Alternar perfil de trato (on/off)"),
            BotCommand("cancel", "Abortar tarea activa"),
            BotCommand("help", "Lista de comandos"),
        ]
    )
    await _refresh_saved_panel_app(app)


async def post_shutdown(app: Application) -> None:
    state: BotState | None = app.bot_data.get("state")
    if state is not None and state.power_guard.is_active:
        await asyncio.to_thread(state.power_guard.disable)
        logger.info("PowerGuard liberado al detener el bot.")


def main() -> None:
    configure_logging()
    config = load_config()
    try:
        agy_path = resolve_agy_binary(config.agy_bin)
    except FileNotFoundError as exc:
        print(f"× {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    store = StateStore(config.state_file)
    history = ExecutionHistory(config.history_db)
    active_run_store = ActiveRunStore(config.active_run_file)
    active_run_store.clear()
    defaults = PersistedState(
        cwd=config.default_workdir,
        yolo_mode=config.start_yolo,
        agy_mode=config.default_mode,
        agy_model=config.default_model,
        persona_enabled=config.persona_enabled,
        yolo_confirm=config.yolo_confirm,
    )
    persisted = store.load(defaults)
    state = BotState.from_persisted(persisted)

    app = (
        ApplicationBuilder()
        .token(config.bot_token)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.bot_data["config"] = config
    app.bot_data["state"] = state
    app.bot_data["store"] = store
    app.bot_data["history"] = history
    app.bot_data["active_run_store"] = active_run_store

    app.add_handler(CommandHandler(["start", "help"], cmd_help))
    app.add_handler(CommandHandler("panel", cmd_panel))
    app.add_handler(CommandHandler("open", cmd_open))
    app.add_handler(CommandHandler("pwd", cmd_pwd))
    app.add_handler(CommandHandler("git", cmd_git))
    app.add_handler(CommandHandler("history", cmd_history))
    app.add_handler(CommandHandler("cd", cmd_cd))
    app.add_handler(CommandHandler("ls", cmd_ls))
    app.add_handler(CommandHandler("yolo", cmd_yolo))
    app.add_handler(CommandHandler("confirm", cmd_confirm))
    app.add_handler(CommandHandler("mode", cmd_mode))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(CommandHandler("models", cmd_models))
    app.add_handler(CommandHandler("persona", cmd_persona))
    app.add_handler(CommandHandler("c", cmd_continue))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("awake", cmd_awake))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_prompt))

    logger.info(
        "Talos activo | node=%s | agy=%s | dir=%s | repos=%s | allowed=%s | yolo=%s | confirm=%s | awake=%s (%s) | persona=%s",
        config.node_name,
        agy_path,
        state.current_dir,
        config.repos_root,
        sorted(config.allowed_user_ids),
        state.yolo_mode,
        state.yolo_confirm,
        config.keep_awake,
        config.keep_awake_what,
        state.persona_enabled,
    )
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
