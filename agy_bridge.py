"""Core bridge between the Telegram bot and Antigravity CLI (`agy`)."""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import shutil
import signal
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ANSI_CSI_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07\x1B]*(?:\x07|\x1B\\))")
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
BOLD_ITALIC_RE = re.compile(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*")
BOLD_STAR_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
BOLD_UNDER_RE = re.compile(r"(?<![\w])__(?=\S)(.+?)(?<=\S)__(?![\w])")
STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?=\S)([^*\n]+?)(?<=\S)\*(?!\*)")
ITALIC_UNDER_RE = re.compile(r"(?<![\w])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w])")

HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
CHECKBOX_RE = re.compile(r"^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)$")
UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
OL_RE = re.compile(r"^(\s*)(\d+)\.\s+(.*)$")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")
LANG_TAG_RE = re.compile(r"^[A-Za-z0-9_+#.-]{1,24}$")

DEFAULT_TIMEOUT_SEC = 2700  # 45 minutos
VALID_MODES = ("auto", "accept-edits", "plan")
MAX_RECENT_ACTIONS = 4

TOOL_LABELS = {
    "run_command": ("▸", "cmd"),
    "command_status": ("▸", "cmd status"),
    "send_command_input": ("▸", "cmd stdin"),
    "view_file": ("▸", "read"),
    "read_file": ("▸", "read"),
    "write_to_file": ("▸", "write"),
    "write_file": ("▸", "write"),
    "replace_file_content": ("▸", "edit"),
    "multi_replace_file_content": ("▸", "edit"),
    "edit_file": ("▸", "edit"),
    "sed_file": ("▸", "edit"),
    "grep_search": ("▸", "grep"),
    "find_by_name": ("▸", "find"),
    "list_dir": ("▸", "ls"),
    "search_web": ("▸", "web"),
    "read_url_content": ("▸", "fetch"),
    "invoke_subagent": ("▸", "subagent"),
    "run_workflow": ("▸", "workflow"),
}

FILE_WRITE_TOOLS = frozenset(
    {
        "write_to_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "edit_file",
        "sed_file",
    }
)


@dataclass
class StreamState:
    """Mutable state updated as `agy --output-format stream-json` emits events."""

    conversation_id: str | None = None
    permission_mode: str | None = None
    model: str | None = None
    current_activity: str = "iniciando agy"
    step_count: int = 0
    tool_calls_count: int = 0
    recent_actions: list[str] = field(default_factory=list)
    files_modified: list[str] = field(default_factory=list)
    commands_run: list[str] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)
    text_chunks: list[str] = field(default_factory=list)
    result_status: str | None = None
    result_response: str | None = None
    result_error: str | None = None
    usage: dict[str, Any] | None = None
    raw_non_json_lines: list[str] = field(default_factory=list)
    last_event_at: float = field(default_factory=time.monotonic)


@dataclass
class AgyResult:
    """Final outcome of a headless `agy` execution."""

    returncode: int
    status: str
    response: str
    error: str
    stderr: str
    conversation_id: str | None
    permission_mode: str | None
    model: str | None
    tools_used: list[str]
    usage: dict[str, Any] | None
    elapsed_sec: float
    step_count: int = 0
    tool_calls_count: int = 0
    files_modified: list[str] = field(default_factory=list)
    commands_run: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and self.status == "SUCCESS"

    def combined_output(self) -> str:
        """Return full human-readable output combining response, error, and notices."""
        parts: list[str] = []
        if self.response:
            parts.append(self.response)
        if self.error:
            parts.append(f"**Error:**\n{self.error}")
        if self.stderr and self.stderr not in self.error:
            parts.append(f"**stderr:**\n```text\n{self.stderr}\n```")
        return "\n\n".join(parts).strip() or "(sin salida)"


def load_persona_text(path: Path | None) -> str:
    """Read optional persona/contract Markdown file for Talos."""
    if path is None or not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def apply_persona(prompt: str, persona_text: str | None) -> str:
    """Append the Talos communication contract after the prompt (keeps clean `agy` titles)."""
    if not persona_text or not persona_text.strip():
        return prompt
    return (
        f"{prompt.strip()}\n\n"
        "---\n"
        "[Contrato de comunicación de Talos — canal Telegram móvil]\n"
        f"{persona_text.strip()}"
    )


def build_anchored_prompt(
    prompt: str,
    *,
    node_name: str,
    cwd: Path,
    git_summary: str,
    persona_text: str | None = None,
    include_persona: bool = False,
) -> str:
    """Keep the user's order first (clean `agy` conversation title) and append fixed scope + persona."""
    sections = [
        prompt.strip(),
        "---\n"
        "[CONTEXTO FIJO]\n"
        f"Nodo: {node_name}\n"
        f"Directorio de trabajo: {cwd}\n"
        f"Git: {git_summary}\n"
        "Regla de alcance: opera únicamente dentro de este directorio salvo instrucción explícita del usuario.",
    ]
    if include_persona and persona_text and persona_text.strip():
        sections.append(
            "[Contrato de comunicación de Talos — canal Telegram móvil]\n"
            f"{persona_text.strip()}"
        )
    return "\n\n".join(sections)


def format_duration(seconds: float) -> str:
    """Format elapsed seconds as `42s`, `7m 05s`, or `1h 02m 10s`."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def clean_console_text(text: str) -> str:
    """Strip ANSI escape codes and collapse carriage-return progress overwrites."""
    if not text:
        return ""
    no_ansi = ANSI_CSI_RE.sub("", text)
    normalized = no_ansi.replace("\r\n", "\n")
    cleaned_lines: list[str] = []
    for line in normalized.split("\n"):
        if "\r" in line:
            segments = [seg for seg in line.split("\r") if seg]
            cleaned_lines.append(segments[-1] if segments else "")
        else:
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def resolve_agy_binary(configured_bin: str | None = None) -> str:
    """Locate the `agy` executable in config, PATH, or `~/.local/bin/agy`."""
    if configured_bin and configured_bin.strip():
        raw = configured_bin.strip()
        expanded = Path(raw).expanduser()
        if expanded.is_file() and os.access(expanded, os.X_OK):
            return str(expanded.resolve())
        found = shutil.which(raw)
        if found:
            return found
        raise FileNotFoundError(f"No se encontró el binario configurado en AGY_BIN: `{raw}`.")

    found = shutil.which("agy")
    if found:
        return found

    local_candidate = Path.home() / ".local" / "bin" / "agy"
    if local_candidate.is_file() and os.access(local_candidate, os.X_OK):
        return str(local_candidate.resolve())

    raise FileNotFoundError(
        "No se encontró `agy` en el PATH ni en `~/.local/bin/agy`. "
        "Configura AGY_BIN en tu .env o agrega `~/.local/bin` al PATH."
    )


def resolve_target_dir(current_dir: Path, raw_path: str) -> Path:
    """Resolve a relative, absolute, or `~` path against `current_dir`."""
    target = Path(raw_path.strip()).expanduser()
    if not target.is_absolute():
        target = current_dir / target
    return target.resolve()


def agent_is_installed(agent_name: str | None, config_root: Path | None = None) -> bool:
    """Return True if a global Antigravity CLI custom agent definition exists."""
    if not agent_name or not agent_name.strip():
        return False
    name = agent_name.strip()
    root = config_root if config_root is not None else (Path.home() / ".gemini" / "config" / "agents")
    return (root / name / "agent.md").is_file() or (root / f"{name}.md").is_file()


def build_agy_cmd(
    executable: str,
    prompt: str,
    *,
    yolo_mode: bool = False,
    mode: str | None = None,
    model: str | None = None,
    agent: str | None = None,
    resume: bool = False,
    conversation_id: str | None = None,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
) -> list[str]:
    """Build the argv list for running `agy` in headless stream-json mode."""
    args = [executable, "-p", prompt, "--output-format", "stream-json"]
    if timeout_sec > 0:
        args.extend(["--print-timeout", f"{timeout_sec}s"])
    if yolo_mode:
        args.append("--dangerously-skip-permissions")
    if mode:
        args.extend(["--mode", mode])
    if model:
        args.extend(["--model", model])
    if agent:
        args.extend(["--agent", agent])
    if resume:
        if conversation_id:
            args.extend(["--conversation", conversation_id])
        else:
            args.append("--continue")
    return args


def _truncate(text: str, limit: int = 38) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


def _extract_tool_target(tool_name: str, tool_info: dict[str, Any] | None) -> str:
    if not isinstance(tool_info, dict):
        return ""
    params = tool_info.get("parameters")
    if not isinstance(params, dict):
        return ""

    # Archivos o directorios
    for key in ("Path", "TargetFile", "AbsolutePath", "DirectoryPath", "SearchPath", "path", "file"):
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            name = Path(val.strip()).name or val.strip()
            return _truncate(name, 36)

    # Comandos de terminal
    summary = params.get("toolSummary")
    if isinstance(summary, str) and summary.strip():
        return _truncate(summary.strip(), 38)
    cmd = params.get("CommandLine") or params.get("command")
    if isinstance(cmd, str) and cmd.strip():
        return _truncate(cmd.strip(), 38)

    # Búsquedas y subagentes
    for key in ("Query", "query", "Pattern", "Role", "Url"):
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            return _truncate(val.strip(), 36)

    return ""


def _describe_tool_action(tool_name: str, tool_info: dict[str, Any] | None) -> tuple[str, str, str]:
    icon, verb = TOOL_LABELS.get(tool_name, ("▸", tool_name))
    target = _extract_tool_target(tool_name, tool_info)
    label = f"{verb} {target}" if target else verb
    return icon, label, target


def _record_recent_action(state: StreamState, entry: str) -> None:
    if state.recent_actions and state.recent_actions[-1] == entry:
        return
    state.recent_actions.append(entry)
    if len(state.recent_actions) > MAX_RECENT_ACTIONS:
        del state.recent_actions[:-MAX_RECENT_ACTIONS]


def parse_stream_line(line: str, state: StreamState) -> None:
    """Parse one NDJSON line emitted by `agy --output-format stream-json`."""
    stripped = line.strip()
    if not stripped:
        return

    state.last_event_at = time.monotonic()

    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        cleaned = clean_console_text(stripped)
        if cleaned:
            state.raw_non_json_lines.append(cleaned)
        return

    if not isinstance(data, dict):
        state.raw_non_json_lines.append(stripped)
        return

    event = data.get("event")

    if event == "init":
        conv_id = data.get("conversation_id")
        if isinstance(conv_id, str) and conv_id:
            state.conversation_id = conv_id
        init_payload = data.get("init") or {}
        if isinstance(init_payload, dict):
            perm = init_payload.get("permission_mode")
            if isinstance(perm, str) and perm:
                state.permission_mode = perm
            model = init_payload.get("model")
            if isinstance(model, str) and model:
                state.model = model
        state.current_activity = "analizando orden"
        return

    if event == "step_update":
        payload = data.get("step_update") or {}
        if not isinstance(payload, dict):
            return
        conv_id = payload.get("conversation_id")
        if isinstance(conv_id, str) and conv_id:
            state.conversation_id = conv_id

        step_index = payload.get("step_index")
        if isinstance(step_index, int) and step_index + 1 > state.step_count:
            state.step_count = step_index + 1

        step_type = payload.get("step_type")
        step_state = payload.get("state")

        if step_type == "tool":
            tool_info = payload.get("tool_info") if isinstance(payload.get("tool_info"), dict) else None
            tool_name = payload.get("tool_name")
            if not tool_name and tool_info:
                tool_name = tool_info.get("name")
            if isinstance(tool_name, str) and tool_name:
                if tool_name not in state.tools_used:
                    state.tools_used.append(tool_name)
                icon, label, target = _describe_tool_action(tool_name, tool_info)
                if step_state == "DONE":
                    state.tool_calls_count += 1
                    _record_recent_action(state, f"✓ {label}")
                    if tool_name in FILE_WRITE_TOOLS and target and target not in state.files_modified:
                        state.files_modified.append(target)
                    elif tool_name == "run_command" and target:
                        state.commands_run.append(target)
                    state.current_activity = "razonando siguiente paso"
                else:
                    state.current_activity = f"{icon} {label}"
            else:
                state.current_activity = "▸ ejecutando herramienta"
        elif step_type == "agent_response":
            delta = payload.get("text_delta")
            if isinstance(delta, str) and delta:
                state.text_chunks.append(delta)
                state.current_activity = "redactando respuesta"
            elif step_state == "DONE":
                state.current_activity = "planificando siguiente paso"
        elif step_type == "checkpoint":
            state.current_activity = "cerrando turno"
        elif step_type == "user_input":
            state.current_activity = "procesando orden"
        return

    if event == "result":
        payload = data.get("result") or {}
        if isinstance(payload, dict):
            _apply_result_payload(payload, state)
        return

    # Fallback: single JSON envelope without an outer `event` wrapper.
    if "status" in data and ("response" in data or "error" in data):
        _apply_result_payload(data, state)
        return

    state.raw_non_json_lines.append(stripped)


def _apply_result_payload(payload: dict[str, Any], state: StreamState) -> None:
    conv_id = payload.get("conversation_id")
    if isinstance(conv_id, str) and conv_id:
        state.conversation_id = conv_id
    status = payload.get("status")
    if isinstance(status, str) and status:
        state.result_status = status
    response = payload.get("response")
    if isinstance(response, str):
        state.result_response = response
    error = payload.get("error")
    if isinstance(error, str) and error:
        state.result_error = error
    usage = payload.get("usage")
    if isinstance(usage, dict):
        state.usage = usage
    state.current_activity = "completado"


async def iter_stream_lines(stream: asyncio.StreamReader, chunk_size: int = 65536) -> AsyncIterator[str]:
    """Yield UTF-8 decoded lines of arbitrary length without hitting StreamReader line limits."""
    buffer = bytearray()
    while True:
        chunk = await stream.read(chunk_size)
        if not chunk:
            if buffer:
                yield buffer.decode("utf-8", errors="replace")
            return
        buffer.extend(chunk)
        while True:
            newline_idx = buffer.find(b"\n")
            if newline_idx == -1:
                break
            line_bytes = bytes(buffer[: newline_idx + 1])
            del buffer[: newline_idx + 1]
            yield line_bytes.decode("utf-8", errors="replace")


async def terminate_process(proc: asyncio.subprocess.Process, grace_sec: float = 2.0) -> None:
    """Gracefully stop a subprocess (and its POSIX process group), escalating to SIGKILL."""
    if proc.returncode is not None:
        return

    def _signal_group(sig: int) -> None:
        if os.name == "posix":
            try:
                os.killpg(proc.pid, sig)
                return
            except ProcessLookupError:
                return
            except PermissionError:
                pass
        if sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()

    try:
        if os.name == "posix":
            _signal_group(signal.SIGINT)
            try:
                await asyncio.wait_for(proc.wait(), timeout=grace_sec)
                return
            except asyncio.TimeoutError:
                pass

        _signal_group(signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace_sec)
            return
        except asyncio.TimeoutError:
            pass

        _signal_group(signal.SIGKILL)
        await proc.wait()
    except ProcessLookupError:
        pass


async def run_agy(
    cmd: list[str],
    cwd: Path,
    *,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    state: StreamState | None = None,
    on_process_start: Callable[[asyncio.subprocess.Process], None] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> AgyResult:
    """Execute `agy` asynchronously, streaming NDJSON events and capturing stderr."""
    stream_state = state if state is not None else StreamState()
    stderr_lines: list[str] = []
    t0 = time.monotonic()
    timed_out = False
    canceled = False
    launch_error = ""

    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=(os.name == "posix"),
        )
        if on_process_start is not None:
            on_process_start(proc)

        async def _consume_stdout() -> None:
            assert proc is not None and proc.stdout is not None
            async for line in iter_stream_lines(proc.stdout):
                parse_stream_line(line, stream_state)

        async def _consume_stderr() -> None:
            assert proc is not None and proc.stderr is not None
            async for line in iter_stream_lines(proc.stderr):
                stderr_lines.append(line)

        async def _wait_all() -> None:
            await asyncio.gather(_consume_stdout(), _consume_stderr())
            assert proc is not None
            await proc.wait()

        if timeout_sec > 0:
            await asyncio.wait_for(_wait_all(), timeout=timeout_sec)
        else:
            await _wait_all()

        returncode = proc.returncode if proc.returncode is not None else 0
    except asyncio.TimeoutError:
        timed_out = True
        if proc is not None:
            await terminate_process(proc)
        returncode = -1
    except Exception as exc:
        launch_error = str(exc)
        returncode = -1

    if cancel_event is not None and cancel_event.is_set():
        canceled = True

    elapsed = time.monotonic() - t0
    cleaned_stderr = clean_console_text("".join(stderr_lines)).strip()

    if stream_state.result_response is not None:
        response = clean_console_text(stream_state.result_response).strip()
    elif stream_state.text_chunks:
        response = clean_console_text("".join(stream_state.text_chunks)).strip()
    elif stream_state.raw_non_json_lines:
        response = clean_console_text("\n".join(stream_state.raw_non_json_lines)).strip()
    else:
        response = ""

    if launch_error:
        status = "ERROR"
        error = f"Error lanzando `agy`: {launch_error}"
    elif timed_out:
        status = "TIMEOUT"
        error = f"Timeout alcanzado ({format_duration(timeout_sec)}). Proceso terminado."
    elif canceled:
        status = "CANCELED"
        error = stream_state.result_error or "Tarea cancelada por el usuario."
    else:
        status = stream_state.result_status or ("SUCCESS" if returncode == 0 else "ERROR")
        error = clean_console_text(stream_state.result_error or "").strip()
        if not error and status != "SUCCESS" and cleaned_stderr:
            error = cleaned_stderr

    return AgyResult(
        returncode=returncode,
        status=status,
        response=response,
        error=error,
        stderr=cleaned_stderr,
        conversation_id=stream_state.conversation_id,
        permission_mode=stream_state.permission_mode,
        model=stream_state.model,
        tools_used=list(stream_state.tools_used),
        usage=stream_state.usage,
        elapsed_sec=elapsed,
        step_count=stream_state.step_count,
        tool_calls_count=stream_state.tool_calls_count,
        files_modified=list(stream_state.files_modified),
        commands_run=list(stream_state.commands_run),
    )


def _format_inline_markdown(text: str) -> str:
    """Convert inline Markdown to guaranteed-valid Telegram HTML without raw symbols."""
    tokens: list[str] = []

    def _stash(html_snippet: str) -> str:
        idx = len(tokens)
        tokens.append(html_snippet)
        return f"\x00T{idx}\x00"

    # 1. Protege spans `código inline` para que no se interpreten *, _ ni links dentro.
    def _replace_code(match: re.Match[str]) -> str:
        return _stash(f"<code>{html.escape(match.group(1), quote=False)}</code>")

    work = INLINE_CODE_RE.sub(_replace_code, text)

    # 2. Convierte enlaces Markdown [etiqueta](url).
    #    - http(s):// -> <a href="...">etiqueta</a>
    #    - file://    -> <code>etiqueta</code> (Telegram rechaza enlaces file://)
    def _replace_link(match: re.Match[str]) -> str:
        label = match.group(1).strip()
        url = match.group(2).strip()
        if url.startswith(("http://", "https://")):
            safe_url = html.escape(url, quote=True)
            safe_label = _apply_inline_styles(html.escape(label, quote=False))
            return _stash(f'<a href="{safe_url}">{safe_label}</a>')
        if url.startswith(("file://", "conversation://")):
            if "\x00T" in label:
                return _stash(label)
            clean_label = label.strip("`")
            return _stash(f"<code>{html.escape(clean_label, quote=False)}</code>")
        return _stash(html.escape(label, quote=False))

    work = MD_LINK_RE.sub(_replace_link, work)

    # 3. Escapa HTML del texto restante y aplica estilos en orden seguro.
    work = html.escape(work, quote=False)
    work = _apply_inline_styles(work)

    # 4. Restaura tokens protegidos (puede haber tokens de código dentro de etiquetas).
    for idx in range(len(tokens) - 1, -1, -1):
        work = work.replace(f"\x00T{idx}\x00", tokens[idx])
    return work


def _apply_inline_styles(escaped_text: str) -> str:
    work = BOLD_ITALIC_RE.sub(r"<b><i>\1</i></b>", escaped_text)
    work = BOLD_STAR_RE.sub(r"<b>\1</b>", work)
    work = BOLD_UNDER_RE.sub(r"<b>\1</b>", work)
    work = STRIKE_RE.sub(r"<s>\1</s>", work)
    work = ITALIC_STAR_RE.sub(r"<i>\1</i>", work)
    work = ITALIC_UNDER_RE.sub(r"<i>\1</i>", work)
    return work


def _split_table_cells(line: str) -> list[str]:
    trimmed = line.strip()
    if trimmed.startswith("|"):
        trimmed = trimmed[1:]
    if trimmed.endswith("|"):
        trimmed = trimmed[:-1]
    return [cell.strip() for cell in trimmed.split("|")]


def _strip_bold_tags(snippet: str) -> str:
    return snippet.replace("<b>", "").replace("</b>", "")


def _render_markdown_table(table_lines: list[str]) -> str:
    """Format a Markdown table cleanly for mobile Telegram screens (no raw `|` clutter)."""
    if len(table_lines) < 2:
        return "\n".join(_format_inline_markdown(line) for line in table_lines)

    headers = _split_table_cells(table_lines[0])
    rows = [_split_table_cells(row) for row in table_lines[2:] if row.strip()]
    if not rows:
        return " · ".join(
            f"<b>{_strip_bold_tags(_format_inline_markdown(h))}</b>" for h in headers if h
        )

    rendered_rows: list[str] = []
    for row in rows:
        padded = row + [""] * max(0, len(headers) - len(row))
        if len(headers) == 2:
            left = _strip_bold_tags(_format_inline_markdown(padded[0]))
            right = _format_inline_markdown(padded[1])
            if left and right:
                rendered_rows.append(f"▸ <b>{left}</b> — {right}")
            elif left or right:
                rendered_rows.append(f"▸ {left or right}")
        else:
            title = _strip_bold_tags(_format_inline_markdown(padded[0]))
            details = []
            for h, val in zip(headers[1:], padded[1:]):
                if val:
                    label = _format_inline_markdown(h)
                    formatted_val = _format_inline_markdown(val)
                    details.append(f"<i>{label}:</i> {formatted_val}" if label else formatted_val)
            if details:
                rendered_rows.append(f"▸ <b>{title}</b>\n   " + " · ".join(details))
            else:
                rendered_rows.append(f"▸ <b>{title}</b>")

    return "\n".join(rendered_rows)


def format_telegram_html(text: str) -> str:
    """Convert Markdown agent output into clean, guaranteed-valid Telegram HTML.

    Transforms headings, bold/italic/strikethrough, lists, checkboxes, tables,
    blockquotes, links (`file://` becomes `<code>`), horizontal rules, inline code,
    and fenced code blocks without leaving raw Markdown symbols behind.
    """
    if not text or not text.strip():
        return "(Sin salida en consola)"

    lines = text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    total = len(lines)

    while i < total:
        line = lines[i]
        stripped = line.lstrip()

        # 1. Bloques de código ```lang ... ```
        if stripped.startswith("```"):
            lang = stripped[3:].strip().split()[0] if stripped[3:].strip() else ""
            code_lines: list[str] = []
            i += 1
            while i < total and not lines[i].lstrip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < total and lines[i].lstrip().startswith("```"):
                i += 1
            escaped_code = html.escape("\n".join(code_lines), quote=False)
            if lang and LANG_TAG_RE.match(lang):
                out.append(f'<pre><code class="language-{lang}">{escaped_code}</code></pre>')
            else:
                out.append(f"<pre><code>{escaped_code}</code></pre>")
            continue

        # 2. Tablas Markdown (encabezado + separador | --- | --- | + filas)
        if "|" in line and i + 1 < total and TABLE_SEP_RE.match(lines[i + 1]):
            table_lines = [line, lines[i + 1]]
            i += 2
            while i < total and "|" in lines[i] and lines[i].strip():
                table_lines.append(lines[i])
                i += 1
            out.append(_render_markdown_table(table_lines))
            continue

        # 3. Citas (> ...) -> <blockquote>
        if stripped.startswith(">"):
            quote_lines: list[str] = []
            while i < total and lines[i].lstrip().startswith(">"):
                q = lines[i].lstrip()[1:]
                if q.startswith(" "):
                    q = q[1:]
                quote_lines.append(_format_inline_markdown(q))
                i += 1
            out.append(f"<blockquote>{'\n'.join(quote_lines)}</blockquote>")
            continue

        # 4. Separadores horizontales (---, ***, ___)
        if HR_RE.match(line):
            out.append("──────────")
            i += 1
            continue

        # 5. Encabezados (# .. ######)
        h_match = HEADING_RE.match(stripped)
        if h_match:
            level = len(h_match.group(1))
            title = _strip_bold_tags(_format_inline_markdown(h_match.group(2)))
            prefix = "▸ " if level >= 3 else ""
            out.append(f"<b>{prefix}{title}</b>")
            i += 1
            continue

        # 6. Checkboxes (- [x] / - [ ])
        cb_match = CHECKBOX_RE.match(line)
        if cb_match:
            indent = "  " if len(cb_match.group(1)) >= 2 else ""
            mark = "☑" if cb_match.group(2).lower() == "x" else "☐"
            out.append(f"{indent}{mark} {_format_inline_markdown(cb_match.group(3))}")
            i += 1
            continue

        # 7. Listas con viñetas (- / * / +)
        ul_match = UL_RE.match(line)
        if ul_match:
            nested = len(ul_match.group(1)) >= 2
            bullet = "  ◦ " if nested else "• "
            out.append(f"{bullet}{_format_inline_markdown(ul_match.group(2))}")
            i += 1
            continue

        # 8. Listas numeradas (1. ...)
        ol_match = OL_RE.match(line)
        if ol_match:
            indent = "  " if len(ol_match.group(1)) >= 2 else ""
            out.append(f"{indent}<b>{ol_match.group(2)}.</b> {_format_inline_markdown(ol_match.group(3))}")
            i += 1
            continue

        # 9. Línea normal
        out.append(_format_inline_markdown(line))
        i += 1

    # Colapsa más de 2 saltos de línea seguidos para que en móvil se vea limpio.
    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    return collapsed or "(Sin salida en consola)"


def split_markdown_chunks(text: str, max_chars: int = 3000) -> list[str]:
    """Split raw Markdown into balanced chunks while keeping fenced code blocks intact."""
    if len(text) <= max_chars:
        return [text]

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    open_fence: str | None = None

    def _flush() -> None:
        nonlocal current_len
        if not current:
            return
        body = list(current)
        if open_fence is not None:
            body.append("```")
        chunks.append("\n".join(body).strip())
        current.clear()
        current_len = 0
        if open_fence is not None:
            current.append(open_fence)
            current_len = len(open_fence) + 1

    for line in text.replace("\r\n", "\n").split("\n"):
        stripped = line.lstrip()
        is_fence = stripped.startswith("```")

        if current_len + len(line) + 1 > max_chars and current:
            _flush()

        # Si una sola línea supera max_chars, la troceamos de forma segura.
        if len(line) > max_chars:
            for start in range(0, len(line), max_chars):
                piece = line[start : start + max_chars]
                if current_len + len(piece) + 1 > max_chars and current:
                    _flush()
                current.append(piece)
                current_len += len(piece) + 1
            continue

        current.append(line)
        current_len += len(line) + 1

        if is_fence:
            open_fence = None if open_fence is not None else stripped

    if current:
        body = list(current)
        if open_fence is not None:
            body.append("```")
        chunks.append("\n".join(body).strip())

    return [c for c in chunks if c]
