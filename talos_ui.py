"""Brutalist-classical / analog-instrument ANSI UI primitives for the `talos` Warp CLI.

Zero third-party dependencies. Automatically adapts to terminal width,
respects `NO_COLOR` / non-TTY pipes, and computes true display widths so
box borders never misalign.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import unicodedata

from power_guard import PowerStatus

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# Paleta sobria: papel/hueso, bronce oxidado, ceniza, salvia y terracota.
RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"

C_INK = "\x1b[38;2;234;227;210m"      # hueso / papel cálido
C_BRONZE = "\x1b[38;2;200;162;90m"    # bronce oxidado (Talos)
C_AMBER = "\x1b[38;2;216;166;87m"     # ámbar analógico (REC / Δ)
C_PATINA = "\x1b[38;2;126;168;132m"   # verde salvia / pátina (OK)
C_TERRA = "\x1b[38;2;204;107;91m"     # terracota (error / YOLO)
C_ASH = "\x1b[38;2;128;124;116m"      # ceniza / metadatos
C_RULE = "\x1b[38;2;88;85;79m"        # grafito / líneas de caja

FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


def use_color(stream=None) -> bool:
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("CLICOLOR_FORCE") not in (None, "", "0"):
        return True
    target = sys.stdout if stream is None else stream
    try:
        return bool(target.isatty())
    except Exception:
        return False


def style(text: str, *codes: str, color: bool | None = None) -> str:
    enabled = use_color() if color is None else color
    if not enabled or not codes or not text:
        return text
    return f"{''.join(codes)}{text}{RESET}"


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    ea = unicodedata.east_asian_width(ch)
    return 2 if ea in ("W", "F") else 1


def vis_len(text: str) -> int:
    """Return terminal column width ignoring ANSI escape sequences."""
    return sum(_char_width(ch) for ch in strip_ansi(text))


def clip_plain(text: str, max_cols: int) -> str:
    """Truncate plain text cleanly to fit within `max_cols` terminal cells."""
    if max_cols <= 0:
        return ""
    if vis_len(text) <= max_cols:
        return text
    if max_cols == 1:
        return "…"
    out: list[str] = []
    width = 0
    for ch in text:
        cw = _char_width(ch)
        if width + cw > max_cols - 1:
            break
        out.append(ch)
        width += cw
    return "".join(out).rstrip() + "…"


def pad_vis(text: str, target_cols: int) -> str:
    """Right-pad a possibly ANSI-styled string to exact visual width."""
    deficit = target_cols - vis_len(text)
    if deficit <= 0:
        return text
    return text + (" " * deficit)


def term_width(min_cols: int = 58, max_cols: int = 94) -> int:
    cols = shutil.get_terminal_size(fallback=(84, 24)).columns
    return max(min_cols, min(cols, max_cols))


def format_power_meter(power: PowerStatus, *, color: bool | None = None) -> str:
    """Render a tactile 10-cell monochrome/bronze analog VU battery gauge."""
    if power.battery_percent is None:
        if power.ac_online is True:
            return style("AC · RED", C_PATINA, color=color)
        if power.ac_online is False:
            return style("BAT", C_AMBER, color=color)
        return style("N/A", C_ASH, color=color)

    pct = max(0, min(100, power.battery_percent))
    filled = round(pct / 10)
    bar_fill = "█" * filled
    bar_empty = "░" * (10 - filled)

    if power.ac_online:
        bar_tone = C_PATINA
        tag = "AC"
    elif pct <= 20:
        bar_tone = C_TERRA
        tag = "BAT"
    elif pct <= 45:
        bar_tone = C_AMBER
        tag = "BAT"
    else:
        bar_tone = C_BRONZE
        tag = "BAT"

    gauge = (
        style("[", C_RULE, color=color)
        + style(bar_fill, bar_tone, color=color)
        + style(bar_empty, C_RULE, color=color)
        + style("]", C_RULE, color=color)
    )
    pct_str = style(f"{pct:>3d}%", C_INK, color=color)
    tag_str = style(tag, C_PATINA if power.ac_online else C_ASH, color=color)
    return f"{gauge} {pct_str} {tag_str}"


def format_badge(label: str, tone: str, *, color: bool | None = None) -> str:
    return (
        style("[", C_RULE, color=color)
        + style(label, tone, BOLD, color=color)
        + style("]", C_RULE, color=color)
    )


def render_box(
    title: str,
    body_lines: list[str],
    *,
    right_badge: str = "",
    footer_right: str = "",
    width: int | None = None,
    accent: str = C_BRONZE,
    color: bool | None = None,
) -> str:
    """Render a pixel-aligned Swiss-brutalist framed card."""
    w = term_width() if width is None else width
    inner = max(20, w - 4)  # "│ " + content + " │"

    # Top border: ┌─ TITLE ────── [BADGE] ─┐
    left_head = style("┌─ ", C_RULE, color=color) + style(title, accent, BOLD, color=color) + " "
    if right_badge:
        right_head = " " + right_badge + style(" ─┐", C_RULE, color=color)
    else:
        right_head = style("─┐", C_RULE, color=color)
    fill_top = max(1, w - vis_len(left_head) - vis_len(right_head))
    top_line = left_head + style("─" * fill_top, C_RULE, color=color) + right_head

    # Body lines
    rendered_body: list[str] = []
    vbar = style("│", C_RULE, color=color)
    for line in body_lines:
        if line == "---":
            rendered_body.append(f"{vbar} {style('─' * inner, C_RULE, color=color)} {vbar}")
            continue
        cur_w = vis_len(line)
        if cur_w > inner:
            # Si excede el ancho interno, recortamos texto plano de forma segura.
            line = style(clip_plain(strip_ansi(line), inner), C_INK, color=color)
        rendered_body.append(f"{vbar} {pad_vis(line, inner)} {vbar}")

    # Bottom border: └─────────────── FOOTER ─┘
    if footer_right:
        left_foot = style("└─", C_RULE, color=color)
        right_foot = " " + footer_right + style(" ─┘", C_RULE, color=color)
        fill_bot = max(1, w - vis_len(left_foot) - vis_len(right_foot))
        bot_line = left_foot + style("─" * fill_bot, C_RULE, color=color) + right_foot
    else:
        bot_line = style("└" + "─" * (w - 2) + "┘", C_RULE, color=color)

    return "\n".join([top_line, *rendered_body, bot_line])


def kv_line(label: str, value: str, *, label_width: int = 7, color: bool | None = None) -> str:
    return style(f"{label:<{label_width}}", C_ASH, color=color) + value


def kv_pair(
    left_label: str,
    left_val: str,
    right_label: str,
    right_val: str,
    *,
    inner_width: int,
    color: bool | None = None,
) -> list[str]:
    """Render two key-value pairs side-by-side when wide enough, or stacked on narrow panes."""
    if inner_width < 66:
        return [
            kv_line(left_label, left_val, color=color),
            kv_line(right_label, right_val, color=color),
        ]
    split = inner_width // 2 + 2
    left_part = kv_line(left_label, left_val, color=color)
    if vis_len(left_part) >= split - 1:
        return [
            left_part,
            kv_line(right_label, right_val, color=color),
        ]
    right_part = kv_line(right_label, right_val, label_width=6, color=color)
    return [pad_vis(left_part, split) + right_part]


def section_rule(title: str = "", *, width: int | None = None, color: bool | None = None) -> str:
    w = term_width() if width is None else width
    if not title:
        return style("─" * w, C_RULE, color=color)
    head = style("── ", C_RULE, color=color) + style(title, C_BRONZE, BOLD, color=color) + " "
    rem = max(2, w - vis_len(head))
    return head + style("─" * rem, C_RULE, color=color)


def clear_inline_status(stream=None) -> None:
    target = sys.stdout if stream is None else stream
    try:
        if target.isatty():
            target.write("\r\x1b[2K")
            target.flush()
    except Exception:
        pass


def write_inline_status(text: str, stream=None) -> None:
    """Update a single non-scrolling status bar at the bottom of Warp."""
    target = sys.stdout if stream is None else stream
    try:
        if not target.isatty():
            return
        max_cols = max(40, shutil.get_terminal_size(fallback=(84, 24)).columns - 1)
        if vis_len(text) > max_cols:
            text = style(clip_plain(strip_ansi(text), max_cols), C_ASH)
        target.write(f"\r\x1b[2K{text}")
        target.flush()
    except Exception:
        pass
