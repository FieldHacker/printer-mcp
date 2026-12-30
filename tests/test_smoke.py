"""End-to-end smoke test: the real server over stdio MCP, against a fake OctoPrint. No printer needed."""
import asyncio
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = Path(__file__).resolve().parent.parent / "server.py"
REPLIES = {
    "/api/version": {"server": "1.10.0"},
    "/api/printer": {"state": {"text": "Operational"}, "temperature": {}},
    "/api/job": {"state": "Operational", "job": {"file": {}}, "progress": {}},
    "/api/files": {"files": [{"name": "cube.gcode", "path": "cube.gcode", "type": "machinecode"}]},
}


class FakeOctoPrint(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        data = next((v for k, v in REPLIES.items() if self.path.startswith(k)), None)
        self.send_response(200 if data is not None else 404)
        self.end_headers()
        self.wfile.write(json.dumps(data or {}).encode())

    def log_message(self, *args):
        pass


class SmokeTest(unittest.TestCase):
    def test_tools(self):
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
                result = await session.call_tool(tool, args)
                return result.is_error, result.content[0].text

            self.assertIn("Operational", (await call("printer_status"))[1])
            self.assertIn('"preview"', (await call("start_print", remote_name="cube.gcode"))[1])
            self.assertIn('"preview"', (await call("control_print", action="stop"))[1])
            await call("start_print", remote_name="nope.gcode")
            failed, text = await call("start_print", remote_name="nope.gcode", confirm=True)
            self.assertTrue(failed)
            self.assertIn("no file named", text)  # the reason must reach the AI, not a generic error
            failed, text = await call("camera_snapshot")
            self.assertTrue(failed)
            self.assertIn("no camera", text)

            sliced = Path(config).with_name("models.3mf")
            with zipfile.ZipFile(sliced, "w") as archive:
                archive.writestr("Metadata/slice_info.config", """<config>
                    <plate>
                        <metadata key="index" value="1"/>
                        <metadata key="printer_model_id" value="A1"/>
                    </plate>
                    <plate><metadata key="index" value="2"/></plate>
                    <plate>
                        <metadata key="index" value="3"/>
                        <metadata key="printer_model_id" value="P1S"/>
                    </plate>
                </config>""")
            failed, text = await call("inspect_file", local_path=str(sliced))
            self.assertFalse(failed, text)
            plates = json.loads(text)["plates"]
            self.assertEqual(plates[0]["printer_model_id"], "A1")
            self.assertNotIn("printer_model_id", plates[1])
            self.assertEqual(plates[2]["printer_model_id"], "P1S")


if __name__ == "__main__":
    unittest.main()
