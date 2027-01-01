"""The confirm step: one call, even with confirm=true, must never reach the printer."""
import asyncio
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = Path(__file__).resolve().parent.parent / "server.py"


class FakeOctoPrint(http.server.BaseHTTPRequestHandler):
    state = "Operational"
    posts: list[str] = []

    def do_GET(self):
        data = {"/api/printer": {"state": {"text": FakeOctoPrint.state}, "temperature": {}},
                "/api/job": {"job": {"file": {}}, "progress": {}},
                "/api/files": {"files": [{"name": "cube.gcode", "path": "cube.gcode"}]}}
        body = next((v for k, v in data.items() if self.path.startswith(k)), {})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        FakeOctoPrint.posts.append(self.path)
        FakeOctoPrint.state = "Printing" if FakeOctoPrint.state == "Operational" else "Operational"
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


class ConfirmTest(unittest.TestCase):
    def test_two_calls(self):
        web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeOctoPrint)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = Path(tmp.name) / "config.toml"
        config.write_text(f'[printers.fake]\ntype = "octoprint"\n'
                          f'url = "http://127.0.0.1:{web.server_port}"\napi_key = "made-up"\n')
        asyncio.run(asyncio.wait_for(self._drive(str(config)), 60))

    async def _drive(self, config):
        env = {**os.environ, "PRINTER_MCP_CONFIG": config, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
        params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=env)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()

            async def call(tool, **args):
                return (await session.call_tool(tool, args)).content[0].text

            start = {"remote_name": "cube.gcode", "confirm": True}
            self.assertIn('"preview"', await call("start_print", **start))
            self.assertEqual(FakeOctoPrint.posts, [])
            await call("start_print", **start)
            self.assertEqual(len(FakeOctoPrint.posts), 1)
            for action in ("resume", "stop"):
                self.assertIn('"preview"', await call("control_print", action=action, confirm=True))
            self.assertEqual(len(FakeOctoPrint.posts), 1)
            await call("control_print", action="stop", confirm=True)
            self.assertEqual(len(FakeOctoPrint.posts), 2)

    def test_save_config_value_preserves_permissions(self):
        if os.name == "nt":
            self.skipTest("POSIX file modes not enforced on Windows")
        import stat
        from printers.base import save_config_value

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = Path(tmp.name) / "config.toml"
        config.write_text('[printers.fake]\nhost = "192.0.2.10"\n', encoding="utf-8")
        os.chmod(config, 0o600)

        self.assertTrue(save_config_value(config, "fake", "host", "192.0.2.20"))
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        self.assertIn('host = "192.0.2.20"', config.read_text(encoding="utf-8"))

    def test_key_request_before_octoprint_is_set_up(self):
        import urllib.error
        from unittest import mock
        from printers import octoprint

        p = octoprint.OctoPrintPrinter("fake", {"url": "http://192.0.2.1", "api_key": "..."})
        refused = urllib.error.HTTPError("http://192.0.2.1", 403, "Forbidden", {}, None)
        with mock.patch.object(octoprint._opener, "open", side_effect=refused):
            with self.assertRaisesRegex(octoprint.PrinterError, "finish its setup wizard"):
                p.obtain_app_key(log=lambda _: None)


if __name__ == "__main__":
    unittest.main()
