"""Common printer interface. Each backend (Bambu, OctoPrint, ...) implements this."""
from __future__ import annotations

import os
import re
import stat
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError


class PrinterError(ToolError):
    """A clear, human-readable problem (printer off, bad key, ...). Shown to the AI/user as-is."""


@dataclass
class PrintOptions:
    plate: int = 1                      # 3MF plate number
    use_ams: bool = True
    ams_mapping: list[int] | None = None  # one entry per filament in the file; tray index, 254/255 = external spool
    bed_leveling: bool = True
    flow_calibration: bool = False
    vibration_calibration: bool = False
    timelapse: bool = False
    bed_type: str = "auto"


@dataclass
class Filament:
    slot: str            # e.g. "AMS0-1" or "external"
    tray_index: int      # value to use in ams_mapping
    material: str | None = None
    color: str | None = None   # #RRGGBB
    name: str | None = None
    remaining_pct: int | None = None
    active: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


def save_config_value(config_path: Path | None, printer: str, key: str, value: str) -> bool:
    """Update `key = "..."` inside [printers.<printer>] in config.toml, keeping comments. Returns True if saved."""
    if not config_path or not config_path.exists():
        return False
    text = config_path.read_text(encoding="utf-8")
    sec = re.search(rf"^\[printers\.{re.escape(printer)}\]\s*$", text, re.M)
    if not sec:
        return False
    nxt = re.search(r"^\[", text[sec.end():], re.M)
    end = sec.end() + (nxt.start() if nxt else len(text) - sec.end())
    body = text[sec.end():end]
    line = re.compile(rf'^(\s*{re.escape(key)}\s*=\s*)"[^"\n]*"', re.M)
    if not line.search(body):
        return False
    body = line.sub(lambda m: f'{m.group(1)}"{value}"', body, count=1)
    # Other processes read this file at any moment, so they must never see half of it.
    tmp = config_path.with_name(f"{config_path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text[:sec.end()] + body + text[end:], encoding="utf-8")
        os.chmod(tmp, stat.S_IMODE(config_path.stat().st_mode))
        os.replace(tmp, config_path)
    except OSError:      # Windows refuses while another process has it open; the old address stays, which is harmless
        tmp.unlink(missing_ok=True)
        return False
    return True


def check_upload(local_path: str, remote_name: str | None, allowed: tuple[str, ...] = (".gcode", ".3mf")) -> str:
    """Only sliced print files leave this computer, under a plain file name. Returns the name on the printer."""
    remote = remote_name or os.path.basename(local_path)
    for n in (local_path, remote):
        if not n.lower().endswith(allowed):
            raise PrinterError(f"Only {' and '.join(allowed)} files can be uploaded (got {os.path.basename(n)}).")
    if re.search(r'[\x00-\x1f"/\\]', remote):
        raise PrinterError("The name on the printer must be a plain file name.")
    return remote


class Printer(ABC):
    kind: str = "generic"

    def __init__(self, name: str, cfg: dict[str, Any], config_path: Path | None = None):
        self.name = name
        self.cfg = cfg
        self.config_path = config_path
        self.lock = threading.RLock()  # one operation per printer at a time

    def health(self) -> dict[str, Any]:
        """Quick reachability check. Backends may override with something cheaper."""
        return self.status()

    @abstractmethod
    def status(self) -> dict[str, Any]: ...

    @abstractmethod
    def filaments(self) -> list[Filament]: ...

    @abstractmethod
    def list_files(self) -> list[str]: ...

    @abstractmethod
    def upload(self, local_path: str, remote_name: str | None = None) -> str: ...

    @abstractmethod
    def start_print(self, remote_name: str, opts: PrintOptions) -> dict[str, Any]: ...

    @abstractmethod
    def control(self, action: str) -> dict[str, Any]:
        """action: pause | resume | stop (| connect for OctoPrint)"""

    def snapshot(self) -> bytes:
        """One JPEG frame from the printer's camera. Raises PrinterError if it has none."""
        raise PrinterError(f"{self.name} has no camera configured. Ask the human whether the bed is clear.")

    def close(self) -> None:
        """Release connections (called when config changes)."""
