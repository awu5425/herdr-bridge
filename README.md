# herdr-bridge (`hb`)

Transparent bridge uniting **Herdr TUI** (local workspace/tab/pane layout & keyboard ergonomics) with **`hc` / `herdr-core`** (persistent PTY runtime, OSC 7501 status, and mobile/remote streaming).

## Why `herdr-bridge`?

- **Unified PTY**: Every Herdr pane auto-hosts an interactive `hc` terminal (`hc run --bg --keep` + `hc attach`), so local Herdr TUI and mobile/remote `hc` clients share the exact same terminal byte stream and accept bidirectional input.
- **Mobile `Spaces` Mirroring**: Automatically mirrors desktop Herdr workspaces, tabs, and split panes—including plain Linux shell tabs alongside AI agent tabs—into `hc`'s `herdr-app` Spaces document via atomic CAS (`doc.get`/`doc.set`), preserving native mobile Spaces and self-healing if overwritten.
- **Live Title & Cursor Preservation**: Omits static `hc --name` by default (`name_template = ""`) and strips Ubuntu/bash `PS1` OSC-0 title overwrites inside `hc` terminals so mobile Herdr stays in sync with live titles (e.g. `agy: <profile>`) even after exiting an agent. Also resets cursor position and scroll region cleanly after `agy`/`antigravity` exits so prompts never overwrite mid-screen output.
- **Herdr ↔ `hc` Bidirectional Sync**:
  - **Herdr → `hc`**: Workspace/tab/pane topology, renames, moves, and closes sync to `tui.*` labels (`tui.ws`, `tui.ws_name`, `tui.tab`, `tui.tab_name`, `tui.pane`, `tui.pane_title`, `tui.attached`) and mobile Spaces.
  - **`hc` → Herdr**: `hc` OSC 7501 status (`idle`, `working`, `blocked`, `done`, `error`) and foreground metadata push back to Herdr's sidebar (`pane.report_agent`, `pane.report_metadata`, `pane.release_agent`, and `notification.show`).
- **Fast & Resilient Runtime**:
  - **SQLite WAL B-tree State** (`bindings.db`) + nanosecond Hybrid Logical Clock (`uint64`) sequence numbers with fail-fast corruption detection.
  - **Independent Daemon Lifecycle**: Launches via `systemd-run --user` (when available) so closing any Herdr/`hc` tab never terminates the background daemon; protected by an exclusive `daemon.lock`.
  - **Safe Escape Hatches**: Recursion guards (`HERDR_ENV=1`, `HERDR_PANE_ID`, `!HC_TERMINAL_ID`, `HERDR_BRIDGE_DISABLE!=1`) and automatic fallback to a local shell ensure a pane is never locked out; `ctrl+\` detaches back to the outer shell (`hb attach <addr>` to re-enter), while inner `exit` closes the pane cleanly.
  - **Zero Third-Party Runtime Dependencies**: Pure Python 3.12 standard library (`asyncio`, `sqlite3`, `tomllib`).

## Requirements

- Python `>= 3.12`
- `herdr` TUI / server (tested against `0.9.5`)
- `hc` / `herdr-core` (tested against `0.1.17`)

## Installation

Using `uv` (recommended):

```bash
git clone https://github.com/awu5425/herdr-bridge.git
cd herdr-bridge
uv tool install --editable .
```

Or with `pip` in a virtual environment:

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
```

Enable the guarded shell hook (`~/.bashrc` or `~/.zshrc`) and verify connectivity:

```bash
hb install-hook
hb doctor
```

## Usage

```bash
hb install-hook         # Enable auto-hosting + cursor/title shell hook in ~/.bashrc or ~/.zshrc
hb uninstall-hook       # Remove the shell hook cleanly
hb doctor               # Diagnose herdr.sock, hc core, daemon, reconnects, and last_error
hb ls                   # List active Herdr pane <-> hc terminal bindings
hb ls --json            # Machine-readable binding list
hb attach <hc_addr>     # Re-attach current pane to an existing hc terminal
hb run -- <cmd>         # Run a command in a new hc terminal bound to this pane
hb daemon start|stop|status|logs
```

## Configuration

Optional configuration lives at `~/.config/herdr-bridge/config.toml` (strictly validated on load; unknown keys, wrong types, or invalid template placeholders fail fast with actionable error messages):

```toml
mode = "auto"                 # "auto" | "opt-in"
on_pane_close = "keep"        # "keep" | "kill"
hc_keep = true                # pass --keep to hc run
notify_on_blocked = true      # show Herdr notification on blocked state
sync_mobile_spaces = true     # mirror desktop Herdr workspaces/tabs/panes into mobile herdr-app Spaces
error_as = "blocked"          # "blocked" | "unknown"
name_template = ""            # "" lets mobile hc show live Terminal.title; set e.g. "{ws_slug}-{pane_short}" for static names
exclude_workspaces = []       # workspace IDs or labels to skip in auto mode
```

## Troubleshooting

```bash
hb doctor          # Check Herdr socket, hc server, daemon connectivity, reconnect counts, and last_error
hb daemon logs     # Tail structured key=value logs (op=..., pane=..., hc=..., err=...)
hb daemon stop && hb daemon start   # Restart background sync daemon without disturbing open panes
```

- Existing open panes pick up updated shell hook behavior immediately after running `source ~/.bashrc` (or `source ~/.zshrc`); new panes load it automatically.

## Development

```bash
uv run --with pytest --with pytest-asyncio pytest -v
ruff check src tests
```

## License

[MIT](LICENSE)
