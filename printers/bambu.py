"""Bambu Lab LAN backend: MQTT (port 8883) for status/commands, implicit FTPS (port 990) for files.

Printer needs LAN Only mode; starting prints from third-party tools needs Developer Mode on current firmware.
Robustness: reuses one MQTT connection with auto-reconnect, short timeouts, clear errors, and if the
printer isn't at its configured IP it listens for the printer's own discovery broadcast (by serial),
switches to the new IP and saves it to config.toml.
"""
from __future__ import annotations

import ftplib
import json
import os
import socket
import ssl
import threading
import time
from typing import Any

import paho.mqtt.client as mqtt

from .base import Filament, PrintOptions, Printer, PrinterError, save_config_value, check_upload


def _deep_merge(dst: dict, src: dict) -> None:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _deep_merge(dst[k], v)
        else:
            dst[k] = v


def _merge_ams(old: Any, new: Any) -> Any:
    """AMS units and trays come as lists, and a change names only the unit or tray that changed. Join them by id,
    so the other slots are not forgotten. A tray that comes with nothing but its id was emptied."""
    if not isinstance(old, list) or not isinstance(new, list):
        return new
    have = {str(x.get("id")): x for x in old if isinstance(x, dict)}
    for x in new:
        if not isinstance(x, dict):
            continue
        key = str(x.get("id"))
        if key not in have or set(x) <= {"id", "state"}:
            have[key] = x
            continue
        tray = _merge_ams(have[key].get("tray"), x["tray"]) if "tray" in x else have[key].get("tray")
        have[key] = {**have[key], **x, **({"tray": tray} if tray is not None else {})}
    return [have[k] for k in sorted(have, key=lambda k: (len(k), k))]


class _ImplicitFTPS(ftplib.FTP_TLS):
    """Implicit TLS FTP with TLS session reuse on the data channel (Bambu requires both)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size

    def storbinary(self, cmd, fp, blocksize=32768, callback=None, rest=None):
        # Same as ftplib's, minus conn.unwrap(): Bambu's FTPS never answers the TLS close_notify,
        # so the unwrap hangs until timeout even though the upload finished.
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd, rest) as conn:
            while buf := fp.read(blocksize):
                conn.sendall(buf)
                if callback:
                    callback(buf)
        return self.voidresp()


def _ctx() -> ssl.SSLContext:
    c = ssl.create_default_context()
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE  # printer uses a self-signed cert
    return c


def discover_bambu(serial: str, timeout: float = 8.0) -> str | None:
    """Find a Bambu printer's IP by serial via its SSDP broadcasts (UDP 2021 / 1990). None if not seen."""
    msearch = (b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1990\r\nMAN: "ssdp:discover"\r\n'
               b"MX: 1\r\nST: urn:bambulab-com:device:3dprinter:1\r\n\r\n")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            s.bind(("", 2021))      # where printers broadcast NOTIFY
        except OSError:
            s.bind(("", 0))         # port busy (e.g. Bambu Studio open): still get unicast replies
        for dst in (("239.255.255.250", 1990), ("255.255.255.255", 2021), ("255.255.255.255", 1990)):
            try:
                s.sendto(msearch, dst)
            except OSError:
                pass
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            s.settimeout(left)
            try:
                data, addr = s.recvfrom(4096)
            except (socket.timeout, OSError):
                break
            text = data.decode("utf-8", "replace")
            if serial.lower() not in text.lower():
                continue
            for line in text.splitlines():
                k, _, v = line.partition(":")
                if k.strip().lower() == "location" and v.strip():
                    return v.strip().replace("http://", "").split("/")[0].split(":")[0]
            return addr[0]
    finally:
        s.close()
    return None


class BambuPrinter(Printer):
    kind = "bambu"

    def __init__(self, name: str, cfg: dict[str, Any], config_path=None):
        super().__init__(name, cfg, config_path)
        for k in ("host", "serial", "access_code"):
            if not cfg.get(k):
                raise PrinterError(f"{name}: config.toml is missing `{k}`.")
        self.host = cfg["host"]
        self.serial = cfg["serial"]
        self.code = str(cfg["access_code"])
        self._state: dict[str, Any] = {}
        self._state_lock = threading.Lock()
        self._net_lock = threading.RLock()  # connecting and sending; never held during an upload, so a stop gets through
        self._ask_lock = threading.RLock()  # one status question at a time
        self._got_full = threading.Event()
        self._client: mqtt.Client | None = None
        self._auth_error: str | None = None
        self._last_msg = 0.0
        self._last_full = 0.0   # time of the last full status push on the current connection (0 = none yet)
        self._seq = 0
        self._refused: str | None = None  # why the printer refused the last command

    # ---------- connection ----------
    def _drop_client(self) -> None:
        c, self._client = self._client, None
        if c:
            try:
                c.disconnect()
                c.loop_stop()
            except Exception:
                pass

    def close(self) -> None:
        self._drop_client()

    def _try_connect(self, host: str) -> mqtt.Client:
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"printer-mcp-{os.getpid()}-{id(self) % 10000}")
        c.username_pw_set("bblp", self.code)
        c.tls_set_context(_ctx())
        c.tls_insecure_set(True)
        c.connect_timeout = 5
        c.reconnect_delay_set(1, 30)
        connected = threading.Event()
        self._auth_error = None

        def on_connect(cl, _u, _f, rc, _p):
            if rc.is_failure:
                self._auth_error = str(rc)
                connected.set()
                return
            cl.subscribe(f"device/{self.serial}/report")
            connected.set()

        def on_message(_cl, _u, msg):
            try:
                data = json.loads(msg.payload)
            except ValueError:
                return
            p = data.get("print")
            if isinstance(p, dict):
                if str(p.get("result", "")).lower() in ("fail", "failed") and p.get("command") in self.COMMANDS:
                    self._refused = str(p.get("reason") or p.get("err_code") or "no reason given")
                    return
                # msg 1 is a push of only what changed. It must not pass for the full status that was asked for.
                full = p.get("command") == "push_status" and "gcode_state" in p and (not p.get("msg") or ("ams" in p and "nozzle_temper" in p))
                with self._state_lock:
                    ams, before = p.get("ams"), self._state.get("ams")
                    if not full and isinstance(ams, dict) and isinstance(before, dict) and "ams" in ams:
                        p = {**p, "ams": {**ams, "ams": _merge_ams(before.get("ams"), ams["ams"])}}
                    _deep_merge(self._state, p)
                    self._last_msg = time.time()
                if full:
                    self._last_full = time.time()
                    self._got_full.set()

        def on_disconnect(_cl, _u, _f, _rc, _p):
            self._last_full = 0.0  # deltas may have been missed; next status asks for a full push

        c.on_connect = on_connect
        c.on_message = on_message
        c.on_disconnect = on_disconnect
        try:
            c.connect(host, 8883, keepalive=30)
        except (OSError, ssl.SSLError) as e:
            raise ConnectionError(str(e) or type(e).__name__)
        c.loop_start()
        ok = connected.wait(8)
        if not ok or self._auth_error:
            c.loop_stop()
            try:
                c.disconnect()
            except Exception:
                pass
            if self._auth_error:
                raise PrinterError(
                    f"{self.name}: printer rejected the access code ({self._auth_error}). The code changes if "
                    f"refreshed on the printer: read it under Settings > WLAN and update access_code in config.toml.")
            raise ConnectionError("no MQTT handshake")
        return c

    def _connect(self) -> mqtt.Client:
        with self._net_lock:
            return self._connect_now()

    def _connect_now(self) -> mqtt.Client:
        c = self._client
        if c and c.is_connected():
            return c
        if c:  # auto-reconnect may be mid-way; give it a moment, else rebuild
            for _ in range(15):
                time.sleep(0.2)
                if c.is_connected():
                    return c
            self._drop_client()
        try:
            self._client = self._try_connect(self.host)
            return self._client
        except ConnectionError as first:
            new_ip = discover_bambu(self.serial)
            if new_ip and new_ip != self.host:
                try:
                    self._client = self._try_connect(new_ip)
                except ConnectionError:
                    pass
                else:
                    old, self.host = self.host, new_ip
                    self.cfg["host"] = new_ip  # so the config reload doesn't treat this as a new printer
                    saved = save_config_value(self.config_path, self.name, "host", new_ip)
                    self._ip_note = f"IP changed {old} -> {new_ip}" + (" (saved to config.toml)" if saved else "")
                    return self._client
            raise PrinterError(
                f"{self.name}: can't reach the printer at {self.host} ({first}). It's probably off, or its IP "
                f"changed and it didn't answer discovery. Check it's on and on Wi-Fi; the IP is under "
                f"Settings > WLAN on the printer.") from None

    COMMANDS = ("project_file", "gcode_file", "pause", "resume", "stop")

    def _check_refused(self) -> None:
        if self._refused:
            raise PrinterError(f"{self.name}: the printer refused the command ({self._refused}). On current firmware, "
                               f"turn on LAN Only mode and then Developer Mode on the printer.")

    def _publish(self, payload: dict) -> None:
        with self._net_lock:
            self._publish_now(payload)

    def _publish_now(self, payload: dict) -> None:
        self._seq += 1
        for v in payload.values():
            v["sequence_id"] = str(self._seq)
        data = json.dumps(payload)
        for attempt in (1, 2):
            c = self._connect()
            info = c.publish(f"device/{self.serial}/request", data)  # qos 0: the Bambu broker doesn't ack QoS 1
            if info.rc == mqtt.MQTT_ERR_NO_CONN and attempt == 1:
                # Connection dropped just before sending: nothing went out, so reconnecting and resending is safe.
                self._drop_client()
                continue
            try:
                info.wait_for_publish(5)
            except (RuntimeError, ValueError) as e:
                self._drop_client()
                raise PrinterError(f"{self.name}: lost connection while sending a command ({e}). Check the "
                                   f"printer's status before trying again.") from None
            if not info.is_published():
                self._drop_client()
                raise PrinterError(f"{self.name}: the command couldn't be sent in time. Check the printer's "
                                   f"status before trying again.")
            return

    # The printer pushes changes on its own while we're connected, so a full "pushall" is only needed
    # after (re)connecting or when nothing has arrived for a while. Frequent pushall can lag the printer.
    FULL_PUSH_MAX_AGE = 300  # s
    QUIET_MAX = 30           # s without any message before we ask again

    def _refresh(self, timeout: float = 8, *, force: bool = False) -> dict[str, Any]:
        with self._ask_lock:
            c = self._connect()
            now = time.time()
            if (not force and c.is_connected() and self._last_full and now - self._last_full < self.FULL_PUSH_MAX_AGE
                    and now - self._last_msg < self.QUIET_MAX):
                with self._state_lock:
                    return json.loads(json.dumps(self._state))
            self._got_full.clear()
            self._publish({"pushing": {"command": "pushall"}})
            fresh = self._got_full.wait(timeout)
            with self._state_lock:
                s = json.loads(json.dumps(self._state))
                age = time.time() - self._last_msg if self._last_msg else None
        if not s:
            raise PrinterError(f"{self.name}: connected, but the printer sent no status within {timeout:.0f}s. "
                               f"It may be busy or rebooting; try again in a minute.")
        if not fresh:
            s["_stale_s"] = round(age) if age is not None else None
        return s

    # ---------- interface ----------
    def status(self) -> dict[str, Any]:
        s = self._refresh()
        out = {
            "state": s.get("gcode_state"),
            "job": s.get("subtask_name"),
            "progress_pct": s.get("mc_percent"),
            "remaining_min": s.get("mc_remaining_time"),
            "layer": f'{s.get("layer_num")}/{s.get("total_layer_num")}' if s.get("total_layer_num") else None,
            "nozzle_c": f'{round(s.get("nozzle_temper") or 0)}/{round(s.get("nozzle_target_temper") or 0)}',
            "bed_c": f'{round(s.get("bed_temper") or 0)}/{round(s.get("bed_target_temper") or 0)}',
            "error_code": s.get("print_error") or None,
            "hms_errors": len(s["hms"]) if s.get("hms") else None,
            "wifi": s.get("wifi_signal"),
            "note": getattr(self, "_ip_note", None),
            "stale_seconds": s.get("_stale_s"),
        }
        return {k: v for k, v in out.items() if v is not None}

    def health(self) -> dict[str, Any]:
        s = self.status()
        return {"state": s.get("state"), "host": self.host, **({"note": s["note"]} if "note" in s else {})}

    def filaments(self) -> list[Filament]:
        s = self._refresh()
        ams = s.get("ams") or {}
        tray_now = str(ams.get("tray_now", ""))
        out: list[Filament] = []
        for unit in ams.get("ams") or []:
            uid = int(unit.get("id", 0))
            for t in unit.get("tray") or []:
                tid = int(t.get("id", 0))
                idx = uid * 4 + tid
                col = t.get("tray_color")
                rem = t.get("remain")
                out.append(Filament(
                    slot=f"AMS{uid}-{tid + 1}",
                    tray_index=idx,
                    material=t.get("tray_type") or None,
                    color=f"#{col[:6]}" if col else None,
                    name=t.get("tray_sub_brands") or None,
                    remaining_pct=rem if isinstance(rem, int) and rem >= 0 else None,
                    active=tray_now == str(idx),
                ))
        vt = s.get("vt_tray")
        if isinstance(vt, dict) and vt.get("tray_type"):
            col = vt.get("tray_color")
            out.append(Filament(slot="external", tray_index=254, material=vt.get("tray_type"),
                                color=f"#{col[:6]}" if col else None, name=vt.get("tray_sub_brands") or None,
                                active=tray_now in ("254", "255")))
        return out

    def _ftp(self) -> _ImplicitFTPS:
        try:
            self._connect()  # resolves IP changes before FTP
            f = _ImplicitFTPS(context=_ctx(), timeout=20)
            f.connect(self.host, 990)
            f.login("bblp", self.code)
            f.prot_p()
            return f
        except ftplib.error_perm as e:
            raise PrinterError(f"{self.name}: file access refused ({e}). Check the access code.") from None
        except (OSError, ssl.SSLError) as e:
            raise PrinterError(f"{self.name}: can't open printer storage at {self.host} ({e}). "
                               f"Is the SD card / storage inserted?") from None

    def snapshot(self) -> bytes:
        """A1/P1 LAN camera: TLS on port 6000, 80-byte auth packet, then 16-byte header + JPEG frames."""
        import struct
        self._connect()  # resolves IP changes
        auth = struct.pack("<IIII", 0x40, 0x3000, 0, 0) + b"bblp".ljust(32, b"\0") + self.code.encode().ljust(32, b"\0")
        try:
            with socket.create_connection((self.host, 6000), timeout=10) as raw,                     _ctx().wrap_socket(raw, server_hostname=self.host) as s:
                s.sendall(auth)

                def recv(n: int) -> bytes:
                    buf = b""
                    while len(buf) < n:
                        chunk = s.recv(n - len(buf))
                        if not chunk:
                            raise ConnectionError("camera closed the connection")
                        buf += chunk
                    return buf

                size = struct.unpack("<I", recv(16)[:4])[0]
                if not 0 < size < 5_000_000:
                    raise ConnectionError(f"bad frame size {size}")
                data = recv(size)
        except (OSError, ssl.SSLError, ConnectionError) as e:
            raise PrinterError(f"{self.name}: camera snapshot failed ({e}). The camera may be off in the printer's "
                               f"settings. Ask the human whether the bed is clear.") from None
        if not data.startswith(b"\xff\xd8"):
            raise PrinterError(f"{self.name}: camera sent no JPEG (wrong access code?). Ask the human whether the bed is clear.")
        return data

    def list_files(self) -> list[str]:
        with self.lock, self._ftp() as f:
            try:
                names = f.nlst()
            except (OSError, ssl.SSLError, ftplib.Error) as e:
                raise PrinterError(f"{self.name}: couldn't list the files on the printer ({e}). "
                                   f"Is the SD card / storage inserted?") from None
        return sorted(n for n in names if n.lower().endswith((".3mf", ".gcode")))

    def upload(self, local_path: str, remote_name: str | None = None) -> str:
        if not os.path.isfile(local_path):
            raise PrinterError(f"File not found: {local_path}")
        remote = check_upload(local_path, remote_name)
        size = os.path.getsize(local_path)
        with self.lock, self._ftp() as f, open(local_path, "rb") as fh:
            try:
                f.storbinary(f"STOR {remote}", fh)
            except (OSError, ssl.SSLError, ftplib.Error) as e:
                raise PrinterError(f"{self.name}: upload of {remote} failed ({e}). The copy on the printer may be "
                                   f"incomplete; upload it again before printing.") from None
            try:
                got = f.size(remote)
            except (OSError, ssl.SSLError, ftplib.Error):
                got = None  # server may not support SIZE; nothing to compare
            if got is not None and got != size:
                raise PrinterError(f"{self.name}: upload of {remote} is incomplete ({got} of {size} bytes). "
                                   f"Upload it again before printing.")
        return remote

    READY = ("IDLE", "FINISH", "FAILED")

    def start_print(self, remote_name: str, o: PrintOptions) -> dict[str, Any]:
        use_ams, mapping = o.use_ams, o.ams_mapping
        if mapping and all(t < 0 or t >= 254 for t in mapping):
            use_ams, mapping = False, [-1] * len(mapping)  # the external spool is not an AMS slot
        with self.lock:
            self._refused = None
            if remote_name.lower().endswith(".gcode"):
                self._publish({"print": {"command": "gcode_file", "param": remote_name}})
            else:
                cmd = {
                    "command": "project_file",
                    "param": f"Metadata/plate_{o.plate}.gcode",
                    "url": f"file:///sdcard/{remote_name}",
                    "subtask_name": os.path.splitext(remote_name)[0],
                    "project_id": "0", "profile_id": "0", "task_id": "0", "subtask_id": "0", "md5": "",
                    "timelapse": o.timelapse,
                    "bed_type": o.bed_type,
                    "bed_levelling": o.bed_leveling,
                    "bed_leveling": o.bed_leveling,
                    "flow_cali": o.flow_calibration,
                    "vibration_cali": o.vibration_calibration,
                    "layer_inspect": False,
                    "use_ams": use_ams,
                }
                if mapping is not None:
                    cmd["ams_mapping"] = mapping
                self._publish({"print": cmd})
        # The command is out. Nothing below may look like a failed start, or the job gets sent again.
        return self._settle(lambda s: str(s.get("state")).upper() not in self.READY, 20,
                            "The start was sent, but the printer has not said yet that it began. Look at its status; don't start it again.")

    def _settle(self, done, wait: float, otherwise: str) -> dict[str, Any]:
        """Watch the status until done(status), and say so honestly if that doesn't happen in time."""
        deadline = time.monotonic() + wait
        s: dict[str, Any] = {"state": "UNKNOWN"}
        while True:
            time.sleep(self.POLL)
            self._check_refused()
            try:
                s = self.status()
                if s.get("stale_seconds") is None and done(s):
                    return s
            except PrinterError:
                pass
            if time.monotonic() >= deadline:
                return {**s, "warning": otherwise}

    POLL = 1.0  # s

    def control(self, action: str) -> dict[str, Any]:
        if action not in ("pause", "resume", "stop"):
            raise PrinterError("For a Bambu printer, action must be pause, resume or stop.")
        # Not under self.lock: an upload can hold that for minutes, and a stop must not wait for it.
        goal = {"pause": lambda s: str(s.get("state")).upper() != "RUNNING",
                "resume": lambda s: str(s.get("state")).upper() != "PAUSE",
                "stop": lambda s: str(s.get("state")).upper() in self.READY}[action]
        tries = 3 if action == "stop" else 1  # the printer never confirms a command, and stopping twice does no harm
        for n in range(1, tries + 1):
            self._refused = None
            try:
                self._publish({"print": {"command": action, "param": ""}})
            except PrinterError:
                if n == tries:
                    raise
                continue
            s = self._settle(goal, 8, f"The {action} was sent, but the printer has not followed it yet." +
                             (" If it is still moving, stop it on its screen or switch it off." if action == "stop" else ""))
            if "warning" not in s:
                break
        return s
