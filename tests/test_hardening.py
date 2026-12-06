"""Stress, concurrency, jitter, and incident-blocking tests (Directives #3, #9, #10)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import sys
from typing import Any

import pytest

from herdr_bridge import cli
from herdr_bridge.config import BridgeConfig, ConfigError, load_config
from herdr_bridge.daemon import BridgeDaemon
from herdr_bridge.hc_client import AsyncHcRpc, HcCli, HcError
from herdr_bridge.herdr_client import AsyncHerdrClient, HerdrClient, HerdrError
from herdr_bridge.mapper import build_hc_name, map_hc_terminal_to_herdr
from herdr_bridge.pane_entry import DETACHED_RETURN_CODE, enter_pane_session
from herdr_bridge.state import BindingStore, StateCorruptionError


# ---------------------------------------------------------------------------
# Corner 1: Concurrency race (pane_closed vs in-flight hc sync) & alert loss
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_race_pane_closed_during_inflight_hc_sync_no_ghost_state(tmp_path: Path) -> None:
    """Concurrent pane_closed during an in-flight hc sync must never resurrect ghost state."""
    cfg = BridgeConfig(state_dir=tmp_path, on_pane_close="keep")
    store = BindingStore(cfg.bindings_path)
    store.bind("w1:p1", "t7", workspace_id="w1", tab_id="w1:t1")

    entered_report = asyncio.Event()
    release_report = asyncio.Event()

    class SlowHerdr:
        def __init__(self) -> None:
            self.released: list[str] = []

        async def session_snapshot(self) -> dict[str, Any]:
            return {
                "workspaces": [{"workspace_id": "w1", "label": "app"}],
                "tabs": [{"tab_id": "w1:t1", "workspace_id": "w1", "label": "main"}],
                "panes": [{"pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1"}],
            }

        async def report_agent(self, **_kw: Any) -> dict[str, Any]:
            entered_report.set()
            await release_report.wait()
            return {}

        async def report_metadata(self, **_kw: Any) -> dict[str, Any]:
            return {}

        async def release_agent(self, **kw: Any) -> dict[str, Any]:
            self.released.append(str(kw["pane_id"]))
            return {}

        async def notify(self, **_kw: Any) -> dict[str, Any]:
            return {}

    class FakeHc:
        def __init__(self) -> None:
            self.labels: list[tuple[str, dict[str, str]]] = []

        async def list_terminals(self, include_all: bool = False) -> list[dict[str, Any]]:
            return [{"address": "t7", "name": "app-p1", "state": "live", "labels": {"tui.pane": "w1:p1"}}]

        async def set_labels(self, terminal: str, labels: dict[str, str]) -> None:
            self.labels.append((terminal, dict(labels)))

        async def kill_terminal(self, terminal: str) -> dict[str, Any]:
            return {}

        async def close(self) -> None:
            pass

    herdr, hc = SlowHerdr(), FakeHc()
    daemon = BridgeDaemon(cfg, herdr_client=herdr, hc_rpc=hc, store=store)
    daemon.panes["w1:p1"] = {"pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1"}
    daemon.hc_terminals["t7"] = {"address": "t7", "name": "app-p1", "state": "live", "labels": {"tui.pane": "w1:p1"}}

    # Start hc status sync; once paused inside report_agent, fire pane_closed concurrently.
    sync_task = asyncio.create_task(
        daemon.handle_hc_event(
            {
                "type": "event",
                "params": {"terminal": "t7", "type": "status", "data": {"state": "working", "app": "claude"}},
            }
        )
    )
    await entered_report.wait()
    close_task = asyncio.create_task(
        daemon.handle_herdr_event({"event": "pane_closed", "data": {"type": "pane_closed", "pane_id": "w1:p1"}})
    )
    await asyncio.sleep(0.02)  # close_task waits cleanly on per-pane lock
    release_report.set()
    await asyncio.gather(sync_task, close_task)

    assert store.get_by_pane("w1:p1") is None
    assert "w1:p1" not in daemon._pane_sync
    assert ("t7", {"tui.attached": "0"}) in hc.labels
    assert "w1:p1" in herdr.released


@pytest.mark.asyncio
async def test_transient_notify_failure_does_not_drop_p0_blocked_alert(tmp_path: Path) -> None:
    """If notification.show fails on jitter, retry must still fire the P0 blocked notification."""
    cfg = BridgeConfig(state_dir=tmp_path)
    store = BindingStore(cfg.bindings_path)
    store.bind("w1:p1", "t7", workspace_id="w1", tab_id="w1:t1")

    class FlakyNotifyHerdr:
        def __init__(self) -> None:
            self.notify_attempts = 0
            self.delivered: list[str] = []

        async def report_agent(self, **_kw: Any) -> dict[str, Any]:
            return {}

        async def report_metadata(self, **_kw: Any) -> dict[str, Any]:
            return {}

        async def release_agent(self, **_kw: Any) -> dict[str, Any]:
            return {}

        async def notify(self, title: str, body: str | None = None) -> dict[str, Any]:
            self.notify_attempts += 1
            if self.notify_attempts == 1:
                raise HerdrError("timeout", "socket jitter")
            self.delivered.append(title)
            return {}

    herdr = FlakyNotifyHerdr()
    daemon = BridgeDaemon(cfg, herdr_client=herdr, hc_rpc=None, store=store)
    evt = {
        "type": "event",
        "params": {
            "terminal": "t7",
            "type": "status",
            "data": {"state": "blocked", "kind": "permission", "msg": "Allow deploy?", "app": "claude"},
        },
    }
    await daemon.handle_hc_event(evt)
    assert herdr.notify_attempts == 1
    assert herdr.delivered == []

    # Next delivery must NOT suppress notify as "already blocked".
    await daemon.handle_hc_event(evt)
    assert herdr.notify_attempts == 2
    assert len(herdr.delivered) == 1


# ---------------------------------------------------------------------------
# Corner 2: Real Unix socket jitter, >64KiB frames, stderr deadlock & retries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_herdr_socket_oversized_frame_corrupt_json_and_timeout(tmp_path: Path) -> None:
    """Verify 256KiB snapshots succeed (>64KiB asyncio limit) and bad frames/timeouts wrap cleanly."""
    sock_path = tmp_path / "herdr.sock"
    big_blob = "x" * (256 * 1024)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = await reader.readline()
        req = json.loads(line.decode("utf-8"))
        method = req["method"]
        if method == "big":
            writer.write((json.dumps({"id": req["id"], "result": {"blob": big_blob}}) + "\n").encode())
        elif method == "bad_json":
            writer.write(b"{not-valid-json\n")
        elif method == "non_dict":
            writer.write(b"null\n")
        elif method == "slow":
            await asyncio.sleep(0.4)
            writer.write(b'{"id":"x","result":{}}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(handle, path=str(sock_path))
    async with server:
        client = AsyncHerdrClient(sock_path, timeout=0.15)
        res = await client.call("big")
        assert len(res["blob"]) == 256 * 1024

        with pytest.raises(HerdrError) as exc_bad:
            await client.call("bad_json")
        assert exc_bad.value.code == "invalid_response"

        with pytest.raises(HerdrError) as exc_null:
            await client.call("non_dict")
        assert exc_null.value.code == "invalid_response"

        with pytest.raises(HerdrError) as exc_slow:
            await client.call("slow")
        assert exc_slow.value.code == "timeout"


@pytest.mark.asyncio
async def test_hc_rpc_drains_large_stderr_and_classifies_retryable_errors(tmp_path: Path) -> None:
    """200KiB stderr must not deadlock hc connect; app errors and terminal.kill must not blindly retry."""
    fake_hc = tmp_path / "fake_hc.py"
    count_file = tmp_path / "spawn_count.txt"
    fake_hc.write_text(
        f"""#!{sys.executable}
import json, sys
from pathlib import Path
cf = Path({str(count_file)!r})
n = int(cf.read_text()) + 1 if cf.exists() else 1
cf.write_text(str(n))
# Flood stderr > 64KiB Linux pipe buffer to verify reader drains it without deadlocking.
sys.stderr.write("W" * (200 * 1024) + "\\n")
sys.stderr.flush()
for line in sys.stdin:
    req = json.loads(line)
    m = req["method"]
    if m == "hello":
        resp = {{"jsonrpc": "2.0", "id": req["id"], "result": {{"version": "0.1.17"}}}}
    elif m == "app_error":
        resp = {{"jsonrpc": "2.0", "id": req["id"], "error": {{"code": -32000, "message": "not found"}}}}
    elif m == "crash_once":
        if n == 1:
            sys.exit(1)
        resp = {{"jsonrpc": "2.0", "id": req["id"], "result": {{"ok": True, "spawn": n}}}}
    elif m == "terminal.kill":
        sys.exit(1)
    else:
        resp = {{"jsonrpc": "2.0", "id": req["id"], "result": {{"ok": True}}}}
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )
    fake_hc.chmod(0o755)

    rpc = AsyncHcRpc(str(fake_hc), timeout=3.0)
    try:
        # Application-level JSON-RPC error must NOT restart/retry hc connect
        with pytest.raises(HcError) as app_err:
            await rpc.call("app_error")
        assert app_err.value.retryable is False
        assert int(count_file.read_text()) == 1

        # Transport crash on idempotent RPC MUST reconnect and succeed on spawn #2
        res = await rpc.call("crash_once")
        assert res == {"ok": True, "spawn": 2}
        assert int(count_file.read_text()) == 2

        # Transport crash on non-idempotent terminal.kill must NOT auto-retry (stays at spawn #2)
        with pytest.raises(HcError) as kill_err:
            await rpc.kill_terminal("t9")
        assert kill_err.value.retryable is True
        assert int(count_file.read_text()) == 2
    finally:
        await rpc.close()


@pytest.mark.asyncio
async def test_hc_secondary_7501_record_does_not_overwrite_root_status(tmp_path: Path) -> None:
    """Secondary OSC 7501 records carrying an `id` must be ignored and never clobber root status."""
    cfg = BridgeConfig(state_dir=tmp_path)
    store = BindingStore(cfg.bindings_path)
    store.bind("w1:p1", "t1", workspace_id="w1", tab_id="w1:t1")

    class RecordingHerdr:
        def __init__(self) -> None:
            self.states: list[str] = []

        async def report_agent(self, **kw: Any) -> dict[str, Any]:
            self.states.append(str(kw["state"]))
            return {}

        async def report_metadata(self, **_kw: Any) -> dict[str, Any]:
            return {}

        async def release_agent(self, **_kw: Any) -> dict[str, Any]:
            return {}

        async def notify(self, **_kw: Any) -> dict[str, Any]:
            return {}

    herdr = RecordingHerdr()
    daemon = BridgeDaemon(cfg, herdr_client=herdr, store=store)
    await daemon.handle_hc_event(
        {"type": "event", "params": {"terminal": "t1", "type": "status", "data": {"state": "working", "app": "claude"}}}
    )
    await daemon.handle_hc_event(
        {
            "type": "event",
            "params": {"terminal": "t1", "type": "status", "data": {"id": "subtask-9", "state": "error", "app": "claude"}},
        }
    )
    assert herdr.states[-1] == "working"
    assert daemon.hc_terminals["t1"]["status"]["state"] == "working"


# ---------------------------------------------------------------------------
# Corner 3: BindingStore concurrency, backward clock skew, and corruption
# ---------------------------------------------------------------------------


def test_binding_store_concurrent_threads_and_backward_clock_skew(tmp_path: Path, monkeypatch) -> None:
    """Concurrent multi-threaded mutations must preserve 1:1 invariants and monotonic seq."""
    store = BindingStore(tmp_path / "bindings.db")

    def worker(tid: int) -> list[int]:
        seqs: list[int] = []
        for i in range(40):
            pane = f"w{tid}:p{i % 10}"
            addr = f"t{(tid * 7 + i) % 12}"
            store.bind(pane, addr, workspace_id=f"w{tid}", tab_id=f"w{tid}:t1")
            seqs.append(store.next_seq(pane))
            store.get_by_hc(addr)
        return seqs

    with ThreadPoolExecutor(max_workers=8) as pool:
        all_seqs = [s for batch in pool.map(worker, range(8)) for s in batch]

    assert len(all_seqs) == len(set(all_seqs))  # strictly unique across threads
    rows = store.all_bindings()
    assert len({r.pane_id for r in rows}) == len(rows)
    assert len({r.hc_address for r in rows}) == len(rows)

    # Simulate wall clock jumping backwards by 1 hour: seq must still strictly increase
    s_before = store.next_seq("w0:p0")
    monkeypatch.setattr("herdr_bridge.state.time.time_ns", lambda: 1_000_000)
    s_after = store.next_seq("w0:p0")
    assert s_after > s_before
    store.close()


def test_corrupt_binding_store_fails_fast_instead_of_silently_wiping(tmp_path: Path) -> None:
    """Corrupt bytes on disk must raise StateCorruptionError instead of returning empty bindings."""
    bad_db = tmp_path / "bindings.db"
    bad_db.write_bytes(b"NOT A VALID SQLITE FILE \x00\xff\xfe" * 20)
    with pytest.raises(StateCorruptionError, match="Corrupt binding store"):
        BindingStore(bad_db)


# ---------------------------------------------------------------------------
# Corner 4: 500+ name collisions, extreme Unicode, and empty-panes zombie guard
# ---------------------------------------------------------------------------


def test_build_hc_name_500_collisions_and_extreme_unicode() -> None:
    """500 colliding CJK/emoji names must all be unique and match [a-z0-9_-]{1,32}."""
    existing: set[str] = set()
    pattern = re.compile(r"^[a-z0-9_-]{1,32}$")
    for _ in range(500):
        name = build_hc_name("🔥🔥 / 测试工作区!!!", "w_中文", "w1:p1", existing)
        assert pattern.match(name), f"invalid name: {name!r}"
        assert name not in existing, f"collision on {name!r}"
        existing.add(name)
    assert len(existing) == 500


@pytest.mark.asyncio
async def test_empty_panes_never_auto_rebinds_zombie_hc_terminal(tmp_path: Path) -> None:
    """When Herdr has 0 open panes, an hc event carrying tui.pane must not auto-bind a ghost."""
    cfg = BridgeConfig(state_dir=tmp_path)
    store = BindingStore(cfg.bindings_path)
    daemon = BridgeDaemon(cfg, store=store)
    daemon.panes = {}
    await daemon.handle_hc_event(
        {
            "type": "event",
            "params": {
                "terminal": "t42",
                "type": "created",
                "data": {"address": "t42", "state": "live", "labels": {"tui.pane": "w1:p9", "tui.attached": "1"}},
            },
        }
    )
    assert store.get_by_hc("t42") is None


# ---------------------------------------------------------------------------
# Corner 5: Zero-doc fail-fast API / Config validation & escape-hatch safety
# ---------------------------------------------------------------------------


def test_config_and_api_fail_fast_on_misuse(tmp_path: Path) -> None:
    """Typos, wrong types, invalid templates, and bad API args must fail immediately with hints."""
    # Unknown config key (typo)
    bad_key = tmp_path / "typo.toml"
    bad_key.write_text('on_close = "kill"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown key"):
        load_config(bad_key)

    # String "false" for boolean hc_keep must NOT silently coerce via bool("false") == True
    bad_bool = tmp_path / "bool.toml"
    bad_bool.write_text('hc_keep = "false"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="expected bool"):
        load_config(bad_bool)

    # Bad name_template placeholder
    with pytest.raises(ConfigError, match="Allowed"):
        BridgeConfig(name_template="{ws_slug}-{nonexistent}")
    with pytest.raises(ConfigError, match="expected one of"):
        BridgeConfig(mode="manual")

    # API argument misuse
    store = BindingStore(tmp_path / "ok.db")
    with pytest.raises(ValueError, match="pane_id"):
        store.bind("   ", "t1")
    store.close()

    with pytest.raises(ValueError, match="timeout"):
        HerdrClient(tmp_path / "x.sock", timeout=0)
    with pytest.raises(ValueError, match="timeout"):
        HcCli("hc", timeout=-1)
    with pytest.raises(ValueError, match="address"):
        map_hc_terminal_to_herdr({"state": "live"})
    with pytest.raises(ValueError, match="error_as"):
        map_hc_terminal_to_herdr({"address": "t1"}, error_as="panic")

    # Corrupted / reversed shell hook markers must not corrupt .bashrc
    with pytest.raises(ValueError, match="Reversed"):
        cli._splice_hook(f"{cli.HOOK_END}\n{cli.HOOK_START}\n", "block", tmp_path / ".bashrc")
    with pytest.raises(ValueError, match="Corrupted"):
        cli._splice_hook(f"{cli.HOOK_START}\n", "block", tmp_path / ".bashrc")

    # Shell hook quoting protects paths with spaces
    snippet = cli._hook_snippet("/opt/my bin/hb")
    assert "'/opt/my bin/hb' pane-entry" in snippet


def test_pane_entry_never_locks_shell_on_corrupt_hc_or_post_attach_error(tmp_path: Path, monkeypatch) -> None:
    """Broken hc payloads or post-attach I/O errors must fall back cleanly to local shell (rc=10)."""
    cfg = BridgeConfig(state_dir=tmp_path)
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.delenv("HERDR_BRIDGE_DISABLE", raising=False)

    class StubHerdr:
        def session_snapshot(self) -> dict[str, Any]:
            return {"workspaces": [], "tabs": [], "panes": []}

    class BrokenRunHc:
        def list_terminals(self, include_finished: bool = False) -> list[dict[str, Any]]:
            return []

        def run_bg_terminal(self, **_kw: Any) -> dict[str, Any]:
            return {}  # missing address!

    rc = enter_pane_session(cfg, auto=True, herdr_client=StubHerdr(), hc_cli=BrokenRunHc(), start_daemon=False)
    assert rc == DETACHED_RETURN_CODE

    class FlakyPostAttachHc:
        def list_terminals(self, include_finished: bool = False) -> list[dict[str, Any]]:
            return []

        def run_bg_terminal(self, **_kw: Any) -> dict[str, Any]:
            return {"address": "t1", "state": "live"}

        def attach_interactive(self, target: str, history: int = 0) -> int:
            return 0

        def get_terminal(self, target: str) -> dict[str, Any] | None:
            raise OSError("hc vanished mid-session")

    rc2 = enter_pane_session(cfg, auto=True, herdr_client=StubHerdr(), hc_cli=FlakyPostAttachHc(), start_daemon=False)
    assert rc2 == DETACHED_RETURN_CODE


@pytest.mark.asyncio
async def test_daemon_exclusive_lock_rejects_second_instance(tmp_path: Path) -> None:
    """Two daemons targeting the same state_dir must fail fast instead of racing on state."""
    cfg = BridgeConfig(state_dir=tmp_path)

    class IdleHerdr:
        async def session_snapshot(self) -> dict[str, Any]:
            return {"workspaces": [], "tabs": [], "panes": []}

        async def subscribe_events(self, _types: list[str]):
            await asyncio.sleep(10)
            yield {}

    class IdleHc:
        async def list_terminals(self, include_all: bool = False) -> list[dict[str, Any]]:
            return []

        async def close(self) -> None:
            pass

    d1 = BridgeDaemon(cfg, herdr_client=IdleHerdr(), hc_rpc=IdleHc())
    d2 = BridgeDaemon(cfg, herdr_client=IdleHerdr(), hc_rpc=IdleHc())
    t1 = asyncio.create_task(d1.run())
    try:
        for _ in range(50):
            if cfg.pid_path.exists():
                break
            await asyncio.sleep(0.01)
        with pytest.raises(RuntimeError, match="already running"):
            await d2.run()
    finally:
        d1.request_stop()
        await t1
