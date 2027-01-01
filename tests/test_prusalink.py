"""PrusaLink against a fake Prusa printer: the real server over MCP, and the backend by itself. No printer needed.

The fake copies how Prusa's own firmware (Prusa-Firmware-Buddy, lib/WUI) answers: Digest sign-in without qop, sign-ins
that run out, short 8.3 file names beside the long ones, 409 with the reason, 204 where there is nothing to say.
"""
import asyncio
import hashlib
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from printers.base import PrinterError, PrintOptions  # noqa: E402
from printers.prusalink import PrusaLinkPrinter  # noqa: E402

PASSWORD = "made-up"
JOB = 42


def md5(text):
    return hashlib.md5(text.encode()).hexdigest()


class FakePrusa(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self, code=200, data=None, **headers):
        raw = b"" if data is None else json.dumps(data).encode()
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        if code != 204:
            self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def refuse(self, code, title, message=""):
        self.close_connection = True
        self.reply(code, {"title": f"{code}: {title}", "message": message}, Connection="close")

    def signed_in(self, w):
        head = self.headers.get("Authorization", "")
        f = urllib.request.parse_keqv_list(urllib.request.parse_http_list(head[7:])) if head else {}
        ha2 = md5(f"{self.command}:{self.path}")
        ha1 = md5(f"maker:Printer API:{PASSWORD}")
        qop = w.get("qop")
        middle = f"{f.get('nc')}:{f.get('cnonce')}:{qop}:" if qop else ""
        return f.get("nonce") == w["nonce"] and f.get("response") == md5(f"{ha1}:{w['nonce']}:{middle}{ha2}")

    def handle_request(self):
        w = self.server.world
        if not self.signed_in(w):
            extra = f', qop="{w["qop"]}"' if w.get("qop") else ""
            self.close_connection = True
            return self.reply(401, {}, Connection="close",
                              WWW_Authenticate=f'Digest realm="Printer API", nonce="{w["nonce"]}", stale=false{extra}')
        path = urllib.parse.unquote(self.path)
        if self.command != "GET":
            w["sent"].append(f"{self.command} {path}")
        files = f"/api/v1/files/{w['storage']}/"
        busy = w["state"] in ("PRINTING", "PAUSED", "ATTENTION")
        if self.command == "GET":
            if path == "/api/version":
                return self.reply(data={"api": "2.0.0", "text": "PrusaLink", "firmware": "6.4.0"})
            if path == "/api/v1/status":
                if w["aborting"]:
                    w["aborting"] -= 1
                    if not w["aborting"]:
                        w["state"] = "STOPPED"
                return self.reply(data={"printer": {"state": w["state"], "temp_nozzle": 24.6, "target_nozzle": 0.0,
                                                    "temp_bed": 60.2, "target_bed": 60.0},
                                        **({"job": {"id": JOB, "progress": 12.4, "time_remaining": 600}} if busy else {})})
            if path == "/api/v1/job":
                return self.reply(data={"id": JOB, "file": {"name": "X~1.GCO", "display_name": w["job"]}}) if busy \
                    else self.reply(204)
            if path == files:
                return self.reply(data={"type": "FOLDER", "children": [{"name": "OLD", "type": "FOLDER", "display_name": "old"}] + [
                    {"name": short, "type": "PRINT_FILE", "display_name": name} for name, short in w["files"].items()]})
            if path.startswith("/api/v1/files/"):
                return self.refuse(403, "Forbidden")
        if self.command == "PUT" and path.startswith(files):
            name = path[len(files):]
            if name in w["files"]:
                return self.refuse(409, "Conflict", "File already exists")
            w["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            w["files"][name] = f"{name[:4].upper()}~1.{'BGC' if name.endswith('.bgcode') else 'GCO'}"
            if self.headers.get("Print-After-Upload") != "?0":
                w["state"] = "PRINTING"
            return self.reply(201)
        if self.command == "POST" and path.startswith(files):
            long = {short: name for name, short in w["files"].items()}.get(path[len(files):])
            if not long:
                return self.refuse(404, "Not Found")
            if busy:
                return self.refuse(409, "Conflict")
            w["state"], w["job"] = "PRINTING", long
            return None if w["mute"] else self.reply(204)
        if path.startswith("/api/v1/job/") and path.split("/")[4] != str(JOB):
            return self.refuse(404, "Not Found")
        if path == f"/api/v1/job/{JOB}/pause" and w["state"] == "PRINTING":
            w["state"] = "PAUSED"
            return self.reply(204)
        if path == f"/api/v1/job/{JOB}/resume" and w["state"] == "PAUSED":
            w["state"] = "PRINTING"
            return self.reply(204)
        if self.command == "DELETE" and busy:
            w["aborting"] = w["abort_looks"]
            return None if w["mute"] else self.reply(204)
        return self.refuse(409, "Conflict")

    def answer(self):
        self.handle_request()
        if self.server.world["mute"] and self.command in ("POST", "DELETE"):
            self.close_connection = True  # did it, and hung up without a word

    do_GET = do_PUT = do_POST = do_DELETE = answer

    def log_message(self, *args):
        pass


class PrusaLinkTest(unittest.TestCase):
    def setUp(self):
        self.world = {"state": "IDLE", "job": None, "files": {}, "sent": [], "nonce": "00000001", "storage": "usb",
                      "aborting": 0, "abort_looks": 1, "mute": False, "body": None}
        web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakePrusa)
        web.daemon_threads = True
        web.world = self.world
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        self.url = f"http://127.0.0.1:{web.server_port}"
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.cube = self.dir / "small cube.gcode"
        self.cube.write_bytes(b"G28\n")  # bytes, so Windows keeps the line ending

    def printer(self, **cfg):
        return PrusaLinkPrinter("prusa", {"url": self.url, "password": PASSWORD, **cfg})

    def no_waiting(self):
        patch = mock.patch("printers.prusalink.time.sleep")
        patch.start()
        self.addCleanup(patch.stop)

    def test_whole_print_over_mcp(self):
        config = self.dir / "config.toml"
        config.write_text(f'[printers.prusa]\ntype = "prusalink"\nurl = "{self.url}"\npassword = "{PASSWORD}"\n')
        asyncio.run(asyncio.wait_for(self._drive(str(config)), 60))

    async def _drive(self, config):
        env = {**os.environ, "PRINTER_MCP_CONFIG": config, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()

            async def call(tool, **args):
                result = await session.call_tool(tool, args)
                # one reply line per item, as compact JSON
                return result.is_error, " ".join(c.text.replace('": ', '":') for c in result.content)

            failed, text = await call("check_printers")
            self.assertIn('"firmware":"6.4.0"', text)
            self.assertIn('"ok":true', text)
            self.assertEqual(await call("upload_file", local_path=str(self.cube)), (False, "small cube.gcode"))
            self.assertEqual(self.world["body"], b"G28\n")
            self.assertEqual(await call("list_printer_files"), (False, "small cube.gcode"))
            self.assertEqual(self.world["state"], "IDLE")  # uploading never starts

            sent = list(self.world["sent"])
            start = {"remote_name": "small cube.gcode", "confirm": True}
            self.assertIn('"preview"', (await call("start_print", **start))[1])
            self.assertEqual(self.world["sent"], sent)  # a preview sends nothing
            failed, text = await call("start_print", **start)
            self.assertFalse(failed, text)
            self.assertIn('"job":"small cube.gcode"', text)
            self.assertEqual(self.world["sent"][-1], "POST /api/v1/files/usb/SMAL~1.GCO")

            await call("start_print", **start)
            failed, text = await call("start_print", **start)
            self.assertTrue(failed)
            self.assertIn("isn't ready", text)
            self.assertIn("PAUSED", (await call("control_print", action="pause"))[1])
            self.assertIn('"preview"', (await call("control_print", action="stop", confirm=True))[1])
            self.assertEqual(self.world["state"], "PAUSED")
            self.assertIn("STOPPED", (await call("control_print", action="stop", confirm=True))[1])

            # STOPPED is a state a new print may start from
            await call("start_print", **start)
            self.assertIn("PRINTING", (await call("start_print", **start))[1])

    def test_reading_sends_no_command(self):
        p = self.printer()
        self.assertEqual(p.status(), {"state": "IDLE", "nozzle_c": "25/0", "bed_c": "60/60"})
        self.assertEqual(p.health()["firmware"], "6.4.0")
        self.assertEqual((p.list_files(), p.filaments()), ([], []))
        self.assertEqual(self.world["sent"], [])

    def test_sign_in_that_ran_out_is_renewed(self):
        p = self.printer()
        p.status()
        self.world["nonce"] = "00000002"
        big = self.dir / "big.bgcode"
        big.write_bytes(b"x" * 3_000_000)  # refused halfway if it went out with the old sign-in
        p.upload(str(big))
        self.assertEqual(len(self.world["body"]), 3_000_000)
        self.world["nonce"] = "00000003"
        self.assertEqual(p.list_files(), ["big.bgcode"])

    def test_sign_in_with_qop(self):
        self.world["qop"] = "auth"
        self.assertEqual(self.printer().status()["state"], "IDLE")

    def test_problems_say_what_to_fix(self):
        for cfg, words in (({"password": "wrong"}, "Settings > Network > PrusaLink"), ({"storage": "sd"}, "`storage`"),
                           ({"url": "http://127.0.0.1:9"}, "can't reach PrusaLink")):
            with self.subTest(cfg), self.assertRaisesRegex(PrinterError, words):
                self.printer(**cfg).list_files()
        with self.assertRaisesRegex(PrinterError, "missing `password`"):
            PrusaLinkPrinter("prusa", {"url": self.url})
        with self.assertRaisesRegex(PrinterError, "nothing to stop"):
            self.printer().control("stop")

    def test_upload_takes_only_print_files_and_replaces_nothing(self):
        p = self.printer()
        for name in ("secrets.txt", "plate.3mf"):
            (self.dir / name).write_text("x")
            with self.assertRaisesRegex(PrinterError, "Only .gcode and .bgcode"):
                p.upload(str(self.dir / name))
        p.upload(str(self.cube))
        with self.assertRaisesRegex(PrinterError, "already on the printer"):
            p.upload(str(self.cube), "Small Cube.gcode")  # the USB stick doesn't tell capitals apart
        self.assertEqual(len(self.world["sent"]), 1)

    def test_a_start_without_an_answer_is_not_sent_twice(self):
        self.no_waiting()
        p = self.printer()
        p.upload(str(self.cube))
        self.world["mute"] = True
        self.assertEqual(p.start_print("small cube.gcode", PrintOptions())["state"], "PRINTING")
        self.assertEqual(sum(s.startswith("POST") for s in self.world["sent"]), 1)

    def test_stop_waits_for_the_printer(self):
        self.no_waiting()
        p = self.printer()
        self.world.update(state="PRINTING", job="small cube.gcode", abort_looks=3)  # parking the head first
        self.assertEqual(p.control("stop")["state"], "STOPPED")
        self.world.update(state="PRINTING", mute=True, abort_looks=2)
        self.assertEqual(p.control("stop")["state"], "STOPPED")
        self.world.update(state="PRINTING", mute=False, abort_looks=99, aborting=0)
        self.assertIn("switch it off", p.control("stop")["warning"])

    def test_resume(self):
        self.no_waiting()
        self.world.update(state="PAUSED", job="small cube.gcode")
        self.assertEqual(self.printer().control("resume")["state"], "PRINTING")
        with self.assertRaisesRegex(PrinterError, "refused that now"):
            self.printer().control("resume")


if __name__ == "__main__":
    unittest.main()
