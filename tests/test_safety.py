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


if __name__ == "__main__":
    unittest.main()
