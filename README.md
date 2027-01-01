# printer-mcp

An [MCP](https://modelcontextprotocol.io) server that lets AI assistants (Claude, Codex, or any MCP client that can run a local server) check on and run the 3D printers on your local network.

![Tool replies from printer-mcp against a pretend printer: status, loaded filament, and a print preview that sends nothing](docs/demo.png)

Once connected, you can just ask:

- "What are my printers doing, and how long is left?"
- "Show me the bed on the A1."
- "What filament is loaded?"
- "Upload `bracket.3mf` and start it." (It previews first, then needs a second call to print.)

No printer at hand? You can still [work on it](CONTRIBUTING.md): the tests run against a fake printer.

Supported printers:

- **Bambu Lab** (tested on the A1) over LAN: MQTT for status and commands, FTPS for files. Finds the printer again by serial number if its IP changes.
- **OctoPrint** (any printer it drives, such as Creality Enders), including several OctoPrint instances on one Pi.
- **PrusaLink** (Prusa MINI, MK4, XL, CORE One and others). New, and so far tested only against a fake printer, so stay next to yours for the first print and [tell us how it went](https://github.com/FieldHacker/printer-mcp/issues/2).

## What the AI can do

| Tool | What it does |
| --- | --- |
| `list_printers`, `check_printers` | List printers and health-check them all at once |
| `printer_status` | State, job, progress, time left, layer, temperatures |
| `loaded_filaments` | AMS slots and external spool: material, color, amount left |
| `inspect_file` | Plates, filaments and the target `printer_model_id` for each plate when present in a sliced `.3mf` |
| `camera_snapshot` | A photo from the printer camera, so the AI can see the bed |
| `list_printer_files`, `upload_file` | Files on the printer, and upload a `.3mf`, `.gcode` or `.bgcode` |
| `start_print` | Start a print (preview first, then the same call with `confirm=true`) |
| `control_print` | Pause, resume, stop (resume and stop preview first, like `start_print`), or connect (OctoPrint) |

### Safety built in

- Starting, resuming and stopping a print take two calls: the first only returns a preview, even with `confirm=true`. The second must match it within 10 minutes. Tool descriptions tell the AI to get your OK in between and to check the bed with the camera.
- The AI makes both calls, so this is a speed bump, not a lock. Keep tool approval on in your AI app.
- A print only starts when the printer is idle, its status is fresh, and the file is actually on the printer.
- Secrets stay in `config.toml`, which is git-ignored.

## Setup

Needs Python 3.11 or newer.

```bash
git clone https://github.com/FieldHacker/printer-mcp
cd printer-mcp
python -m venv .venv                          # Mac and Linux may need: python3
.venv/bin/pip install -r requirements.txt     # Windows: .venv\Scripts\pip install -r requirements.txt
cp config.example.toml config.toml            # then fill in your printers; delete any you don't have
source .venv/bin/activate                     # Windows: .venv\Scripts\activate
```

**Bambu Lab:** turn on LAN Only mode. On the printer, Settings > WLAN shows the IP and access code, and Settings > Device shows the serial. Current firmware also needs Developer Mode to start prints from third-party tools.

Know the cost first: [LAN Only mode](https://wiki.bambulab.com/en/knowledge-sharing/enable-lan-mode) switches off Bambu Handy and starting prints from outside your home, and Developer Mode lets anyone on your network who has the access code control the printer.

**OctoPrint:** put your OctoPrint URL in `config.toml`, then run `python server.py --octoprint-key <name>` and approve the request in OctoPrint. The key is saved for you.

**PrusaLink:** on the printer, Settings > Network shows the IP, and Settings > Network > PrusaLink turns it on and shows the password. It sees the files in the top folder of the USB stick, not in subfolders, and never replaces a file that is already there. PrusaLink doesn't report the loaded filament.

Check that everything answers:

```bash
python server.py --check            # or double-click check.bat on Windows
python server.py --snapshot <name>  # saves snapshot-<name>.jpg
```

`config.toml` is reloaded automatically when you edit it.

## Connect an AI client

The server speaks MCP over stdio. For Claude Code:

```bash
claude mcp add --scope user printers -- /path/to/printer-mcp/.venv/bin/python /path/to/printer-mcp/server.py
# Windows: use C:\path\to\printer-mcp\.venv\Scripts\python.exe for the Python path
```

For Claude Desktop or other clients, add the same command to the client's MCP config:

```json
{
  "mcpServers": {
    "printers": {
      "command": "/path/to/printer-mcp/.venv/bin/python",
      "args": ["/path/to/printer-mcp/server.py"]
    }
  }
}
```

On Windows the command is `...\.venv\Scripts\python.exe`; in JSON write each backslash twice.

Set `PRINTER_MCP_CONFIG` to use a config file somewhere else.

## Tests

No printer needed. A fake OctoPrint and a fake Prusa run on your own computer and the server is driven over MCP:

```bash
python -m unittest discover tests
```

## Adding a printer type

Subclass `Printer` in `printers/base.py` (status, filaments, files, upload, start, control, optional snapshot), then register it in `BACKENDS` in `server.py`. Pull requests for Klipper/Moonraker and others are welcome.

## Contributing

New printer backends, bug reports and tests are welcome. Start with a [good first issue](https://github.com/FieldHacker/printer-mcp/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) and read [CONTRIBUTING.md](CONTRIBUTING.md). Own a Bambu P1, X1 or H2? [Tell us how it works](https://github.com/FieldHacker/printer-mcp/issues/5), no code needed.

## License

MIT
