#!/usr/bin/env python3
"""Local Warp CLI companion (`talos`) for inspecting and opening Talos Telegram sessions."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from agy_bridge import agent_is_installed, format_duration, resolve_agy_binary
from power_guard import read_power_status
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
    get_node_name,
    get_uptime_short,
)
from talos_ui import (
    BOLD,
    C_AMBER,
    C_ASH,
    C_BRONZE,
    C_INK,
    C_PATINA,
    C_RULE,
    C_TERRA,
    DIM,
    FRAMES,
    clear_inline_status,
    clip_plain,
    format_badge,
    format_power_meter,
    kv_line,
    kv_pair,
    render_box,
    section_rule,
    style,
    term_width,
    write_inline_status,
)


def _read_dotenv_simple(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key:
                values[key] = val
    except OSError:
        pass
    return values


def _resolve_path(raw: str | None, default_name: str) -> Path:
    val = (raw or "").strip() or default_name
    p = Path(val).expanduser()
    if not p.is_absolute():
        p = (BASE_DIR / p).resolve()
    return p


def _load_runtime() -> tuple[dict[str, str], StateStore, ExecutionHistory, ActiveRunStore, PersistedState]:
    env = _read_dotenv_simple(BASE_DIR / ".env")
    default_workdir = Path(env.get("DEFAULT_WORKDIR") or str(Path.home())).expanduser().resolve()
    if not default_workdir.is_dir():
        default_workdir = Path.home().resolve()

    store = StateStore(_resolve_path(env.get("STATE_FILE"), "state.json"))
    history = ExecutionHistory(_resolve_path(env.get("HISTORY_DB"), "talos.db"))
    active_store = ActiveRunStore(_resolve_path(env.get("ACTIVE_RUN_FILE"), "active_run.json"))
    persisted = store.load(PersistedState(cwd=default_workdir))
    return env, store, history, active_store, persisted


def _resolve_target(
    run_id: int | None,
    persisted: PersistedState,
    history: ExecutionHistory,
    active: ActiveRun | None,
) -> tuple[Path, str | None, str]:
    """Return `(target_dir, conversation_id, label)` for `open` or `diff`."""
    if run_id is not None:
        rec = history.get_run(run_id)
        if rec is None:
            raise SystemExit(style(f"× No existe la ejecución #{run_id} en talos.db.", C_TERRA, BOLD))
        target = Path(rec.cwd)
        if not target.is_dir():
            raise SystemExit(style(f"× El directorio de #{run_id} ya no existe: {target}", C_TERRA, BOLD))
        return target, rec.conversation_id, f"#{rec.id} ({rec.repo_name})"

    if active is not None and Path(active.cwd).is_dir():
        return Path(active.cwd), active.conversation_id, f"activa ({active.repo_name})"

    conv_id = persisted.conversations_by_dir.get(str(persisted.cwd))
    if conv_id:
        return persisted.cwd, conv_id, persisted.cwd.name

    recent = history.recent_runs(limit=1)
    if recent and Path(recent[0].cwd).is_dir():
        rec = recent[0]
        return Path(rec.cwd), rec.conversation_id, f"última #{rec.id} ({rec.repo_name})"

    return persisted.cwd, None, persisted.cwd.name


def _elapsed_since_iso(iso_ts: str) -> str:
    try:
        started = datetime.fromisoformat(iso_ts)
        delta = (datetime.now(started.tzinfo) - started).total_seconds()
        return format_duration(max(0.0, delta))
    except Exception:
        return "?"


def _service_active_state() -> str:
    try:
        out = subprocess.check_output(
            ["systemctl", "--user", "is-active", "agy-telegram-bot.service"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        return out or "unknown"
    except Exception:
        return "inactive"


def _now_clock() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _style_git(git_info: GitInfo) -> str:
    if not git_info.is_repo:
        return style("sin git", C_ASH)
    branch = style(git_info.branch, C_INK, BOLD)
    if git_info.dirty_count:
        detail = style(f"{git_info.dirty_count} cambios", C_AMBER)
    else:
        detail = style("limpio", C_PATINA)
    extras: list[str] = [detail]
    if git_info.ahead:
        extras.append(style(f"↑{git_info.ahead}", C_BRONZE))
    if git_info.behind:
        extras.append(style(f"↓{git_info.behind}", C_TERRA))
    return f"{branch} {style('·', C_RULE)} " + f" {style('·', C_RULE)} ".join(extras)


def _style_mode(persisted: PersistedState) -> str:
    if persisted.yolo_mode:
        base = style("YOLO", C_TERRA, BOLD)
        if persisted.yolo_confirm:
            return base + style(" (confirm)", C_ASH)
        return base
    mode = (persisted.agy_mode or "default").lower()
    return style("SAFE", C_PATINA, BOLD) + style(f" · {mode}", C_ASH)


def _status_badge(service_state: str) -> str:
    if service_state == "active":
        return format_badge("● ACTIVE", C_PATINA)
    return format_badge(f"○ {service_state.upper()}", C_TERRA)


def _run_status_icon_and_tone(status: str) -> tuple[str, str]:
    if status == "SUCCESS":
        return "✓", C_PATINA
    if status == "CANCELED":
        return "■", C_AMBER
    return "×", C_TERRA


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_status() -> int:
    env, _store, history, active_store, persisted = _load_runtime()
    node = get_node_name(env.get("NODE_NAME"))
    uptime = get_uptime_short()
    git_info = get_git_info(persisted.cwd)
    service_state = _service_active_state()
    power_gauge = format_power_meter(read_power_status())
    conv_id = persisted.conversations_by_dir.get(str(persisted.cwd))
    hilo_str = style(conv_id[:8], C_BRONZE) if conv_id else style("—", C_ASH)
    model_str = style(persisted.agy_model or "default", C_INK)
    persona_str = style("ON", C_PATINA) if persisted.persona_enabled else style("OFF", C_ASH)

    w = term_width()
    inner = w - 4

    rows: list[str] = []
    rows.extend(
        kv_pair(
            "NODE",
            style(node, C_INK, BOLD) + style(f" · up {uptime}", C_ASH),
            "PWR",
            power_gauge,
            inner_width=inner,
        )
    )
    rows.append(kv_line("PATH", style(format_short_path(persisted.cwd), C_INK)))
    rows.extend(
        kv_pair(
            "GIT",
            _style_git(git_info),
            "MODE",
            _style_mode(persisted),
            inner_width=inner,
        )
    )
    rows.extend(
        kv_pair(
            "HILO",
            hilo_str + style(" · persona ", C_ASH) + persona_str,
            "MODEL",
            model_str,
            inner_width=inner,
        )
    )

    footer = style("talos", C_BRONZE) + style(" · ", C_RULE) + style("diff", C_ASH) + style(" · ", C_RULE) + style("watch", C_ASH) + style(" · ", C_RULE) + style("log", C_ASH)
    print(
        render_box(
            f"TALOS // {node.upper()}",
            rows,
            right_badge=_status_badge(service_state),
            footer_right=footer,
            width=w,
        )
    )

    active = active_store.read()
    if active is not None:
        elapsed = _elapsed_since_iso(active.started_at)
        branch = f" ({active.git_branch})" if active.git_branch and active.git_branch != "sin git" else ""
        rec_rows = [
            kv_line(
                "REPO",
                style(active.repo_name + branch, C_INK, BOLD)
                + style(f" · pid {active.pid} · paso {active.step_count} · {active.tool_calls_count} ops", C_ASH),
            ),
            kv_line("AHORA", style(active.current_activity or "trabajando", C_AMBER)),
        ]
        if active.files_modified:
            rec_rows.append(kv_line("DELTA", style(", ".join(active.files_modified[:8]), C_BRONZE)))
        print()
        print(
            render_box(
                "● REC · EN EJECUCIÓN",
                rec_rows,
                right_badge=format_badge(elapsed, C_AMBER),
                footer_right=style("talos watch", C_BRONZE),
                width=w,
                accent=C_AMBER,
            )
        )
    else:
        recent = history.recent_runs(limit=1)
        if recent:
            r = recent[0]
            icon, tone = _run_status_icon_and_tone(r.status)
            dur = format_duration(r.elapsed_sec)
            branch = f" ({r.git_branch})" if r.git_branch and r.git_branch != "sin git" else ""
            prompt_one = clip_plain(" ".join(r.prompt.split()), max(24, inner - 9))
            last_rows = [
                kv_line(
                    "REPO",
                    style(r.repo_name + branch, C_INK, BOLD)
                    + style(f" · {r.step_count} pasos · {r.tool_calls_count} ops", C_ASH)
                    + (style(f" · {len(r.files_modified)}Δ", C_AMBER) if r.files_modified else ""),
                ),
                kv_line("ORDEN", style(prompt_one, C_INK)),
            ]
            if r.files_modified:
                last_rows.append(kv_line("DELTA", style(", ".join(r.files_modified[:8]), C_BRONZE)))
            print()
            print(
                render_box(
                    f"ÚLTIMA // #{r.id}",
                    last_rows,
                    right_badge=format_badge(f"{icon} {dur}", tone),
                    footer_right=style(f"talos open {r.id}", C_BRONZE)
                    + style(" │ ", C_RULE)
                    + style(f"talos diff {r.id}", C_ASH),
                    width=w,
                    accent=C_ASH,
                )
            )
    return 0


def cmd_log(limit: int = 10) -> int:
    _env, _store, history, _active, _persisted = _load_runtime()
    runs = history.recent_runs(limit=limit)
    w = term_width()

    print(section_rule(f"TALOS // HISTORIAL ({len(runs)})", width=w))
    if not runs:
        print(style("  Sin ejecuciones registradas todavía en talos.db.", C_ASH))
        print(section_rule(width=w))
        return 0

    for r in runs:
        icon, tone = _run_status_icon_and_tone(r.status)
        when = r.created_at[5:16].replace("T", " ")
        dur = format_duration(r.elapsed_sec)
        repo_col = clip_plain(r.repo_name, 18)
        branch_col = clip_plain(r.git_branch if r.git_branch != "sin git" else "—", 10)
        delta_str = style(f"{len(r.files_modified)}Δ", C_AMBER) if r.files_modified else style("0Δ", C_RULE)

        head = (
            style(f"#{r.id:<3}", C_BRONZE, BOLD)
            + " "
            + style(icon, tone, BOLD)
            + " "
            + style(when, C_ASH)
            + "  "
            + style(f"{repo_col:<18}", C_INK, BOLD)
            + " "
            + style(f"{branch_col:<10}", C_ASH)
            + " "
            + style(f"{dur:<7}", C_INK)
            + " "
            + delta_str
        )
        print(head)

        prompt_one = clip_plain(" ".join(r.prompt.split()), max(24, w - 8))
        print(style("  │ ", C_RULE) + style(prompt_one, C_INK, DIM))
        if r.files_modified:
            files_preview = clip_plain(", ".join(r.files_modified[:6]), max(20, w - 10))
            print(style("  └ Δ ", C_RULE) + style(files_preview, C_BRONZE))

    print(section_rule(width=w))
    print(
        style("  abrir sesión: ", C_ASH)
        + style("talos open <ID>", C_BRONZE)
        + style("   │   ver cambios: ", C_RULE)
        + style("talos diff <ID>", C_BRONZE)
    )
    return 0


def cmd_open(run_id: int | None = None, force: bool = False) -> int:
    env, _store, history, active_store, persisted = _load_runtime()
    active = active_store.read()
    target_dir, conv_id, _label = _resolve_target(run_id, persisted, history, active)

    if not force and active is not None and conv_id and active.conversation_id == conv_id:
        print(
            style("● ", C_AMBER, BOLD)
            + style(
                f"Tarea activa en {active.repo_name} (pid={active.pid}, paso {active.step_count}).",
                C_INK,
            )
        )
        print(
            style("  → ", C_RULE)
            + style("talos watch", C_BRONZE, BOLD)
            + style(" para seguirla en vivo, o ", C_ASH)
            + style("talos open --force", C_ASH)
            + style(" para abrir igual.", C_ASH)
        )
        return 2

    agy_bin = resolve_agy_binary(env.get("AGY_BIN"))
    configured_agent = (env.get("AGY_AGENT") or "talos").strip()
    native_agent = (
        configured_agent
        if configured_agent.lower() not in {"", "none", "off", "default"} and agent_is_installed(configured_agent)
        else None
    )
    git_info = get_git_info(target_dir)
    hilo_str = conv_id[:8] if conv_id else (f"nueva sesión ({native_agent})" if native_agent else "nueva sesión")
    print(
        style("▸ TALOS // HANDOFF  ", C_BRONZE, BOLD)
        + style(format_short_path(target_dir), C_INK, BOLD)
        + style(" · ", C_RULE)
        + _style_git(git_info)
        + style(f" · {hilo_str}", C_ASH)
    )
    print(style("  dentro de agy: /diff (cambios) · /rewind (deshacer) · /exit (salir)", C_ASH))

    os.chdir(target_dir)
    if conv_id:
        argv = [agy_bin, "--conversation", conv_id]
    elif native_agent:
        argv = [agy_bin, "--agent", native_agent]
    else:
        argv = [agy_bin]
    os.execv(agy_bin, argv)
    return 0


def cmd_diff(run_id: int | None = None) -> int:
    _env, _store, history, active_store, persisted = _load_runtime()
    active = active_store.read()
    target_dir, _conv_id, _label = _resolve_target(run_id, persisted, history, active)
    git_info = get_git_info(target_dir)
    w = term_width()

    badge_tone = C_AMBER if git_info.dirty_count else (C_PATINA if git_info.is_repo else C_ASH)
    print(
        render_box(
            f"TALOS // DIFF · {target_dir.name}",
            [kv_line("PATH", style(format_short_path(target_dir), C_INK))],
            right_badge=format_badge(git_info.summary, badge_tone),
            width=w,
        )
    )
    if not git_info.is_repo:
        print(style("  (Este directorio no es un repositorio Git)", C_ASH))
        return 1

    print()
    print(section_rule("STATUS", width=w))
    subprocess.run(["git", "-c", "color.status=always", "status", "-sb"], cwd=target_dir)

    stat_out = subprocess.check_output(
        ["git", "-c", "color.ui=always", "diff", "--stat"],
        cwd=target_dir,
        text=True,
    ).strip()
    staged_stat = subprocess.check_output(
        ["git", "-c", "color.ui=always", "diff", "--cached", "--stat"],
        cwd=target_dir,
        text=True,
    ).strip()

    if staged_stat:
        print()
        print(section_rule("STAGED", width=w))
        print(staged_stat)
    if stat_out:
        print()
        print(section_rule("DIFFSTAT", width=w))
        print(stat_out)
        print()
        print(section_rule("PATCH", width=w))
        subprocess.run(["git", "diff"], cwd=target_dir)
    elif staged_stat:
        print()
        print(section_rule("PATCH (STAGED)", width=w))
        subprocess.run(["git", "diff", "--cached"], cwd=target_dir)
    else:
        print()
        print(style("  Sin diferencias en archivos rastreados (revisa los ?? arriba si hay nuevos).", C_ASH))
    return 0


# ---------------------------------------------------------------------------
# Continuous mirror console (`talos watch`)
# ---------------------------------------------------------------------------


def _transcript_path(conv_id: str) -> Path:
    return (
        Path.home()
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / conv_id
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )


def _format_transcript_entry(raw_line: str) -> str | None:
    try:
        item = json.loads(raw_line)
    except json.JSONDecodeError:
        return None
    if not isinstance(item, dict):
        return None
    step = item.get("step_index", "?")
    kind = item.get("type", "")
    max_len = max(36, term_width() - 22)
    if kind == "PLANNER_RESPONSE":
        thinking = " ".join(str(item.get("thinking") or "").split())
        if thinking:
            return (
                style(f"[p{step:<2}] ", C_ASH)
                + style("▸ ", C_BRONZE)
                + style(clip_plain(thinking, max_len), C_INK, DIM)
            )
        return None
    content = " ".join(str(item.get("content") or "").split())
    if content:
        return style(f"[p{step:<2}] ", C_ASH) + style("· ", C_RULE) + style(clip_plain(content, max_len), C_ASH)
    return None


def _tape_log(message: str) -> None:
    """Clear live bottom ticker, print permanent timestamped tape entry."""
    clear_inline_status()
    gutter = style(f"{_now_clock()} │ ", C_RULE)
    print(f"{gutter}{message}", flush=True)


def _print_active_header(active: ActiveRun) -> None:
    clear_inline_status()
    w = term_width()
    inner = w - 4
    branch = f" ({active.git_branch})" if active.git_branch and active.git_branch != "sin git" else ""
    prompt_one = clip_plain(" ".join(active.prompt.split()), max(24, inner - 9))
    rows = [
        kv_line("ORDEN", style(prompt_one, C_INK, BOLD)),
        kv_line(
            "META",
            style(f"pid {active.pid}", C_ASH)
            + style(" · ", C_RULE)
            + style(active.mode, C_TERRA if active.mode == "YOLO" else C_PATINA, BOLD)
            + (style(f" · {active.model}", C_ASH) if active.model else ""),
        ),
    ]
    print()
    print(
        render_box(
            f"● REC · {active.repo_name}{branch}",
            rows,
            right_badge=format_badge(_now_clock(), C_AMBER),
            width=w,
            accent=C_AMBER,
        ),
        flush=True,
    )


def _format_receipt_box(rec: RunRecord, *, width: int | None = None, color: bool | None = None) -> str:
    w = term_width() if width is None else width
    inner = w - 4
    icon, tone = _run_status_icon_and_tone(rec.status)
    dur = format_duration(rec.elapsed_sec)
    branch = f" ({rec.git_branch})" if rec.git_branch and rec.git_branch != "sin git" else ""

    prompt_one = clip_plain(" ".join(rec.prompt.split()), max(24, inner - 9))
    stats_parts = [f"{rec.step_count} pasos", f"{rec.tool_calls_count} ops", rec.mode]
    if rec.total_tokens:
        stats_parts.append(f"{rec.total_tokens:,} tok")

    rows: list[str] = [
        kv_line("ORDEN", style(prompt_one, C_INK, color=color), color=color),
        kv_line("STATS", style(" · ".join(stats_parts), C_ASH, color=color), color=color),
    ]
    if rec.files_modified:
        files_str = clip_plain(", ".join(rec.files_modified[:10]), max(20, inner - 9))
        rows.append(kv_line("DELTA", style(files_str, C_BRONZE, BOLD, color=color), color=color))

    cwd = Path(rec.cwd)
    if cwd.is_dir():
        git_info = get_git_info(cwd)
        if git_info.is_repo and git_info.dirty_count > 0:
            rows.append(kv_line("GIT", style(git_info.summary, C_AMBER, color=color), color=color))
            try:
                stat_out = subprocess.check_output(
                    ["git", "diff", "--stat"],
                    cwd=cwd,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=3,
                ).strip()
                if stat_out:
                    for line in stat_out.splitlines()[:8]:
                        rows.append("  " + style(clip_plain(line.strip(), inner - 2), C_ASH, color=color))
            except Exception:
                pass

    excerpt = rec.output_excerpt.strip()
    if excerpt:
        rows.append("---")
        excerpt_lines = excerpt.splitlines()
        for line in excerpt_lines[:6]:
            rows.append(style(clip_plain(line, inner), C_INK, color=color))
        if len(excerpt_lines) > 6 or len(excerpt) >= 990:
            rows.append(style("…", C_ASH, color=color))

    footer = (
        style(f"talos open {rec.id}", C_BRONZE, color=color)
        + style(" │ ", C_RULE, color=color)
        + style(f"talos diff {rec.id}", C_ASH, color=color)
    )
    return render_box(
        f"RECEIPT #{rec.id} · {rec.repo_name}{branch}",
        rows,
        right_badge=format_badge(f"{icon} {dur}", tone, color=color),
        footer_right=footer,
        width=w,
        accent=tone,
        color=color,
    )


def _print_completed_run(rec: RunRecord, already_announced: bool) -> None:
    clear_inline_status()
    if not already_announced:
        print()
    print(_format_receipt_box(rec), flush=True)


def _fetch_new_runs_since(history: ExecutionHistory, last_id: int) -> list[RunRecord]:
    recent = history.recent_runs(limit=10)
    newer = [r for r in recent if r.id > last_id]
    newer.sort(key=lambda r: r.id)
    return newer


def cmd_watch(force_logs: bool = False, once: bool = False) -> int:
    env, store, history, active_store, persisted = _load_runtime()

    if force_logs:
        try:
            subprocess.run(["journalctl", "--user", "-u", "agy-telegram-bot.service", "-n", "25", "-f"])
        except KeyboardInterrupt:
            pass
        return 0

    node = get_node_name(env.get("NODE_NAME"))
    service_state = _service_active_state()
    git_info = get_git_info(persisted.cwd)
    power_gauge = format_power_meter(read_power_status())
    default_workdir = persisted.cwd

    latest = history.recent_runs(limit=1)
    last_seen_run_id = latest[0].id if latest else 0
    last_cwd = persisted.cwd
    last_mode = (persisted.yolo_mode, persisted.agy_mode)

    w = term_width()
    inner = w - 4
    header_rows: list[str] = []
    header_rows.extend(
        kv_pair(
            "NODE",
            style(node, C_INK, BOLD) + style(f" · up {get_uptime_short()}", C_ASH),
            "PWR",
            power_gauge,
            inner_width=inner,
        )
    )
    header_rows.append(
        kv_line("PATH", style(format_short_path(persisted.cwd), C_INK) + style(" · ", C_RULE) + _style_git(git_info))
    )
    print(
        render_box(
            "TALOS // MONITOR EN VIVO",
            header_rows,
            right_badge=_status_badge(service_state),
            footer_right=style("Ctrl+C salir", C_ASH) + style(" │ ", C_RULE) + style("talos abrir", C_BRONZE),
            width=w,
        ),
        flush=True,
    )

    current_run_key: tuple[int, str] | None = None
    seen_transcript_lines = 0
    last_activity = ""
    last_step = -1
    seen_actions: set[str] = set()
    announced_active = False
    tick = 0
    last_git_label = git_info.branch if git_info.is_repo else "sin git"

    try:
        while True:
            # Sondeo de disco cada 2 ticks (1.0s), ticker animado cada 0.5s.
            if tick % 2 == 0:
                now_state = store.load(PersistedState(cwd=default_workdir))
                if now_state.cwd != last_cwd:
                    g = get_git_info(now_state.cwd)
                    last_git_label = g.branch if g.is_repo else "sin git"
                    _tape_log(
                        style("▸ repo → ", C_BRONZE, BOLD)
                        + style(format_short_path(now_state.cwd), C_INK)
                        + style(" · ", C_RULE)
                        + _style_git(g)
                    )
                    last_cwd = now_state.cwd

                now_mode = (now_state.yolo_mode, now_state.agy_mode)
                if now_mode != last_mode:
                    _tape_log(style("▸ modo → ", C_BRONZE, BOLD) + _style_mode(now_state))
                    last_mode = now_mode

                active = active_store.read()
                if active is not None:
                    run_key = (active.pid, active.started_at)
                    if run_key != current_run_key:
                        current_run_key = run_key
                        seen_transcript_lines = 0
                        last_activity = ""
                        last_step = -1
                        seen_actions.clear()
                        announced_active = True
                        _print_active_header(active)

                    if active.step_count != last_step or active.current_activity != last_activity:
                        elapsed = _elapsed_since_iso(active.started_at)
                        _tape_log(
                            style(f"{elapsed:<7} ", C_ASH)
                            + style(f"paso {active.step_count:<3}", C_BRONZE)
                            + style(f" · {active.tool_calls_count} ops · ", C_ASH)
                            + style(active.current_activity, C_INK)
                        )
                        last_step = active.step_count
                        last_activity = active.current_activity

                    for action in active.recent_actions:
                        if action not in seen_actions:
                            seen_actions.add(action)
                            _tape_log("  " + style(action, C_PATINA))

                    if active.conversation_id:
                        tpath = _transcript_path(active.conversation_id)
                        if tpath.is_file():
                            try:
                                all_lines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
                                for raw_line in all_lines[seen_transcript_lines:]:
                                    formatted = _format_transcript_entry(raw_line)
                                    if formatted:
                                        _tape_log(formatted)
                                seen_transcript_lines = len(all_lines)
                            except OSError:
                                pass

                new_runs = _fetch_new_runs_since(history, last_seen_run_id)
                if new_runs:
                    for idx, rec in enumerate(new_runs):
                        was_announced = announced_active and idx == 0
                        _print_completed_run(rec, already_announced=was_announced)
                        last_seen_run_id = rec.id
                    current_run_key = None
                    announced_active = False
                    g = get_git_info(last_cwd)
                    last_git_label = g.branch if g.is_repo else "sin git"
                    if once:
                        return 0
                elif active is None and current_run_key is not None:
                    _tape_log(style("○ proceso finalizado", C_ASH))
                    current_run_key = None
                    announced_active = False
                    if once:
                        return 0
            else:
                active = active_store.read()

            # Barra viva inferior (sin ensuciar el scroll).
            frame = FRAMES[tick % len(FRAMES)]
            if active is not None:
                elapsed = _elapsed_since_iso(active.started_at)
                ticker = (
                    style(f"{frame} ", C_AMBER)
                    + style("● REC", C_AMBER, BOLD)
                    + style(f"  {elapsed} │ ", C_ASH)
                    + style(f"paso {active.step_count} · {active.tool_calls_count} ops", C_INK)
                    + style(" │ ", C_RULE)
                    + style(active.current_activity or "trabajando", C_BRONZE)
                )
            else:
                mode_tag = "YOLO" if last_mode[0] else (last_mode[1] or "SAFE").upper()
                branch_s = f" ({last_git_label})" if last_git_label != "sin git" else ""
                pulse = "○" if (tick // 2) % 2 == 0 else "◌"
                ticker = (
                    style(f"{pulse} STANDBY", C_ASH, BOLD)
                    + style(f"  {_now_clock()} │ ", C_RULE)
                    + style(f"{last_cwd.name}{branch_s}", C_INK)
                    + style(f" │ {mode_tag} │ esperando señal…", C_ASH)
                )
            write_inline_status(ticker)

            tick += 1
            time.sleep(0.5)
    except KeyboardInterrupt:
        clear_inline_status()
        print(
            style("■ MONITOR CERRADO", C_BRONZE, BOLD)
            + style(" · el servicio sigue activo en segundo plano.", C_ASH),
            flush=True,
        )
        return 0


def cmd_path() -> int:
    _env, _store, _history, _active, persisted = _load_runtime()
    print(str(persisted.cwd))
    return 0


def cmd_help() -> int:
    w = term_width()
    cmds = [
        ("talos", "Abre en Warp la última sesión interactiva de agy"),
        ("talos open [ID]", "Abre la sesión actual o la ejecución #ID"),
        ("talos diff [ID]", "Muestra git status + diffstat + patch con color"),
        ("talos watch", "Consola espejo continua en vivo (STANDBY / REC)"),
        ("talos watch --logs", "Logs crudos del servicio systemd (journalctl -f)"),
        ("talos status", "Panel de telemetría del nodo, repo, Git y energía"),
        ("talos log [N]", "Historial reciente de ejecuciones (talos.db)"),
        ("talos path", 'Imprime la ruta actual (ej. cd "$(talos path)")'),
    ]
    rows = [
        style(f"{cmd:<20}", C_BRONZE, BOLD) + style(desc, C_INK)
        for cmd, desc in cmds
    ]
    print(
        render_box(
            "TALOS // WARP CLI",
            rows,
            right_badge=format_badge("AURORA", C_ASH),
            width=w,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return cmd_open()

    cmd = args[0].lower()
    rest = args[1:]

    if cmd in {"-h", "--help", "help"}:
        return cmd_help()
    if cmd.isdigit():
        return cmd_open(run_id=int(cmd))
    if cmd == "open":
        force = "--force" in rest or "-f" in rest
        nums = [a for a in rest if a.isdigit()]
        return cmd_open(run_id=int(nums[0]) if nums else None, force=force)
    if cmd == "diff":
        nums = [a for a in rest if a.isdigit()]
        return cmd_diff(run_id=int(nums[0]) if nums else None)
    if cmd == "status":
        return cmd_status()
    if cmd in {"log", "history", "ls"}:
        limit = int(rest[0]) if (rest and rest[0].isdigit()) else 10
        return cmd_log(limit=limit)
    if cmd == "watch":
        return cmd_watch(
            force_logs=("--logs" in rest or "-l" in rest),
            once=("--once" in rest),
        )
    if cmd == "path":
        return cmd_path()

    print(style(f"× Subcomando desconocido: {cmd}", C_TERRA, BOLD), file=sys.stderr)
    return cmd_help() or 1


if __name__ == "__main__":
    raise SystemExit(main())
