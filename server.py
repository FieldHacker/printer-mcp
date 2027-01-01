"""Printer MCP server: lets any AI client upload files to, start, and monitor 3D printers.

Command line (run with the .venv python):
  python server.py --check                 quick health check of every printer, no MCP needed
  python server.py --snapshot a1           save a camera photo to snapshot-<name>.jpg
  python server.py --octoprint-key ender   swap OctoPrint's global key for an Application Key
  python server.py                         run as an MCP server (stdio); AI clients start this themselves
"""
from __future__ import annotations

import concurrent.futures as cf
import os
import sys
import threading
import time
import tomllib
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))
from printers.base import PrintOptions, Printer, PrinterError  # noqa: E402
from printers.bambu import BambuPrinter  # noqa: E402
from printers.octoprint import OctoPrintPrinter  # noqa: E402
from printers.prusalink import PrusaLinkPrinter  # noqa: E402

BACKENDS: dict[str, type[Printer]] = {"bambu": BambuPrinter, "octoprint": OctoPrintPrinter,
                                      "prusalink": PrusaLinkPrinter}
CONFIG = Path(os.environ.get("PRINTER_MCP_CONFIG", Path(__file__).parent / "config.toml"))

_printers: dict[str, Printer] = {}
_broken: dict[str, str] = {}      # printer name -> config problem
_cfg_mtime: float | None = None
_load_lock = threading.Lock()
# States in which a new print may start (Bambu gcode_state, OctoPrint state text, PrusaLink state).
# Anything else is refused.
READY_STATES = {"IDLE", "FINISH", "FAILED", "OPERATIONAL", "READY", "FINISHED", "STOPPED"}


def _load(config_errors: list[str] | None = None) -> dict[str, Printer]:
    """Load config.toml, and reload it automatically when the file changes (new IP, key, printer...)."""
    global _cfg_mtime
    with _load_lock:
        if not CONFIG.exists():
            raise PrinterError(f"Missing {CONFIG}. Copy config.example.toml to config.toml and fill it in.")
        mtime = CONFIG.stat().st_mtime
        if _printers and mtime == _cfg_mtime:
            return _printers
        try:
            cfg = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            if _printers:  # keep the printers that work, so a slip in the file can't take away the stop button
                if config_errors is not None:
                    config_errors.append(f"config.toml has a typo: {e}")
                return _printers
            raise PrinterError(f"config.toml has a typo: {e}") from None
        new_cfg = cfg.get("printers", {})
        for name in list(_printers):
            if new_cfg.get(name) != _printers[name].cfg:
                _printers.pop(name).close()
        _broken.clear()
        for name, pc in new_cfg.items():
            if name in _printers:
                continue
            backend = BACKENDS.get(str(pc.get("type", "")).lower())
            if not backend:
                _broken[name] = f"unknown type {pc.get('type')!r} (use one of {list(BACKENDS)})"
                continue
            try:
                _printers[name] = backend(name, pc, CONFIG)
            except PrinterError as e:
                _broken[name] = str(e)
        _cfg_mtime = mtime
        return _printers


def _get(printer: str | None) -> Printer:
    ps = _load()
    if printer is None:
        if len(ps) == 1:
            return next(iter(ps.values()))
        raise PrinterError(f"Which printer? Choose one of {sorted(ps)}.")
    key = printer.strip().lower()
    for n, p in ps.items():
        if n.lower() == key:
            return p
    if printer in _broken:
        raise PrinterError(f"{printer}: {_broken[printer]}")
    raise PrinterError(f"No printer named {printer!r}. Configured: {sorted(ps)}.")


def check_all(timeout: float = 25) -> list[dict[str, Any]]:
    config_errors: list[str] = []
    ps = _load(config_errors)
    results: list[dict[str, Any]] = [{"name": n, "ok": False, "problem": msg} for n, msg in _broken.items()]
    results.extend({"name": "config.toml", "ok": False, "problem": msg} for msg in config_errors)

    def one(p: Printer) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            return {"name": p.name, "type": p.kind, "ok": True, **p.health(),
                    "ms": round((time.monotonic() - t0) * 1000)}
        except Exception as e:  # report, never crash
            return {"name": p.name, "type": p.kind, "ok": False, "problem": str(e) or type(e).__name__}

    ex = cf.ThreadPoolExecutor(max_workers=max(1, len(ps)))
    futs = {ex.submit(one, p): n for n, p in ps.items()}
    done, pending = cf.wait(futs, timeout=timeout)
    results += [f.result() for f in done]
    results += [{"name": futs[f], "ok": False, "problem": f"no answer within {timeout:.0f}s"} for f in pending]
    ex.shutdown(wait=False, cancel_futures=True)
    return sorted(results, key=lambda r: r["name"])


# ---------------- confirm step ----------------
PREVIEW_S = 600  # how long a preview can be confirmed
_previews: dict[str, float] = {}


def _confirmed(confirm: bool, *what: Any) -> bool:
    """True only for confirm=true on exactly what was previewed a moment ago. Each preview works once."""
    key = repr(what)
    shown = _previews.pop(key, None)
    if confirm and shown is not None and time.monotonic() - shown < PREVIEW_S:
        return True
    _previews[key] = time.monotonic()
    return False


# ---------------- MCP tools ----------------
def _build_mcp():
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    reads = ToolAnnotations(read_only_hint=True)
    moves = ToolAnnotations(destructive_hint=True)

    mcp = MCPServer("printers")

    @mcp.tool(annotations=reads)
    def list_printers() -> list[dict[str, str]]:
        """List configured printers (name and type)."""
        return [{"name": n, "type": p.kind} for n, p in _load().items()]

    @mcp.tool(annotations=reads)
    def check_printers() -> list[dict[str, Any]]:
        """Health check of every printer at once: reachable or not, current state, and what to fix if not.
        Use this first when something seems broken."""
        return check_all()

    @mcp.tool(annotations=reads)
    def printer_status(printer: str | None = None) -> dict[str, Any]:
        """Current state (such as IDLE, RUNNING, PRINTING, PAUSED, FINISH, FAILED), job, progress %, minutes left, layer, temps."""
        return _get(printer).status()

    @mcp.tool(annotations=reads)
    def loaded_filaments(printer: str | None = None) -> list[dict[str, Any]]:
        """Filament loaded in each AMS slot / external spool: material, color, remaining %, and the
        tray_index to use in start_print's ams_mapping."""
        return [f.to_dict() for f in _get(printer).filaments()]

    @mcp.tool(annotations=reads)
    def inspect_file(local_path: str) -> dict[str, Any]:
        """Read a local sliced .3mf. Each plate lists filaments with their IDs and, when
        available, the printer_model_id it was sliced for."""
        if not os.path.isfile(local_path):
            raise PrinterError(f"File not found: {local_path}")
        plates = []
        try:
            with zipfile.ZipFile(local_path) as z:
                try:
                    root = ET.fromstring(z.read("Metadata/slice_info.config"))
                except KeyError:
                    return {"error": "No slice info: export a *sliced* 3MF (File > Export plate sliced file) "
                                     "from Bambu Studio."}
        except zipfile.BadZipFile:
            raise PrinterError(f"{local_path} isn't a 3MF (zip) file.") from None
        for plate in root.findall("plate"):
            meta = {m.get("key"): m.get("value") for m in plate.findall("metadata")}
            fil = [{"id": int(f.get("id")), "type": f.get("type"), "color": f.get("color"),
                    "used_g": f.get("used_g")} for f in plate.findall("filament")]
            info = {"plate": int(meta.get("index", 0)),
                    "minutes": round(int(meta.get("prediction", 0) or 0) / 60),
                    "weight_g": meta.get("weight"), "filaments": fil}
            if model_id := meta.get("printer_model_id"):
                info["printer_model_id"] = model_id
            plates.append(info)
        return {"plates": plates}

    @mcp.tool(annotations=reads)
    def camera_snapshot(printer: str | None = None) -> list:
        """Take a photo from the printer's camera and look at it. Use it before every start_print to check
        the build plate yourself: it must be empty (no leftover print, tools, debris or loose filament) and
        the plate must be seated. Also handy for checking on a running print. If the printer has no camera,
        the photo fails, or it's too dark or unclear to judge, ask the human whether the bed is clear instead."""
        from mcp.server.mcpserver.utilities.types import Image
        p = _get(printer)
        return [f"{p.name} camera, {time.strftime('%H:%M:%S')}", Image(data=p.snapshot(), format="jpeg")]

    @mcp.tool(annotations=reads)
    def list_printer_files(printer: str | None = None) -> list[str]:
        """Printable files already on the printer's storage."""
        return _get(printer).list_files()

    @mcp.tool()
    def upload_file(local_path: str, printer: str | None = None, remote_name: str | None = None) -> str:
        """Upload a local sliced .3mf (Bambu), .gcode, or .bgcode (Prusa) to the printer. Returns the remote file name."""
        return _get(printer).upload(local_path, remote_name)

    @mcp.tool(annotations=moves)
    def start_print(remote_name: str, printer: str | None = None, plate: int = 1, use_ams: bool = True,
                    ams_mapping: list[int] | None = None, bed_leveling: bool = True, flow_calibration: bool = False,
                    vibration_calibration: bool = False, timelapse: bool = False, bed_type: str = "auto",
                    confirm: bool = False) -> dict[str, Any]:
        """Start printing a file already on the printer. ams_mapping: one entry per filament of the
        project, in filament id order (see inspect_file), each a tray_index from loaded_filaments, or -1 for a
        filament this plate doesn't use. E.g. [2] = filament 1 from AMS slot 3; [254] = external spool.
        The first call always returns a preview; calling again with the same arguments and confirm=true starts it.
        Only confirm after the human has explicitly approved
        this print, and the bed is clear: check that yourself with camera_snapshot first, and ask the human about
        the bed only if there's no camera or the photo doesn't settle it."""
        opts = PrintOptions(plate, use_ams, ams_mapping, bed_leveling, flow_calibration,
                            vibration_calibration, timelapse, bed_type)
        p = _get(printer)
        if not _confirmed(confirm, p.name, "start", remote_name, opts):
            return {"preview": True, "printer": p.name, "file": remote_name, "options": opts.__dict__,
                    "note": "Nothing sent. Check the plate is empty with camera_snapshot (ask the human only if "
                            "there's no usable camera), get the human's OK for this print, then call again with the same arguments and confirm=true."}
        st = p.status()
        state = str(st.get("state", "")).upper()
        if state not in READY_STATES:
            raise PrinterError(f"{p.name} isn't ready to start a print (state: {st.get('state')}). Not starting.")
        if st.get("stale_seconds") is not None:
            raise PrinterError(f"{p.name}: couldn't get a fresh status, so it's not safe to start. Try again shortly.")
        files = p.list_files()
        if remote_name not in files:
            raise PrinterError(f"{p.name}: no file named {remote_name!r} on the printer. Upload it first "
                               f"(files there: {files[:20]}).")
        return p.start_print(remote_name, opts)

    @mcp.tool(annotations=moves)
    def control_print(action: str, printer: str | None = None, confirm: bool = False) -> dict[str, Any]:
        """Pause, resume, or stop the current print, or (OctoPrint only) connect the printer after it was
        powered on. action: pause | resume | stop | connect. resume and stop first return a preview; ask the
        human, then call again with confirm=true. stop cancels the print for good; resume heats and moves."""
        action = action.strip().lower()
        p = _get(printer)
        if action in ("stop", "resume") and not _confirmed(confirm, p.name, action):
            note = ("Stopping cancels the print permanently." if action == "stop" else
                    "Resuming heats the printer and moves it.")
            return {"preview": True, "printer": p.name, "action": action,
                    "note": note + " Ask the human, then call again with confirm=true."}
        return p.control(action)

    return mcp


def _cli_check() -> int:
    res = check_all()
    for r in res:
        if r["ok"]:
            extra = ", ".join(f"{k}={v}" for k, v in r.items() if k not in ("name", "ok", "type"))
            print(f"OK    {r['name']:<8} {extra}")
        else:
            print(f"FAIL  {r['name']:<8} {r['problem']}")
    return 0 if all(r["ok"] for r in res) else 1


def _cli_octo_key(name: str) -> int:
    p = _get(name)
    if not isinstance(p, OctoPrintPrinter):
        print(f"{name} is not an OctoPrint printer.")
        return 1
    try:
        p.obtain_app_key()
    except PrinterError as e:
        print(f"FAILED: {e}")
        return 1
    print(f"Done: {name} now uses its own Application Key (saved in config.toml).")
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    try:
        if args[:1] == ["--check"]:
            sys.exit(_cli_check())
        if args[:1] == ["--snapshot"] and len(args) == 2:
            out = Path(__file__).parent / f"snapshot-{args[1]}.jpg"
            out.write_bytes(_get(args[1]).snapshot())
            print(f"Saved {out}")
            sys.exit(0)
        if args[:1] == ["--octoprint-key"] and len(args) == 2:
            sys.exit(_cli_octo_key(args[1]))
        if args:
            print(__doc__)
            sys.exit(2)
    except PrinterError as e:
        print(f"FAILED: {e}")
        sys.exit(1)
    _build_mcp().run()
