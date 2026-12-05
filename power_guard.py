"""System sleep inhibitor (`systemd-inhibit`) and laptop power status helpers."""

from __future__ import annotations

import atexit
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

VALID_INHIBIT_PARTS = frozenset({"idle", "sleep", "handle-lid-switch", "shutdown"})

AWAKE_PRESETS: dict[str, str] = {
    "on": "idle:sleep",
    "sleep": "idle:sleep",
    "lid": "idle:sleep:handle-lid-switch",
}


@dataclass(frozen=True)
class PowerStatus:
    """Snapshot of AC / battery state from `/sys/class/power_supply`."""

    battery_percent: int | None = None
    battery_status: str | None = None
    ac_online: bool | None = None

    def format_short(self) -> str:
        if self.battery_percent is not None:
            icon = "🔌" if self.ac_online else "🔋"
            state_map = {
                "Charging": "cargando",
                "Discharging": "en batería",
                "Full": "completa",
                "Not charging": "enchufado",
            }
            detail = state_map.get(self.battery_status or "", "")
            if not detail and self.ac_online is not None:
                detail = "enchufado" if self.ac_online else "en batería"
            suffix = f" ({detail})" if detail else ""
            return f"{icon} {self.battery_percent}%{suffix}"
        if self.ac_online is True:
            return "🔌 Enchufado"
        if self.ac_online is False:
            return "🔋 En batería"
        return "⚡ Energía desconocida"


def normalize_inhibit_what(raw_what: str) -> str:
    """Validate and normalize a colon-separated `systemd-inhibit --what` value."""
    parts: list[str] = []
    for token in raw_what.strip().lower().split(":"):
        token = token.strip()
        if not token:
            continue
        if token not in VALID_INHIBIT_PARTS:
            allowed = ", ".join(sorted(VALID_INHIBIT_PARTS))
            raise ValueError(
                f"Valor inválido en KEEP_AWAKE_WHAT: {token!r}. Permitidos: {allowed}."
            )
        if token not in parts:
            parts.append(token)
    if not parts:
        raise ValueError("KEEP_AWAKE_WHAT no puede estar vacío.")
    return ":".join(parts)


def read_power_status(sysfs_root: Path = Path("/sys/class/power_supply")) -> PowerStatus:
    """Read laptop battery percentage and AC online status from Linux sysfs."""
    if not sysfs_root.is_dir():
        return PowerStatus()

    battery_percent: int | None = None
    battery_status: str | None = None
    ac_online: bool | None = None

    try:
        entries = sorted(sysfs_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return PowerStatus()

    for entry in entries:
        if not entry.is_dir():
            continue
        supply_type = _read_sysfs_text(entry / "type")
        if supply_type == "Battery" and battery_percent is None:
            raw_cap = _read_sysfs_text(entry / "capacity")
            if raw_cap and raw_cap.isdigit():
                battery_percent = int(raw_cap)
            battery_status = _read_sysfs_text(entry / "status") or None
        elif supply_type == "Mains":
            raw_online = _read_sysfs_text(entry / "online")
            if raw_online in {"0", "1"}:
                if raw_online == "1":
                    ac_online = True
                elif ac_online is None:
                    ac_online = False

    return PowerStatus(
        battery_percent=battery_percent,
        battery_status=battery_status,
        ac_online=ac_online,
    )


def _read_sysfs_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


class PowerGuard:
    """Manages a pipe-backed `systemd-inhibit ... cat` lock.

    Because `cat` blocks on `stdin` until EOF, closing `stdin` releases the
    inhibitor instantaneously, and even a hard crash / SIGKILL of the Python
    process causes the OS to close the pipe so no inhibitor lock can ever leak.
    """

    def __init__(self, who: str = "BOTpuenteAgenteIA") -> None:
        self._who = who
        self._proc: subprocess.Popen[bytes] | None = None
        self._what: str | None = None
        atexit.register(self.disable)

    @staticmethod
    def is_available() -> bool:
        return bool(shutil.which("systemd-inhibit") and shutil.which("cat"))

    @property
    def is_active(self) -> bool:
        if self._proc is None:
            return False
        if self._proc.poll() is not None:
            self._cleanup_dead()
            return False
        return True

    @property
    def current_what(self) -> str | None:
        return self._what if self.is_active else None

    def enable(
        self,
        what: str = "idle:sleep",
        why: str = "Bot de Telegram activo para ejecutar agy",
    ) -> tuple[bool, str]:
        """Acquire (or update) a `systemd-inhibit` block lock."""
        try:
            normalized = normalize_inhibit_what(what)
        except ValueError as exc:
            return False, str(exc)

        if not self.is_available():
            return False, "`systemd-inhibit` no está disponible en este sistema."

        if self.is_active and self._what == normalized:
            return True, f"Anti-reposo ya estaba activo ({normalized})."

        if self.is_active:
            self.disable()

        cmd = [
            shutil.which("systemd-inhibit") or "systemd-inhibit",
            f"--what={normalized}",
            f"--who={self._who}",
            f"--why={why}",
            "--mode=block",
            shutil.which("cat") or "cat",
        ]

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            return False, f"No se pudo lanzar systemd-inhibit: {exc}"

        # Comprobación breve por si logind/polkit rechaza el inhibidor de inmediato.
        time.sleep(0.15)
        if proc.poll() is not None:
            err = ""
            if proc.stderr is not None:
                try:
                    err = proc.stderr.read().decode("utf-8", errors="replace").strip()
                except OSError:
                    pass
                proc.stderr.close()
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            return False, err or f"systemd-inhibit salió con código {proc.returncode}."

        self._proc = proc
        self._what = normalized
        return True, f"Anti-reposo activado ({normalized})."

    def disable(self) -> bool:
        """Release the active `systemd-inhibit` lock if present."""
        proc = self._proc
        was_active = proc is not None and proc.poll() is None
        self._proc = None
        self._what = None

        if proc is None:
            return False

        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass

        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

        return was_active

    def _cleanup_dead(self) -> None:
        proc = self._proc
        self._proc = None
        self._what = None
        if proc is None:
            return
        for pipe in (proc.stdin, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
