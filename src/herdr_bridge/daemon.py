"""Background dual-stream daemon synchronizing Herdr TUI and hc terminals."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
import fcntl
import json
import logging
import os
import random
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

from .config import BridgeConfig
from .hc_client import AsyncHcRpc, HcError, subscribe_hc_events
from .herdr_client import AsyncHerdrClient, HerdrError
from .mapper import (
    build_hc_labels,
    build_mobile_spaces,
    extract_bridge_spaces,
    map_hc_terminal_to_herdr,
    merge_herdr_app_doc,
)
from .state import Binding, BindingStore

log = logging.getLogger("herdr_bridge.daemon")
HERDR_SUBSCRIPTIONS = [
    "workspace.created", "workspace.updated", "workspace.renamed", "workspace.closed",
    "tab.created", "tab.renamed", "tab.closed",
    "pane.created", "pane.updated", "pane.moved", "pane.closed", "pane.exited",
]
_HC_FIELDS: dict[str, tuple[str, ...]] = {
    "turn": ("turn", "status_ms"), "title": ("title",), "keep": ("keep",),
    "finished": ("exit_code", "signal", "reason", "finished_ms"),
    "lost": ("exit_code", "signal", "reason", "finished_ms"),
    "restarted": ("pid", "cwd", "argv", "foreground", "title", "status", "status_ms", "turn", "exit_code", "signal", "reason", "finished_ms"),
}


@dataclass(slots=True)
class _PaneSync:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    agent: str | None = None
    hc_state: str | None = None
    digest: tuple[Any, ...] | None = None


def _atomic_write(path: Any, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _index(items: Any, key: str) -> dict[str, dict[str, Any]]:
    return {str(x[key]): x for x in (items or []) if isinstance(x, dict) and x.get(key)}


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_daemon_pid(cfg: BridgeConfig) -> int | None:
    try:
        pid = int(cfg.pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return pid if is_pid_alive(pid) else None


def _spawn_detached_daemon(cfg: BridgeConfig) -> subprocess.Popen[bytes] | None:
    """Launch daemon isolated from caller terminal cgroup (via systemd-run when available)."""
    cmd = [sys.executable, "-m", "herdr_bridge.cli", "daemon", "run"]
    if shutil.which("systemd-run") and os.environ.get("HERDR_BRIDGE_NO_SYSTEMD") != "1":
        rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        if os.path.isdir(rt):
            sd_cmd = [
                "systemd-run", "--user", "--quiet", "--collect", "--no-block",
                f"--property=StandardOutput=append:{cfg.log_path}",
                f"--property=StandardError=append:{cfg.log_path}",
            ]
            for k in ("HOME", "PATH", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "HERDR_SOCKET_PATH", "HERDR_BIN_PATH"):
                if v := os.environ.get(k):
                    sd_cmd.append(f"--setenv={k}={v}")
            sd_cmd.extend(["--", *cmd])
            res = subprocess.run(
                sd_cmd, stdin=subprocess.DEVNULL, capture_output=True,
                env={**os.environ, "XDG_RUNTIME_DIR": rt}, check=False,
            )
            if res.returncode == 0:
                return None
    with cfg.log_path.open("a", encoding="utf-8") as log_fh:
        return subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=log_fh,
            start_new_session=True, close_fds=True,
        )


def ensure_daemon_running(cfg: BridgeConfig, wait_timeout: float = 2.0) -> int:
    """Start the background daemon if not running; safe under concurrent calls."""
    if (existing := read_daemon_pid(cfg)) is not None:
        return existing
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    with (cfg.state_dir / "daemon-start.lock").open("a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            if (existing := read_daemon_pid(cfg)) is not None:
                return existing
            proc = _spawn_detached_daemon(cfg)
            deadline = time.monotonic() + wait_timeout
            while time.monotonic() < deadline and (proc is None or proc.poll() is None):
                if (pid := read_daemon_pid(cfg)) is not None:
                    return pid
                time.sleep(0.05)
            if proc is not None and (rc := proc.poll()) is not None:
                raise RuntimeError(f"herdr-bridge daemon exited immediately (rc={rc}); check {cfg.log_path}")
            if (pid := read_daemon_pid(cfg)) is not None:
                return pid
            if proc is not None:
                return proc.pid
            raise RuntimeError(f"herdr-bridge daemon did not become ready within {wait_timeout:.1f}s; check {cfg.log_path}")
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


class BridgeDaemon:
    """Coordinates bidirectional metadata/lifecycle sync between Herdr and hc."""

    def __init__(
        self, cfg: BridgeConfig, *, herdr_client: AsyncHerdrClient | None = None,
        hc_rpc: AsyncHcRpc | None = None, store: BindingStore | None = None,
    ) -> None:
        self.cfg = cfg
        self.herdr = herdr_client or AsyncHerdrClient(cfg.herdr_socket)
        self.hc = hc_rpc or AsyncHcRpc(cfg.hc_bin)
        self.store = store or BindingStore(cfg.bindings_path)
        self.workspaces: dict[str, dict[str, Any]] = {}
        self.tabs: dict[str, dict[str, Any]] = {}
        self.panes: dict[str, dict[str, Any]] = {}
        self.hc_terminals: dict[str, dict[str, Any]] = {}
        self._pane_sync: dict[str, _PaneSync] = {}
        self._spaces_lock = asyncio.Lock()
        self._last_spaces_payload: list[dict[str, Any]] | None = None
        self._last_doc_version: int = 0
        self._last_doc_heal_ts: float = 0.0
        self._herdr_connected = self._hc_connected = False
        self._herdr_reconnects = self._hc_reconnects = 0
        self._last_error: str | None = None
        self._stop_event = asyncio.Event()

    def request_stop(self) -> None:
        self._stop_event.set()

    def _err(self, op: str, exc: Exception, **ctx: Any) -> None:
        detail = " ".join(f"{k}={v}" for k, v in ctx.items())
        self._last_error = f"{int(time.time() * 1000)} op={op} {detail} err={exc}".strip()
        log.warning("op=%s %s err=%s", op, detail, exc)

    def _write_status(self) -> None:
        try:
            _atomic_write(self.cfg.status_path, json.dumps({
                "pid": os.getpid(), "updated_ms": int(time.time() * 1000),
                "herdr_connected": self._herdr_connected, "hc_connected": self._hc_connected,
                "bindings": self.store.count(),
                "herdr_reconnects": self._herdr_reconnects, "hc_reconnects": self._hc_reconnects,
                "last_error": self._last_error,
            }))
        except OSError as exc:
            log.debug("op=write_status err=%s", exc)

    def _clear_pane(self, pane_id: str) -> str | None:
        if (ps := self._pane_sync.get(pane_id)) is None:
            return None
        prev, ps.agent, ps.hc_state, ps.digest = ps.agent, None, None, None
        if not ps.lock.locked():
            self._pane_sync.pop(pane_id, None)
        return prev

    async def reconcile_all(self) -> None:
        """Fetch fresh snapshots from both sides and align bindings & labels in batch."""
        t0 = time.monotonic()
        try:
            snap = await self.herdr.session_snapshot()
            self.workspaces, self.tabs, self.panes = (
                _index(snap.get("workspaces"), "workspace_id"),
                _index(snap.get("tabs"), "tab_id"),
                _index(snap.get("panes"), "pane_id"),
            )
            self._herdr_connected = True
        except (OSError, HerdrError) as exc:
            self._herdr_connected = False
            self._err("reconcile_herdr", exc)
            return self._write_status()
        try:
            self.hc_terminals = _index(await self.hc.list_terminals(include_all=False), "address")
            self._hc_connected = True
        except (OSError, HcError) as exc:
            self._hc_connected = False
            self._err("reconcile_hc", exc)
            return self._write_status()

        linked = self.store.bind_many(
            (pid, addr, str(self.panes[pid].get("workspace_id", "")), str(self.panes[pid].get("tab_id", "")))
            for addr, term in self.hc_terminals.items()
            if (pid := (term.get("labels") or {}).get("tui.pane"))
            and (term.get("labels") or {}).get("tui.attached") != "0" and pid in self.panes
        )
        closed, missing_hc, active = [], [], []
        for b in self.store.all_bindings():
            if b.pane_id not in self.panes:
                closed.append(b.pane_id)
            elif b.hc_address not in self.hc_terminals:
                missing_hc.append(b.pane_id)
            else:
                active.append(b)
        if missing_hc:
            self.store.unbind_panes(missing_hc)
            for pid in missing_hc:
                self._clear_pane(pid)
        if closed:
            await self._close_panes(closed)
        for b in active:
            await self._sync_labels(b.pane_id, b.hc_address)
            await self._sync_hc_terminal_to_herdr(self.hc_terminals[b.hc_address], binding=b)

        await self._sync_mobile_spaces()
        self._write_status()
        log.info("op=reconcile panes=%d hc=%d active=%d linked=%d pruned=%d elapsed_ms=%.1f",
                 len(self.panes), len(self.hc_terminals), len(active), linked,
                 len(closed) + len(missing_hc), (time.monotonic() - t0) * 1000)

    async def _sync_mobile_spaces(self, *, force: bool = False) -> None:
        """Mirror active desktop Herdr workspaces/tabs/panes into hc's herdr-app Spaces doc."""
        if not self.cfg.sync_mobile_spaces or not self._herdr_connected or not hasattr(self.hc, "get_doc"):
            return
        async with self._spaces_lock:
            bridge_spaces = build_mobile_spaces(
                self.workspaces, self.tabs, self.panes, self.hc_terminals, self.store.all_bindings()
            )
            if not force and bridge_spaces == self._last_spaces_payload:
                return
            if force and (time.monotonic() - self._last_doc_heal_ts) < 1.5:
                return
            for attempt in range(2):
                try:
                    existing, version = await self.hc.get_doc("herdr-app")
                    if force and extract_bridge_spaces(existing) == bridge_spaces:
                        self._last_doc_version = version
                        self._last_spaces_payload = bridge_spaces
                        return
                    merged = merge_herdr_app_doc(existing, bridge_spaces)
                    new_ver = await self.hc.set_doc("herdr-app", merged, version)
                    self._last_doc_version = new_ver
                    self._last_spaces_payload = bridge_spaces
                    if force:
                        self._last_doc_heal_ts = time.monotonic()
                    log.info("op=sync_mobile_spaces spaces=%d version=%d healed=%s", len(bridge_spaces), new_ver, force)
                    return
                except (OSError, HcError) as exc:
                    if attempt == 0 and isinstance(exc, HcError) and not exc.retryable:
                        continue  # Retry once on CAS version conflict
                    self._err("sync_mobile_spaces", exc, spaces=len(bridge_spaces))
                    return

    async def _sync_labels(self, pane_id: str, hc_address: str) -> None:
        if not (pane := self.panes.get(pane_id)):
            return
        try:
            await self.hc.set_labels(hc_address, build_hc_labels(
                self.workspaces.get(str(pane.get("workspace_id", ""))),
                self.tabs.get(str(pane.get("tab_id", ""))), pane, pane_id=pane_id, attached=True,
            ))
        except (OSError, HcError) as exc:
            self._err("set_labels", exc, pane=pane_id, hc=hc_address)

    async def _detach_or_kill(self, pane_id: str, addr: str) -> None:
        try:
            await (self.hc.kill_terminal(addr) if self.cfg.on_pane_close == "kill" else self.hc.set_labels(addr, {"tui.attached": "0"}))
            log.info("op=pane_closed action=%s pane=%s hc=%s", self.cfg.on_pane_close, pane_id, addr)
        except (OSError, HcError) as exc:
            self._err(f"pane_close_{self.cfg.on_pane_close}", exc, pane=pane_id, hc=addr)

    def _gc_pane_sync(self, pane_id: str, ps: _PaneSync) -> None:
        if self._pane_sync.get(pane_id) is ps and not ps.lock.locked() and ps.agent is None and ps.digest is None:
            self._pane_sync.pop(pane_id, None)

    async def _close_panes(self, pane_ids: list[str]) -> None:
        removed = {b.pane_id: b for b in self.store.unbind_panes(pane_ids)}
        for pid in pane_ids:
            self.panes.pop(pid, None)
            ps = self._pane_sync.setdefault(pid, _PaneSync())
            async with ps.lock:
                prev = self._clear_pane(pid)
                if b := removed.get(pid):
                    await self._detach_or_kill(pid, b.hc_address)
                if prev:
                    try:
                        await self.herdr.release_agent(pane_id=pid, source=self.cfg.source_id, agent=prev)
                    except (OSError, HerdrError):
                        pass
            self._gc_pane_sync(pid, ps)

    async def handle_herdr_event(self, event_msg: dict[str, Any]) -> None:
        """Process a single event payload from Herdr's events.subscribe stream."""
        if not isinstance(data := event_msg.get("data"), dict):
            return
        etype, dirty = data.get("type"), False
        if etype in ("workspace_created", "workspace_updated", "workspace_metadata_updated"):
            if isinstance(ws := data.get("workspace"), dict) and ws.get("workspace_id"):
                self.workspaces[ws_id := str(ws["workspace_id"])] = ws
                for b in self.store.by_workspace(ws_id):
                    await self._sync_labels(b.pane_id, b.hc_address)
        elif etype in ("workspace_renamed", "tab_renamed"):
            is_ws = etype == "workspace_renamed"
            key, target = ("workspace_id", self.workspaces) if is_ws else ("tab_id", self.tabs)
            if sid := str(data.get(key, "")):
                if sid in target and data.get("label") is not None:
                    target[sid]["label"] = data["label"]
                for b in (self.store.by_workspace(sid) if is_ws else self.store.by_tab(sid)):
                    await self._sync_labels(b.pane_id, b.hc_address)
        elif etype in ("workspace_closed", "tab_closed"):
            is_ws = etype == "workspace_closed"
            key = "workspace_id" if is_ws else "tab_id"
            if sid := str(data.get(key, "")):
                (self.workspaces if is_ws else self.tabs).pop(sid, None)
                pids = {b.pane_id for b in (self.store.by_workspace(sid) if is_ws else self.store.by_tab(sid))} | {
                    pid for pid, p in self.panes.items() if str(p.get(key, "")) == sid
                }
                await self._close_panes(sorted(pids))
                dirty = True
        elif etype == "tab_created" and isinstance(tab := data.get("tab"), dict) and tab.get("tab_id"):
            self.tabs[str(tab["tab_id"])] = tab
        elif etype in ("pane_created", "pane_updated") and isinstance(pane := data.get("pane"), dict) and pane.get("pane_id"):
            self.panes[pid := str(pane["pane_id"])] = pane
            if b := self.store.get_by_pane(pid):
                await self._sync_labels(pid, b.hc_address)
        elif etype == "pane_moved" and isinstance(pane := data.get("pane"), dict) and pane.get("pane_id"):
            new_pid, old_pid = str(pane["pane_id"]), str(data.get("previous_pane_id") or "")
            if old_pid and old_pid != new_pid:
                self.panes.pop(old_pid, None)
                migrated = self.store.migrate_pane(old_pid, new_pid, str(pane.get("workspace_id", "")), str(pane.get("tab_id", "")))
                if old_ps := self._pane_sync.pop(old_pid, None):
                    old_ps.digest = None
                    self._pane_sync[new_pid] = old_ps
                dirty = True
            else:
                migrated = self.store.get_by_pane(new_pid)
            self.panes[new_pid] = pane
            if migrated:
                await self._sync_labels(new_pid, migrated.hc_address)
        elif etype == "pane_closed" and (pid := str(data.get("pane_id", ""))):
            await self._close_panes([pid])
            dirty = True
        if dirty:
            self._write_status()
        if etype in (
            "workspace_created", "workspace_updated", "workspace_metadata_updated",
            "workspace_renamed", "workspace_closed",
            "tab_created", "tab_renamed", "tab_closed",
            "pane_created", "pane_moved", "pane_closed",
        ):
            await self._sync_mobile_spaces()

    async def handle_hc_event(self, evt: dict[str, Any]) -> None:
        """Process a snapshot/missed/event frame from hc."""
        kind = evt.get("type")
        if kind == "snapshot":
            self._hc_connected = True
            self.hc_terminals = _index((evt.get("result") or {}).get("terminals"), "address")
            self._write_status()
            for term in list(self.hc_terminals.values()):
                await self._sync_hc_terminal_to_herdr(term)
            await self._sync_mobile_spaces()
        elif kind == "missed":
            log.warning("op=hc_events_missed action=reconcile_all")
            await self.reconcile_all()
        elif isinstance(params := evt.get("params"), dict):
            ev_type = params.get("type")
            if ev_type == "doc":
                doc_data = params.get("data") if isinstance(params.get("data"), dict) else {}
                doc_name = str(doc_data.get("name") or params.get("name") or "")
                doc_ver = doc_data.get("version")
                if (not doc_name or doc_name == "herdr-app") and doc_ver != self._last_doc_version:
                    await self._sync_mobile_spaces(force=True)
            elif ev_type == "removed" and (addr := str(params.get("terminal") or "")):
                self.hc_terminals.pop(addr, None)
                for b in self.store.unbind_hc(addr):
                    ps = self._pane_sync.setdefault(b.pane_id, _PaneSync())
                    async with ps.lock:
                        if prev := self._clear_pane(b.pane_id):
                            try:
                                await self.herdr.release_agent(pane_id=b.pane_id, source=self.cfg.source_id, agent=prev)
                            except (OSError, HerdrError):
                                pass
                    self._gc_pane_sync(b.pane_id, ps)
                self._write_status()
                await self._sync_mobile_spaces()
            elif (term := self._merge_hc_event(params)) is not None:
                await self._sync_hc_terminal_to_herdr(term)
                if ev_type in ("created", "labels", "finished", "lost", "restarted"):
                    await self._sync_mobile_spaces()

    def _merge_hc_event(self, params: dict[str, Any]) -> dict[str, Any] | None:
        ev_type, data = str(params.get("type") or ""), params.get("data")
        if not isinstance(data, dict) or ev_type == "removed" or not (addr := str(params.get("terminal") or data.get("address") or "").strip()):
            return None
        if ev_type == "created":
            self.hc_terminals[addr] = {**data, "address": addr}
            return self.hc_terminals[addr]
        ex = dict(self.hc_terminals.get(addr, {"address": addr, "state": "live", "labels": {}}))
        if ev_type == "foreground":
            ex["foreground"] = data["foreground"] if "foreground" in data else data
        elif ev_type == "status":
            if data.get("id"):
                return None  # Ignore secondary non-root OSC 7501 records
            if "status" in data:
                ex["status"] = data["status"]
                ex.update({k: data[k] for k in ("status_ms", "reported", "turn") if k in data})
            else:
                ex["status"], ex["reported"] = data, True
        elif ev_type == "labels" and isinstance(data.get("labels"), dict):
            ex["labels"] = data["labels"]
        elif ev_type == "size":
            ex.update({k: data[k] for k in ("cols", "rows") if k in data})
            self.hc_terminals[addr] = ex
            return None
        elif ev_type in _HC_FIELDS:
            if ev_type in ("finished", "lost"):
                ex["state"], ex["status"] = "finished", None
            elif ev_type == "restarted":
                ex["state"] = "live"
            ex.update({k: data[k] for k in _HC_FIELDS[ev_type] if k in data})
        else:
            return None
        self.hc_terminals[addr] = ex
        return ex

    async def _sync_hc_terminal_to_herdr(self, terminal: dict[str, Any], *, binding: Binding | None = None) -> None:
        if not (addr := str(terminal.get("address") or "").strip()):
            return
        verified = binding is not None
        if binding is None and (binding := self.store.get_by_hc(addr)) is None:
            labels = terminal.get("labels") or {}
            pid = labels.get("tui.pane")
            if not (pid and labels.get("tui.attached") != "0" and pid in self.panes):
                return
            p = self.panes[pid]
            binding = self.store.bind(pid, addr, str(p.get("workspace_id", labels.get("tui.ws", ""))), str(p.get("tab_id", labels.get("tui.tab", ""))))
            verified = True

        pane_id, ps = binding.pane_id, self._pane_sync.setdefault(binding.pane_id, _PaneSync())
        async with ps.lock:
            if not verified and ((binding := self.store.get_by_pane(pane_id)) is None or binding.hc_address != addr):
                return
            mapped = map_hc_terminal_to_herdr(terminal, self.cfg.error_as, ps.agent, ps.hc_state)
            if ps.digest == (digest := mapped.digest_key()):
                return
            seq = self.store.next_seq(pane_id, 5)
            try:
                if (rep := mapped.agent_report) is not None:
                    if ps.agent and ps.agent != rep.agent:
                        await self.herdr.release_agent(pane_id=pane_id, source=self.cfg.source_id, agent=ps.agent, seq=seq)
                        ps.agent, seq = None, seq + 1
                    base_kw = {"pane_id": pane_id, "source": self.cfg.source_id, "agent": rep.agent, "state": rep.state, "message": rep.message}
                    held = ps.agent == rep.agent
                    for attempt in range(2):
                        try:
                            if not held:
                                await self.herdr.report_agent(**base_kw, seq=seq, resume_argv=None)
                                ps.agent, seq = rep.agent, seq + 1
                                if rep.resume_argv:
                                    try:
                                        await self.herdr.report_agent(**base_kw, seq=seq, resume_argv=rep.resume_argv)
                                    except HerdrError as exc:
                                        if exc.code not in ("resume_not_accepted", "invalid_resume_argv"):
                                            raise
                            else:
                                await self.herdr.report_agent(**base_kw, seq=seq, resume_argv=rep.resume_argv)
                            seq += 1
                            break
                        except HerdrError as exc:
                            if not (held and attempt == 0 and exc.code == "resume_not_accepted"):
                                raise
                            held, seq = False, self.store.next_seq(pane_id, 3)
                elif mapped.release_agent:
                    await self.herdr.release_agent(pane_id=pane_id, source=self.cfg.source_id, agent=mapped.release_agent, seq=seq)
                    ps.agent, seq = None, seq + 1

                meta = mapped.metadata_report
                await self.herdr.report_metadata(
                    pane_id=pane_id, source=self.cfg.source_id, title=meta.title, display_agent=meta.display_agent,
                    clear_display_agent=meta.display_agent is None, state_labels=meta.state_labels or None,
                    clear_state_labels=not bool(meta.state_labels), tokens=meta.tokens, seq=seq,
                )
                if mapped.notify_blocked and self.cfg.notify_on_blocked:
                    ws_name = (terminal.get("labels") or {}).get("tui.ws_name") or binding.workspace_id
                    await self.herdr.notify(title=f"Approval needed ({ws_name} / {pane_id})", body=mapped.blocked_message)

                st = terminal.get("status")
                ps.hc_state = str(st["state"]) if (isinstance(st, dict) and st.get("state")) else None
                ps.digest = digest
            except (OSError, HerdrError) as exc:
                self._err("sync_to_herdr", exc, pane=pane_id, hc=addr)
                if isinstance(exc, HerdrError) and "not_found" in exc.code:
                    self.store.unbind_pane(pane_id)
                    self._clear_pane(pane_id)
                    await self._detach_or_kill(pane_id, addr)
                return
            if not mapped.is_live:
                self.store.unbind_hc(addr)
        self._gc_pane_sync(pane_id, ps)

    async def _run_stream(
        self, name: str, stream_fn: Callable[[], AsyncIterator[dict[str, Any]]],
        handler: Callable[[dict[str, Any]], Awaitable[None]], *, before: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        backoff = 0.5
        while not self._stop_event.is_set():
            try:
                if before:
                    await before()
                backoff = 0.5
                async for evt in stream_fn():
                    if self._stop_event.is_set():
                        break
                    await handler(evt)
                if not self._stop_event.is_set():
                    raise ConnectionResetError(f"{name} stream closed unexpectedly")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if name == "herdr":
                    self._herdr_connected, self._herdr_reconnects = False, self._herdr_reconnects + 1
                else:
                    self._hc_connected, self._hc_reconnects = False, self._hc_reconnects + 1
                delay = min(backoff, 10.0) * (0.8 + random.random() * 0.4)
                self._err(f"{name}_disconnect", exc, retry_s=f"{delay:.1f}")
                self._write_status()
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                except TimeoutError:
                    pass
                backoff = min(backoff * 2.0, 10.0)

    async def run(self) -> None:
        """Run both event loops under an exclusive process lock until stopped."""
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        lock_fh = (self.cfg.state_dir / "daemon.lock").open("a+")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            lock_fh.close()
            raise RuntimeError(f"Another herdr-bridge daemon is already running for {self.cfg.state_dir}.") from exc
        my_pid = str(os.getpid())
        _atomic_write(self.cfg.pid_path, my_pid)
        self._write_status()
        tasks = [
            asyncio.create_task(self._run_stream("herdr", lambda: self.herdr.subscribe_events(HERDR_SUBSCRIPTIONS), self.handle_herdr_event, before=self.reconcile_all)),
            asyncio.create_task(self._run_stream("hc", lambda: subscribe_hc_events(self.cfg.hc_bin), self.handle_hc_event)),
        ]
        try:
            await self._stop_event.wait()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.hc.close()
            try:
                if self.cfg.pid_path.exists() and self.cfg.pid_path.read_text(encoding="utf-8").strip() == my_pid:
                    self.cfg.pid_path.unlink(missing_ok=True)
                self.cfg.status_path.unlink(missing_ok=True)
            except OSError:
                pass
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            lock_fh.close()


def run_daemon_blocking(cfg: BridgeConfig) -> int:
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    daemon = BridgeDaemon(cfg)

    async def _runner() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, daemon.request_stop)
            except NotImplementedError:
                pass
        await daemon.run()

    asyncio.run(_runner())
    return 0
