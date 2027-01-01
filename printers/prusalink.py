"""PrusaLink backend (API v1): Prusa MINI, MK4, XL, CORE One and others with PrusaLink on the local network.

Works with .gcode and .bgcode files in the top folder of the printer's storage. Sign-in is HTTP Digest as user "maker"
with the password from the printer's screen (Settings > Network > PrusaLink).
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .base import Filament, PrintOptions, Printer, PrinterError, check_upload


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib turns a redirected PUT or POST into a GET, so a command would look sent and do nothing."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


class _Refused(PrinterError):
    """HTTP 409: PrusaLink answered, but won't do that now."""


class _NotFound(PrinterError):
    """HTTP 404."""


class _NoAnswer(PrinterError):
    """A command went out and no answer came back, so it may have been carried out."""


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()


class PrusaLinkPrinter(Printer):
    kind = "prusalink"

    def __init__(self, name: str, cfg: dict[str, Any], config_path=None):
        super().__init__(name, cfg, config_path)
        for k in ("url", "password"):
            if not cfg.get(k):
                raise PrinterError(f"{name}: config.toml is missing `{k}`.")
        self.url = str(cfg["url"]).rstrip("/")
        self.user = str(cfg.get("username") or "maker")
        self.password = str(cfg["password"])
        self.storage = str(cfg.get("storage") or "usb").strip("/")
        self._challenge: dict[str, str] = {}

    # ---------- HTTP ----------
    def _authorization(self, c: dict[str, str], method: str, path: str) -> str:
        ha1 = _md5(f"{self.user}:{c.get('realm', '')}:{self.password}")
        ha2 = _md5(f"{method}:{path}")
        nonce = c.get("nonce", "")
        fields = {"username": self.user, "realm": c.get("realm", ""), "nonce": nonce, "uri": path}
        extra = ""
        if "auth" in c.get("qop", ""):
            cnonce = secrets.token_hex(8)
            fields["response"] = _md5(f"{ha1}:{nonce}:00000001:{cnonce}:auth:{ha2}")
            extra = f', qop=auth, nc=00000001, cnonce="{cnonce}"'
        else:
            fields["response"] = _md5(f"{ha1}:{nonce}:{ha2}")
        if c.get("opaque"):
            fields["opaque"] = c["opaque"]
        return "Digest " + ", ".join(f'{k}="{v}"' for k, v in fields.items()) + extra

    def _req(self, method: str, path: str, file: str | None = None, headers: dict[str, str] | None = None,
             timeout: float = 10) -> Any:
        for last_try in (False, True):
            r = urllib.request.Request(self.url + path, method=method,
                                       headers={"Accept": "application/json", **(headers or {})})
            challenge = self._challenge
            if challenge:
                r.add_header("Authorization", self._authorization(challenge, method, path))
            fh = open(file, "rb") if file else None
            try:
                if fh:
                    r.data = fh
                    r.add_header("Content-Length", str(os.path.getsize(file)))
                with _opener.open(r, timeout=timeout) as resp:
                    raw = resp.read()
                return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as e:
                offered = e.headers.get("WWW-Authenticate", "")
                if e.code == 401 and not last_try and offered.lower().startswith("digest "):
                    self._challenge = urllib.request.parse_keqv_list(urllib.request.parse_http_list(offered[7:]))
                    continue
                raise self._problem(e, path) from None
            except ValueError:
                raise PrinterError(f"{self.name}: {self.url} didn't answer like PrusaLink. Check `url` in "
                                   f"config.toml.") from None
            except (OSError, http.client.HTTPException) as e:
                # URLError with a refused or unknown address never got through. Anything else may have.
                reason = getattr(e, "reason", e)
                if method != "GET" and not file and not isinstance(reason, (ConnectionRefusedError,)):
                    raise _NoAnswer(f"{self.name}: PrusaLink didn't answer in time ({reason}). The command may still "
                                    f"have gone through: check the status before trying again.") from None
                if file:
                    raise PrinterError(f"{self.name}: the upload broke off ({reason}). Check the files on the printer "
                                       f"before trying again.") from None
                raise PrinterError(f"{self.name}: can't reach PrusaLink at {self.url} ({reason}). The printer is "
                                   f"probably off, or its IP changed (Settings > Network on its screen).") from None
            finally:
                if fh:
                    fh.close()
        raise AssertionError("unreachable")

    def _problem(self, e: urllib.error.HTTPError, path: str) -> PrinterError:
        try:
            raw = e.read().decode("utf-8", "replace")
        except (OSError, http.client.HTTPException):
            raw = ""
        try:
            detail = str(json.loads(raw).get("message") or "")
        except (ValueError, AttributeError):
            detail = ""
        why = f" ({detail[:200]})" if detail else ""
        if 300 <= e.code < 400:
            return PrinterError(f"{self.name}: PrusaLink redirected the request, so it was not carried out. Put the "
                                f"address it redirects to in config.toml.")
        if e.code == 401:
            return PrinterError(f"{self.name}: PrusaLink rejected the user name or password. The password is on the "
                                f"printer's screen under Settings > Network > PrusaLink.")
        if e.code == 403:
            return PrinterError(f"{self.name}: PrusaLink doesn't allow {path}{why}. If this is about files, check "
                                f"`storage` in config.toml.")
        if e.code == 404:
            return _NotFound(f"{self.name}: not found on the printer ({path}){why}.")
        if e.code == 409:
            return _Refused(f"{self.name}: the printer refused that now{why}.")
        if e.code == 507:
            return PrinterError(f"{self.name}: the printer's storage is full or can't be written{why}.")
        return PrinterError(f"{self.name}: PrusaLink error {e.code}{why}.")

    # ---------- reading ----------
    def status(self) -> dict[str, Any]:
        s = self._req("GET", "/api/v1/status")
        p, j = s.get("printer") or {}, s.get("job") or {}
        if not p.get("state"):
            raise PrinterError(f"{self.name}: PrusaLink sent no printer state.")
        out: dict[str, Any] = {"state": p["state"]}
        for key, part in (("nozzle_c", "nozzle"), ("bed_c", "bed")):
            if p.get(f"temp_{part}") is not None:
                out[key] = f'{round(p[f"temp_{part}"])}/{round(p.get(f"target_{part}") or 0)}'
        if j:
            if j.get("progress") is not None:
                out["progress_pct"] = round(j["progress"])
            if j.get("time_remaining"):
                out["remaining_min"] = round(j["time_remaining"] / 60)
            f = (self._req("GET", "/api/v1/job") or {}).get("file") or {}
            out["job"] = f.get("display_name") or f.get("name")
        return {k: v for k, v in out.items() if v is not None}

    def health(self) -> dict[str, Any]:
        v = self._req("GET", "/api/version", timeout=5)
        return {"state": self.status()["state"], "firmware": v.get("firmware"), "url": self.url}

    def filaments(self) -> list[Filament]:
        # PrusaLink doesn't say what is loaded: report what's written in config.toml, as for OctoPrint
        f = self.cfg.get("filament")
        if not f:
            return []
        return [Filament(slot="spool", tray_index=0, material=f.get("material"), color=f.get("color"), active=True)]

    def _files(self) -> dict[str, str]:
        """Long file name -> the short name (such as CUBE~1.GCO) that the printer uses for it."""
        d = self._req("GET", f"/api/v1/files/{self.storage}/", timeout=20)
        out = {}
        for c in d.get("children") or []:
            name = c.get("display_name") or c.get("name") or ""
            if c.get("type") != "FOLDER" and name.lower().endswith((".gcode", ".bgcode")):
                out[name] = c.get("name") or name
        return out

    def _path(self, name: str) -> str:
        return f"/api/v1/files/{self.storage}/{urllib.parse.quote(name, safe='')}"

    def list_files(self) -> list[str]:
        return sorted(self._files())

    # ---------- doing ----------
    def upload(self, local_path: str, remote_name: str | None = None) -> str:
        if not os.path.isfile(local_path):
            raise PrinterError(f"File not found: {local_path}")
        remote = check_upload(local_path, remote_name, (".gcode", ".bgcode"))
        # Look first. The printer refuses a name it has, or a sign-in that ran out, by hanging up in the middle of the
        # upload, and then its reason is lost. Listing the files checks the name and renews the sign-in.
        if remote.lower() in (n.lower() for n in self._files()):
            raise PrinterError(f"{self.name}: {remote!r} is already on the printer and was not replaced. Upload it "
                               f"under another name (remote_name).")
        self._req("PUT", self._path(remote), local_path,
                  {"Content-Type": "application/octet-stream", "Overwrite": "?0", "Print-After-Upload": "?0"}, 300)
        return remote

    def start_print(self, remote_name: str, opts: PrintOptions) -> dict[str, Any]:
        short = self._files().get(remote_name)
        if not short:
            raise PrinterError(f"{self.name}: no file named {remote_name!r} on the printer.")
        try:
            self._req("POST", self._path(short))
        except _NoAnswer:
            pass  # it may well be printing: look instead of reporting a failure that invites a second start
        s = self._watch(lambda state: state in ("PRINTING", "ATTENTION", "ERROR", "BUSY", "PAUSED"), (0, 2, 4, 8))
        return s if s.pop("followed") else {
            **s, "warning": "The start was sent, but the printer has not said yet that it began. Look at its status; "
                            "don't start it again."}

    def _watch(self, done, waits: tuple[int, ...]) -> dict[str, Any]:
        """The answer to a command only says it was taken. Look until the printer follows it; `followed` says if it did."""
        s: dict[str, Any] = {"state": "UNKNOWN"}
        for wait in waits:
            time.sleep(wait)
            try:
                s = self.status()
            except PrinterError:
                continue
            if done(s["state"]):
                return {**s, "followed": True}
        return {**s, "followed": False}

    def _job(self, action: str) -> int:
        job = self._req("GET", "/api/v1/job").get("id")
        if job is None:
            raise PrinterError(f"{self.name}: nothing to {action} (no active print).")
        return int(job)

    def _stop(self) -> dict[str, Any]:
        """Cancel until the printer takes it. Always the same job number, so a second try can't hit another print."""
        job, taken, last = self._job("stop"), False, None
        for _ in range(3):
            try:
                self._req("DELETE", f"/api/v1/job/{job}")
                taken = True
            except (_Refused, _NotFound) as e:  # also what an unanswered stop that worked leads to
                last = last or e
            except PrinterError as e:
                last = e
            # While it parks the head and cools down the printer still says PRINTING
            s = self._watch(lambda state: state in ("STOPPED", "IDLE", "READY", "FINISHED"), (0, 1, 2, 4))
            if s.pop("followed"):
                return s
            if taken:
                break
        if not taken:
            raise last
        return {**s, "warning": "The stop was sent, but the printer has not finished stopping yet. Check the status. If "
                                "it is still moving, stop it on its screen or switch it off."}

    def control(self, action: str) -> dict[str, Any]:
        if action == "stop":
            return self._stop()
        if action not in ("pause", "resume"):
            raise PrinterError("For PrusaLink, action must be pause, resume or stop.")
        self._req("PUT", f"/api/v1/job/{self._job(action)}/{action}")
        if action == "pause":
            s = self._watch(lambda state: state != "PRINTING", (0, 1, 2, 4))
            return s if s.pop("followed") else {
                **s, "warning": "The pause was sent, but the printer has not followed it yet. Check the status."}
        s = self._watch(lambda state: state != "PAUSED", (0, 1, 2, 4))
        return s if s.pop("followed") else {
            **s, "note": "The resume was sent. The printer says PAUSED until it has heated up again."}
