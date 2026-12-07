"""Tests for cli.py helpers and listing."""

from __future__ import annotations

import json
import os
from pathlib import Path
import pty
import select
import subprocess
import time

from herdr_bridge import cli
from herdr_bridge.config import BridgeConfig
from herdr_bridge.state import BindingStore


def test_extract_hc_state_handles_str_and_dict_status() -> None:
    assert cli._extract_hc_state({"state": "live", "status": "working"}) == "working"
    assert cli._extract_hc_state({"state": "live", "status": {"state": "blocked"}}) == "blocked"
    assert cli._extract_hc_state({"state": "live", "status": None}) == "live"
    assert cli._extract_hc_state({}) == "missing"


def test_cmd_ls_json_with_string_status(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg = BridgeConfig(state_dir=tmp_path)
    store = BindingStore(cfg.bindings_path)
    store.bind("wH:p1", "t11", workspace_id="wH", tab_id="wH:t1")

    class FakeHerdr:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def session_snapshot(self) -> dict:
            return {
                "workspaces": [{"workspace_id": "wH", "label": "herdr-bridge"}],
                "tabs": [{"tab_id": "wH:t1", "label": "main"}],
                "panes": [{"pane_id": "wH:p1", "workspace_id": "wH", "tab_id": "wH:t1"}],
            }

    class FakeHc:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def list_terminals(self, include_finished: bool = False) -> list[dict]:
            return [
                {
                    "address": "t11",
                    "name": "herdr-bridge-p1",
                    "state": "live",
                    "status": "working",
                }
            ]

    monkeypatch.setattr(cli, "HerdrClient", FakeHerdr)
    monkeypatch.setattr(cli, "HcCli", FakeHc)

    rc = cli._cmd_ls(cfg, as_json=True)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["bindings"] == [
        {
            "workspace_id": "wH",
            "workspace": "herdr-bridge",
            "tab": "main",
            "pane_id": "wH:p1",
            "hc_address": "t11",
            "hc_name": "herdr-bridge-p1",
            "hc_state": "working",
        }
    ]


def test_hook_snippet_bash_syntax_and_post_agy_cursor_reset(tmp_path: Path) -> None:
    """Real interactive bash must reset cursor after agy/agy-* exit, preserve $?, and ignore other cmds."""
    snippet = cli._hook_snippet("hb", "bash")
    # 1. Valid bash syntax
    check = subprocess.run(["bash", "-n"], input=snippet, text=True, capture_output=True, check=False)
    assert check.returncode == 0, check.stderr

    # 2. Fake agy-panya exiting with rc=7
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_agy = fake_bin / "agy-panya"
    fake_agy.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    fake_agy.chmod(0o755)

    rc_file = tmp_path / "bashrc"
    # Include Ubuntu's default OSC-0 PS1 title prefix to verify it is stripped inside hc terminals.
    rc_file.write_text(
        r"PS1='\[\e]0;\u@\h: \w\a\]PROMPT> '" + f"\n{snippet}\n{snippet}\n",
        encoding="utf-8",
    )

    master_fd, slave_fd = pty.openpty()
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "HC_TERMINAL_ID": "t99",
        "HERDR_ENV": "1",
        "HERDR_BRIDGE_DISABLE": "1",
        "TERM": "xterm-256color",
    }
    proc = subprocess.Popen(
        ["bash", "--noprofile", "--rcfile", str(rc_file), "-i"],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        close_fds=True,
    )
    os.close(slave_fd)

    def _drain(timeout: float = 0.4) -> bytes:
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            r, _, _ = select.select([master_fd], [], [], 0.05)
            if not r:
                if buf and b"PROMPT> " in buf:
                    break
                continue
            try:
                chunk = os.read(master_fd, 4096)
                if not chunk:
                    break
                buf.extend(chunk)
            except OSError:
                break
        return bytes(buf)

    try:
        _drain(1.0)  # initial prompt

        # Normal command: must NOT emit cursor-reset sequence
        os.write(master_fd, b"echo normal_ok\n")
        out_normal = _drain(0.8)
        assert b"normal_ok" in out_normal
        assert b"\x1b[r\x1b[999;1H" not in out_normal

        # agy-panya: MUST emit cursor-reset sequence, preserve exit code 7, and NOT overwrite OSC 0 title
        os.write(master_fd, b"agy-panya\n")
        out_agy = _drain(0.8)
        assert b"\x1b[r\x1b[999;1H\r\n\x1b[?25h\x1b[0m" in out_agy
        assert b"\x1b]0;" not in out_agy

        os.write(master_fd, b"echo RC=$?\n")
        out_rc = _drain(0.8)
        assert b"RC=7" in out_rc
        assert b"\x1b[r\x1b[999;1H" not in out_rc

        # Consecutive agy-panya run (even with env prefix): MUST fire again
        os.write(master_fd, b"FOO=1 agy-panya\n")
        out_agy2 = _drain(0.8)
        assert b"\x1b[r\x1b[999;1H\r\n\x1b[?25h\x1b[0m" in out_agy2

        os.write(master_fd, b"exit 0\n")
    finally:
        os.close(master_fd)
        proc.wait(timeout=3.0)

