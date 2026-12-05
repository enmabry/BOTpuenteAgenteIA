"""Persistent state (`state.json`), execution audit log (`sqlite3`), and host/Git inspection.

Deliberately decoupled from Telegram so the exact same layer can back both
the Telegram control panel and a future local web dashboard (e.g. FastAPI).
"""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from agy_bridge import VALID_MODES

AHEAD_RE = re.compile(r"ahead (\d+)")
BEHIND_RE = re.compile(r"behind (\d+)")


@dataclass
class PersistedState:
    """Durable bot state saved atomically to `state.json`."""

    cwd: Path
    yolo_mode: bool = False
    agy_mode: str | None = None
    agy_model: str | None = None
    persona_enabled: bool = True
    yolo_confirm: bool = True
    conversations_by_dir: dict[str, str] = field(default_factory=dict)
    panel_chat_id: int | None = None
    panel_message_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cwd": str(self.cwd),
            "yolo_mode": self.yolo_mode,
            "agy_mode": self.agy_mode,
            "agy_model": self.agy_model,
            "persona_enabled": self.persona_enabled,
            "yolo_confirm": self.yolo_confirm,
            "conversations_by_dir": dict(self.conversations_by_dir),
            "panel_chat_id": self.panel_chat_id,
            "panel_message_id": self.panel_message_id,
        }


class StateStore:
    """Atomic JSON persistence for `PersistedState`."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def load(self, defaults: PersistedState) -> PersistedState:
        with self._lock:
            if not self.path.is_file():
                return defaults
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return defaults
            if not isinstance(raw, dict):
                return defaults

            cwd = defaults.cwd
            raw_cwd = raw.get("cwd")
            if isinstance(raw_cwd, str) and raw_cwd.strip():
                candidate = Path(raw_cwd).expanduser()
                if candidate.is_dir():
                    cwd = candidate.resolve()

            raw_mode = raw.get("agy_mode")
            agy_mode = raw_mode if (isinstance(raw_mode, str) and raw_mode in VALID_MODES) else None

            raw_model = raw.get("agy_model")
            agy_model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None

            raw_convs = raw.get("conversations_by_dir")
            conversations: dict[str, str] = {}
            if isinstance(raw_convs, dict):
                for key, value in raw_convs.items():
                    if isinstance(key, str) and isinstance(value, str) and key.strip() and value.strip():
                        conversations[key] = value.strip()

            panel_chat_id = raw.get("panel_chat_id")
            panel_message_id = raw.get("panel_message_id")
            if not isinstance(panel_chat_id, int) or isinstance(panel_chat_id, bool):
                panel_chat_id = None
            if not isinstance(panel_message_id, int) or isinstance(panel_message_id, bool):
                panel_message_id = None

            return PersistedState(
                cwd=cwd,
                yolo_mode=bool(raw.get("yolo_mode", defaults.yolo_mode)),
                agy_mode=agy_mode,
                agy_model=agy_model,
                persona_enabled=bool(raw.get("persona_enabled", defaults.persona_enabled)),
                yolo_confirm=bool(raw.get("yolo_confirm", defaults.yolo_confirm)),
                conversations_by_dir=conversations,
                panel_chat_id=panel_chat_id,
                panel_message_id=panel_message_id,
            )

    def save(self, state: PersistedState) -> None:
        payload = json.dumps(state.to_dict(), indent=2, ensure_ascii=False) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_name(f"{self.path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, self.path)
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise


@dataclass
class ActiveRun:
    """Live snapshot of an in-flight headless `agy` task for `talos watch` / `talos status`."""

    pid: int
    node_name: str
    cwd: str
    repo_name: str
    git_branch: str
    mode: str
    model: str | None
    prompt: str
    started_at: str
    conversation_id: str | None = None
    step_count: int = 0
    tool_calls_count: int = 0
    current_activity: str = "iniciando agy"
    recent_actions: list[str] = field(default_factory=list)
    files_modified: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "node_name": self.node_name,
            "cwd": self.cwd,
            "repo_name": self.repo_name,
            "git_branch": self.git_branch,
            "mode": self.mode,
            "model": self.model,
            "prompt": self.prompt,
            "started_at": self.started_at,
            "conversation_id": self.conversation_id,
            "step_count": self.step_count,
            "tool_calls_count": self.tool_calls_count,
            "current_activity": self.current_activity,
            "recent_actions": list(self.recent_actions),
            "files_modified": list(self.files_modified),
        }


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class ActiveRunStore:
    """Atomic tracker (`active_run.json`) for the currently executing `agy` process."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def write(self, run: ActiveRun) -> None:
        payload = json.dumps(run.to_dict(), indent=2, ensure_ascii=False) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_name(f"{self.path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                os.replace(tmp_path, self.path)
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

    def clear(self) -> None:
        with self._lock:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass

    def read(self) -> ActiveRun | None:
        with self._lock:
            if not self.path.is_file():
                return None
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None
        if not isinstance(raw, dict):
            return None
        pid = raw.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or not _pid_is_alive(pid):
            return None
        return ActiveRun(
            pid=pid,
            node_name=str(raw.get("node_name") or ""),
            cwd=str(raw.get("cwd") or ""),
            repo_name=str(raw.get("repo_name") or ""),
            git_branch=str(raw.get("git_branch") or ""),
            mode=str(raw.get("mode") or ""),
            model=raw.get("model") if isinstance(raw.get("model"), str) else None,
            prompt=str(raw.get("prompt") or ""),
            started_at=str(raw.get("started_at") or ""),
            conversation_id=raw.get("conversation_id") if isinstance(raw.get("conversation_id"), str) else None,
            step_count=int(raw.get("step_count") or 0),
            tool_calls_count=int(raw.get("tool_calls_count") or 0),
            current_activity=str(raw.get("current_activity") or ""),
            recent_actions=[str(x) for x in (raw.get("recent_actions") or []) if isinstance(x, str)],
            files_modified=[str(x) for x in (raw.get("files_modified") or []) if isinstance(x, str)],
        )


@dataclass(frozen=True)
class RunRecord:
    """One recorded headless `agy` execution stored in SQLite."""

    id: int
    created_at: str
    node_name: str
    cwd: str
    repo_name: str
    git_branch: str
    mode: str
    model: str | None
    resume: bool
    prompt: str
    status: str
    returncode: int
    elapsed_sec: float
    step_count: int
    tool_calls_count: int
    files_modified: list[str]
    commands_count: int
    total_tokens: int | None
    conversation_id: str | None
    output_excerpt: str


class ExecutionHistory:
    """Lightweight SQLite audit log (`talos.db`) for all agent runs."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock:
            existed = self.db_path.exists()
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS runs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        created_at TEXT NOT NULL,
                        node_name TEXT NOT NULL,
                        cwd TEXT NOT NULL,
                        repo_name TEXT NOT NULL,
                        git_branch TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        model TEXT,
                        resume INTEGER NOT NULL,
                        prompt TEXT NOT NULL,
                        status TEXT NOT NULL,
                        returncode INTEGER NOT NULL,
                        elapsed_sec REAL NOT NULL,
                        step_count INTEGER NOT NULL,
                        tool_calls_count INTEGER NOT NULL,
                        files_modified TEXT NOT NULL,
                        commands_count INTEGER NOT NULL,
                        total_tokens INTEGER,
                        conversation_id TEXT,
                        output_excerpt TEXT NOT NULL
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_cwd ON runs(cwd)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(created_at DESC)")
            if not existed and self.db_path.exists():
                try:
                    os.chmod(self.db_path, 0o600)
                except OSError:
                    pass

    def record_run(
        self,
        *,
        node_name: str,
        cwd: Path,
        git_branch: str,
        mode: str,
        model: str | None,
        resume: bool,
        prompt: str,
        status: str,
        returncode: int,
        elapsed_sec: float,
        step_count: int,
        tool_calls_count: int,
        files_modified: list[str],
        commands_count: int,
        total_tokens: int | None,
        conversation_id: str | None,
        output_excerpt: str,
    ) -> int:
        created_at = datetime.now().astimezone().isoformat(timespec="seconds")
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO runs (
                        created_at, node_name, cwd, repo_name, git_branch, mode, model,
                        resume, prompt, status, returncode, elapsed_sec, step_count,
                        tool_calls_count, files_modified, commands_count, total_tokens,
                        conversation_id, output_excerpt
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        created_at,
                        node_name,
                        str(cwd),
                        cwd.name or str(cwd),
                        git_branch,
                        mode,
                        model,
                        1 if resume else 0,
                        prompt[:2000],
                        status,
                        returncode,
                        round(elapsed_sec, 2),
                        step_count,
                        tool_calls_count,
                        json.dumps(files_modified, ensure_ascii=False),
                        commands_count,
                        total_tokens,
                        conversation_id,
                        output_excerpt[:1000],
                    ),
                )
                return int(cur.lastrowid or 0)

    def recent_runs(self, limit: int = 8, cwd: Path | None = None) -> list[RunRecord]:
        safe_limit = max(1, min(limit, 50))
        with self._lock:
            with self._connect() as conn:
                if cwd is not None:
                    rows = conn.execute(
                        "SELECT * FROM runs WHERE cwd = ? ORDER BY id DESC LIMIT ?",
                        (str(cwd), safe_limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM runs ORDER BY id DESC LIMIT ?",
                        (safe_limit,),
                    ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def get_run(self, run_id: int) -> RunRecord | None:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return self._row_to_record(row) if row is not None else None

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> RunRecord:
        try:
            files = json.loads(row["files_modified"])
            if not isinstance(files, list):
                files = []
        except json.JSONDecodeError:
            files = []
        return RunRecord(
            id=int(row["id"]),
            created_at=str(row["created_at"]),
            node_name=str(row["node_name"]),
            cwd=str(row["cwd"]),
            repo_name=str(row["repo_name"]),
            git_branch=str(row["git_branch"]),
            mode=str(row["mode"]),
            model=row["model"],
            resume=bool(row["resume"]),
            prompt=str(row["prompt"]),
            status=str(row["status"]),
            returncode=int(row["returncode"]),
            elapsed_sec=float(row["elapsed_sec"]),
            step_count=int(row["step_count"]),
            tool_calls_count=int(row["tool_calls_count"]),
            files_modified=[str(f) for f in files],
            commands_count=int(row["commands_count"]),
            total_tokens=row["total_tokens"],
            conversation_id=row["conversation_id"],
            output_excerpt=str(row["output_excerpt"]),
        )


@dataclass(frozen=True)
class GitInfo:
    """Snapshot of Git repository branch and working tree cleanliness."""

    is_repo: bool
    branch: str = ""
    dirty_count: int = 0
    ahead: int = 0
    behind: int = 0

    @property
    def summary(self) -> str:
        if not self.is_repo:
            return "sin git"
        parts = [f"{self.dirty_count} cambios" if self.dirty_count else "limpio"]
        if self.ahead:
            parts.append(f"↑{self.ahead}")
        if self.behind:
            parts.append(f"↓{self.behind}")
        return f"{self.branch} ({' · '.join(parts)})"


def get_node_name(configured: str | None = None) -> str:
    if configured and configured.strip():
        return configured.strip()
    return socket.gethostname()


def get_uptime_short(proc_uptime: Path = Path("/proc/uptime")) -> str:
    """Read Linux host uptime without spawning subprocesses."""
    try:
        seconds = int(float(proc_uptime.read_text(encoding="utf-8").split()[0]))
    except (OSError, ValueError, IndexError):
        return "?"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days}d {hours:02d}h"
    if hours > 0:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m"


def format_short_path(path: Path) -> str:
    """Render path with `~` prefix when inside `$HOME` for compact mobile display."""
    home = Path.home().resolve()
    resolved = path.resolve()
    try:
        rel = resolved.relative_to(home)
        return "~" if str(rel) == "." else f"~/{rel}"
    except ValueError:
        return str(resolved)


def list_projects(repos_root: Path) -> list[Path]:
    """List non-hidden project directories under `repos_root` sorted by name."""
    if not repos_root.is_dir():
        return []
    try:
        dirs = [
            entry.resolve()
            for entry in repos_root.iterdir()
            if entry.is_dir() and not entry.name.startswith(".")
        ]
    except OSError:
        return []
    return sorted(dirs, key=lambda p: p.name.lower())


def _parse_branch_header(header_line: str, cwd: Path, timeout_sec: float) -> tuple[str, int, int]:
    header = header_line[2:].strip() if header_line.startswith("##") else header_line.strip()
    ahead = 0
    behind = 0

    bracket_idx = header.rfind("[")
    if bracket_idx != -1 and header.endswith("]"):
        meta = header[bracket_idx + 1 : -1]
        m_ahead = AHEAD_RE.search(meta)
        m_behind = BEHIND_RE.search(meta)
        if m_ahead:
            ahead = int(m_ahead.group(1))
        if m_behind:
            behind = int(m_behind.group(1))
        header = header[:bracket_idx].strip()

    for prefix in ("No commits yet on ", "Initial commit on "):
        if header.startswith(prefix):
            return header[len(prefix) :].strip(), ahead, behind

    if header.startswith("HEAD (no branch)"):
        try:
            sha = subprocess.check_output(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=cwd,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=timeout_sec,
            ).strip()
            return f"HEAD@{sha}" if sha else "HEAD", ahead, behind
        except Exception:
            return "HEAD", ahead, behind

    branch = header.split("...", 1)[0].strip()
    return branch or "HEAD", ahead, behind


def get_git_info(cwd: Path, timeout_sec: float = 3.0) -> GitInfo:
    """Inspect current Git branch and dirty count quickly without blocking the event loop."""
    if not cwd.is_dir():
        return GitInfo(is_repo=False)
    try:
        out = subprocess.check_output(
            ["git", "status", "--porcelain=v1", "--branch"],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout_sec,
        )
    except Exception:
        return GitInfo(is_repo=False)

    lines = [line for line in out.splitlines() if line.strip()]
    if not lines:
        return GitInfo(is_repo=True, branch="HEAD", dirty_count=0)

    branch, ahead, behind = _parse_branch_header(lines[0], cwd, timeout_sec)
    dirty_count = max(0, len(lines) - 1)
    return GitInfo(
        is_repo=True,
        branch=branch,
        dirty_count=dirty_count,
        ahead=ahead,
        behind=behind,
    )


def get_git_report(cwd: Path, timeout_sec: float = 4.0) -> str:
    """Return a compact zero-token `git status -sb` + `git diff --stat` report."""
    info = get_git_info(cwd, timeout_sec=timeout_sec)
    if not info.is_repo:
        return f"{format_short_path(cwd)}\n(no es un repositorio Git)"

    sections: list[str] = []
    try:
        status_out = subprocess.check_output(
            ["git", "status", "-sb"],
            cwd=cwd,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout_sec,
        ).strip()
        if status_out:
            sections.append(status_out)
    except Exception as exc:
        sections.append(f"error git status: {exc}")

    try:
        diff_stat = subprocess.check_output(
            ["git", "diff", "--stat"],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout_sec,
        ).strip()
        if diff_stat:
            sections.append("— unstaged —\n" + diff_stat)
    except Exception:
        pass

    try:
        staged_stat = subprocess.check_output(
            ["git", "diff", "--cached", "--stat"],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout_sec,
        ).strip()
        if staged_stat:
            sections.append("— staged —\n" + staged_stat)
    except Exception:
        pass

    return "\n\n".join(sections) or "(árbol limpio)"
