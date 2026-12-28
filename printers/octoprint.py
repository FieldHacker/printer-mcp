"""OctoPrint backend (REST API with X-Api-Key). Works with .gcode files only.

Robustness: short timeouts for status, clear errors (Pi off, key rejected, printer not connected),
optional fallback_urls (e.g. "http://octopi.local") if the IP changes, and a `connect` action that
reconnects OctoPrint to the printer after the printer was switched off and on.
"""
from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from .base import Filament, PrintOptions, Printer, PrinterError, save_config_value, check_upload


class _NotReady(Exception):
    """HTTP 409: OctoPrint is up but the printer isn't connected/ready."""


class OctoPrintPrinter(Printer):
    kind = "octoprint"

    def __init__(self, name: str, cfg: dict[str, Any], config_path=None):
        super().__init__(name, cfg, config_path)
        for k in ("url", "api_key"):
            if not cfg.get(k):
                raise PrinterError(f"{name}: config.toml is missing `{k}`.")
        self.urls = [cfg["url"].rstrip("/")] + [u.rstrip("/") for u in cfg.get("fallback_urls", [])]
        self.url = self.urls[0]
        self.key = str(cfg["api_key"])

    def _req(self, method: str, path: str, body: bytes | None = None, ctype: str | None = None,
             timeout: float = 8, key: str | None = None) -> Any:
        last: Exception | None = None
        for base in [self.url] + [u for u in self.urls if u != self.url]:
            r = urllib.request.Request(base + path, data=body, method=method,
                                       headers={"X-Api-Key": key or self.key})
            if ctype:
                r.add_header("Content-Type", ctype)
            try:
                with urllib.request.urlopen(r, timeout=timeout) as resp:
                    raw = resp.read()
                self.url = base  # remember whichever address worked
                return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as e:
                if e.code == 409:
                    raise _NotReady() from None
                if e.code in (401, 403):
                    raise PrinterError(
                        f"{self.name}: OctoPrint rejected the API key ({e.code}). If OctoPrint was updated to 2.1+, "
                        f"the old global key no longer works: run `python server.py --octoprint-key {self.name}`.") from None
                if e.code == 404:
                    raise PrinterError(f"{self.name}: not found on OctoPrint ({path}).") from None
                detail = e.read().decode("utf-8", "replace")[:200]
                raise PrinterError(f"{self.name}: OctoPrint error {e.code}: {detail}") from None
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
                last = e
                continue
        raise PrinterError(
            f"{self.name}: can't reach OctoPrint at {self.url} ({getattr(last, 'reason', last)}). The Pi is probably "
            f"off or rebooting, or its IP changed.")

    def snapshot(self) -> bytes:
        url = self.cfg.get("snapshot_url")
        if not url:
            return super().snapshot()
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                data = r.read()
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
            raise PrinterError(f"{self.name}: camera snapshot failed ({getattr(e, 'reason', e)}). "
                               f"Ask the human whether the bed is clear.") from None
        if not data.startswith(b"\xff\xd8"):
            raise PrinterError(f"{self.name}: camera didn't return a JPEG. Ask the human whether the bed is clear.")
        return data

    def _post(self, path: str, data: dict, timeout: float = 10) -> Any:
        return self._req("POST", path, json.dumps(data).encode(), "application/json", timeout=timeout)

    def status(self) -> dict[str, Any]:
        try:
            p = self._req("GET", "/api/printer?exclude=sd")
        except _NotReady:
            return {"state": "Printer not connected to OctoPrint",
                    "hint": "Turn the printer on, then use control_print(action='connect')."}
        j = self._req("GET", "/api/job")
        t = p.get("temperature", {})
        tool, bed = t.get("tool0", {}), t.get("bed", {})
        prog = j.get("progress") or {}
        out = {
            "state": p.get("state", {}).get("text"),
            "job": ((j.get("job") or {}).get("file") or {}).get("name"),
            "progress_pct": round(prog["completion"]) if prog.get("completion") is not None else None,
            "remaining_min": round(prog["printTimeLeft"] / 60) if prog.get("printTimeLeft") else None,
            "nozzle_c": f'{round(tool.get("actual") or 0)}/{round(tool.get("target") or 0)}',
            "bed_c": f'{round(bed.get("actual") or 0)}/{round(bed.get("target") or 0)}',
            "note": f"using {self.url}" if self.url != self.urls[0] else None,
        }
        return {k: v for k, v in out.items() if v is not None}

    def health(self) -> dict[str, Any]:
        v = self._req("GET", "/api/version", timeout=5)
        s = self.status()
        return {"state": s.get("state"), "octoprint": v.get("server"), "url": self.url,
                **({"hint": s["hint"]} if "hint" in s else {})}

    def filaments(self) -> list[Filament]:
        # No AMS: report what's written in config.toml, e.g. filament = { material = "PLA", color = "#FF0000" }
        f = self.cfg.get("filament")
        if not f:
            return []
        return [Filament(slot="spool", tray_index=0, material=f.get("material"), color=f.get("color"), active=True)]

    def list_files(self) -> list[str]:
        d = self._req("GET", "/api/files/local?recursive=true", timeout=20)
        out: list[str] = []

        def walk(items):
            for i in items:
                if i.get("type") == "folder":
                    walk(i.get("children", []))
                elif i.get("path", "").lower().endswith(".gcode"):
                    out.append(i["path"])
        walk(d.get("files", []))
        return sorted(out)

    def upload(self, local_path: str, remote_name: str | None = None) -> str:
        if not os.path.isfile(local_path):
            raise PrinterError(f"File not found: {local_path}")
        remote = check_upload(local_path, remote_name)
        if not remote.lower().endswith(".gcode"):
            raise PrinterError(f"{self.name}: OctoPrint needs a .gcode file (got {remote}).")
        b = uuid.uuid4().hex
        with open(local_path, "rb") as fh:
            data = fh.read()
        body = (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{remote}"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{b}--\r\n".encode()
        try:
            r = self._req("POST", "/api/files/local", body, f"multipart/form-data; boundary={b}", timeout=300)
        except _NotReady:
            raise PrinterError(f"{self.name}: OctoPrint refused the upload (busy).") from None
        return (r.get("files", {}).get("local", {}) or {}).get("path", remote)

    def start_print(self, remote_name: str, opts: PrintOptions) -> dict[str, Any]:
        try:
            self._post(f"/api/files/local/{urllib.parse.quote(remote_name)}", {"command": "select", "print": True})
        except _NotReady:
            raise PrinterError(f"{self.name}: printer isn't ready (not connected, or already printing).") from None
        return self.status()

    def control(self, action: str) -> dict[str, Any]:
        try:
            if action == "connect":
                self._post("/api/connection", {"command": "connect", "autoconnect": True}, timeout=15)
                time.sleep(5)
                return self.status()
            cmds = {"pause": {"command": "pause", "action": "pause"},
                    "resume": {"command": "pause", "action": "resume"},
                    "stop": {"command": "cancel"}}
            if action not in cmds:
                raise PrinterError("For OctoPrint, action must be pause, resume, stop or connect.")
            self._post("/api/job", cmds[action])
        except _NotReady:
            raise PrinterError(f"{self.name}: nothing to {action} (no active print, or printer not connected).") from None
        return self.status()

    # ---------- API key migration (OctoPrint 2.1 drops the global key) ----------
    def obtain_app_key(self, wait_s: int = 180, log=print) -> str:
        """Get a per-user Application Key via OctoPrint's approval flow and save it to config.toml."""
        try:
            r = self._req("POST", "/plugin/appkeys/request", json.dumps({"app": "printer-mcp"}).encode(),
                          "application/json", timeout=10)
        except _NotReady:
            raise PrinterError("OctoPrint refused the key request.") from None
        token = r.get("app_token")
        if not token:
            raise PrinterError(f"Unexpected reply from OctoPrint: {r}")
        log(f"Open {self.url} in a browser, log in, and click ALLOW on the 'printer-mcp' access request.")
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            time.sleep(2)
            req = urllib.request.Request(f"{self.url}/plugin/appkeys/request/{token}")
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    if resp.status == 200:
                        key = json.loads(resp.read()).get("api_key")
                        if key:
                            self._req("GET", "/api/currentuser", key=key)  # verify it works
                            self.key = key
                            self.cfg["api_key"] = key
                            if not save_config_value(self.config_path, self.name, "api_key", key):
                                log("Couldn't save automatically; put this in config.toml as api_key: " + key)
                            return key
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    raise PrinterError("The request was denied or expired. Run the command again.") from None
            except OSError:
                pass
        raise PrinterError("Timed out waiting for approval in OctoPrint. Run the command again.")
