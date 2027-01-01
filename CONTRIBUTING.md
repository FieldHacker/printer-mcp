# Contributing

Thanks for helping. You don't need a 3D printer for most changes.

## Get the tests running

```bash
git clone https://github.com/FieldHacker/printer-mcp   # or your fork
cd printer-mcp
python -m venv .venv
.venv/bin/pip install -r requirements.txt     # Windows: .venv\Scripts\pip install -r requirements.txt
.venv/bin/python -m unittest discover tests   # Windows: .venv\Scripts\python -m unittest discover tests
```

`tests/test_smoke.py` starts a fake OctoPrint on your computer and drives the real server over MCP. Copy its pattern for new tests.

## Where things are

| File | What it does |
| --- | --- |
| `server.py` | The MCP tools, config loading and command line |
| `printers/base.py` | The interface every printer backend implements |
| `printers/octoprint.py` | OctoPrint backend, the simpler one to read first |
| `printers/prusalink.py` | PrusaLink backend (Prusa printers) |
| `printers/bambu.py` | Bambu Lab backend (MQTT and FTPS) |

## Adding a printer type

1. Subclass `Printer` in `printers/base.py`: `status`, `filaments`, `list_files`, `upload`, `start_print`, `control`, and `snapshot` if there is a camera.
2. Call `check_upload` in `upload`, so only print files leave the computer.
3. Raise `PrinterError` with a message that tells the person what to fix.
4. Register it in `BACKENDS` in `server.py`, and add an example to `config.example.toml`. Add your printer's idle state to `READY_STATES` there, or every start is refused.
5. Add a test with a fake of the printer's API.

## Rules that keep people's printers safe

- Starting, resuming and stopping a print must keep the two-call preview, then `confirm=true` step.
- Never start when the status is stale or the printer isn't idle.
- Never commit a `config.toml`, access code, API key, serial number or real IP address.

## Pull requests

Small and focused is best. Say what you tested it on: a real printer (which model and firmware) or only the fake one. AI-assisted changes are fine if you've run them and say so.
