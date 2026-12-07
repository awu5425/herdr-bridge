"""Pane entry logic for transparently hosting Herdr panes inside hc terminals."""

from __future__ import annotations

import os
import sys
from typing import Any

from .config import BridgeConfig
from .daemon import ensure_daemon_running
from .hc_client import HcCli, HcError
from .herdr_client import HerdrClient, HerdrError
from .mapper import build_hc_labels, build_hc_name
from .state import BindingStore, StateCorruptionError

DETACHED_RETURN_CODE = 10


def should_auto_attach(
    cfg: BridgeConfig, env: dict[str, str] | None = None, workspace_label: str = ""
) -> tuple[bool, str]:
    """Return (allowed, reason) for automatic hc hosting inside a pane."""
    e = env if env is not None else os.environ
    for bad, reason in (
        (cfg.mode != "auto", "mode is not auto"),
        (e.get("HERDR_ENV") != "1", "not inside Herdr (HERDR_ENV != 1)"),
        (not e.get("HERDR_PANE_ID", "").strip(), "HERDR_PANE_ID missing"),
        (bool(e.get("HC_TERMINAL_ID", "").strip()), "already inside hc terminal"),
        (e.get("HERDR_BRIDGE_DISABLE", "").strip() == "1", "HERDR_BRIDGE_DISABLE=1"),
        (e.get("HERDR_WORKSPACE_ID", "").strip() in cfg.exclude_workspaces or (bool(workspace_label) and workspace_label in cfg.exclude_workspaces), "workspace excluded"),
    ):
        if bad:
            return False, reason
    return True, "ok"


def _fetch_topology(herdr: HerdrClient, pane_id: str, env: dict[str, str]) -> tuple[str, str, dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    ws_id, tab_id = env.get("HERDR_WORKSPACE_ID", ""), env.get("HERDR_TAB_ID", "")
    try:
        snap = herdr.session_snapshot()
    except (OSError, HerdrError):
        return ws_id, tab_id, None, None, None
    pane = next((p for p in snap.get("panes", []) if isinstance(p, dict) and str(p.get("pane_id")) == pane_id), None)
    if pane:
        ws_id, tab_id = str(pane.get("workspace_id", ws_id)), str(pane.get("tab_id", tab_id))
    ws = next((w for w in snap.get("workspaces", []) if isinstance(w, dict) and str(w.get("workspace_id")) == ws_id), None)
    tab = next((t for t in snap.get("tabs", []) if isinstance(t, dict) and str(t.get("tab_id")) == tab_id), None)
    return ws_id, tab_id, ws, tab, pane


def enter_pane_session(
    cfg: BridgeConfig, *, auto: bool = True, target_hc: str | None = None,
    command_argv: list[str] | None = None, cwd: str | None = None, history: int = 0,
    herdr_client: HerdrClient | None = None, hc_cli: HcCli | None = None,
    store: BindingStore | None = None, start_daemon: bool = True,
) -> int:
    """Bind current Herdr pane to an hc terminal and attach interactively (0=exited, 10=detached/fallback)."""
    env = dict(os.environ)
    pane_id = env.get("HERDR_PANE_ID", "").strip()
    if auto and not should_auto_attach(cfg, env=env)[0]:
        return DETACHED_RETURN_CODE
    if not pane_id:
        hint = f" Use 'hc attach {target_hc}' directly outside Herdr." if target_hc else " Run inside a Herdr pane."
        print(f"[herdr-bridge] Not inside a Herdr pane (HERDR_PANE_ID unset).{hint}", file=sys.stderr)
        return 1
    if env.get("HC_TERMINAL_ID", "").strip():
        print("[herdr-bridge] Already inside an hc terminal; skipping nested attach.", file=sys.stderr)
        return DETACHED_RETURN_CODE

    hc = hc_cli or HcCli(cfg.hc_bin)
    ws_id, tab_id, ws, tab, pane = _fetch_topology(herdr_client or HerdrClient(cfg.herdr_socket), pane_id, env)
    ws_label = str((ws or {}).get("label") or ws_id)
    if auto and not should_auto_attach(cfg, env=env, workspace_label=ws_label)[0]:
        return DETACHED_RETURN_CODE
    if start_daemon:
        try:
            ensure_daemon_running(cfg)
        except (OSError, RuntimeError) as exc:
            print(f"[herdr-bridge] Warning: daemon failed to start ({exc}); continuing.", file=sys.stderr)

    try:
        bindings = store or BindingStore(cfg.bindings_path)
        labels = build_hc_labels(ws, tab, pane, pane_id=pane_id, attached=True)
        addr: str | None = None
        if target_hc:
            term = hc.get_terminal(target_hc)
            if not term or term.get("state") != "live":
                print(f"[herdr-bridge] hc terminal {target_hc!r} not found or not live. Run 'hc ls'.", file=sys.stderr)
                return 1
            addr = str(term["address"])
            hc.set_labels(addr, labels)
        else:
            if not command_argv:
                if b := bindings.get_by_pane(pane_id):
                    t = hc.get_terminal(b.hc_address)
                    addr = b.hc_address if (t and t.get("state") == "live") else None
                    if not addr:
                        bindings.unbind_pane(pane_id)
                addr = addr or next((str(t["address"]) for t in hc.list_terminals(False) if (t.get("labels") or {}).get("tui.pane") == pane_id and t.get("address")), None)
            if addr:
                hc.set_labels(addr, labels)
            else:
                name: str | None = None
                if cfg.name_template:
                    names = {str(t["name"]) for t in hc.list_terminals(False) if t.get("name")}
                    name = build_hc_name(ws_label, ws_id or "ws", pane_id, names, cfg.name_template)
                created = hc.run_bg_terminal(
                    cwd=cwd or os.getcwd(), name=name,
                    labels=labels, keep=cfg.hc_keep, argv=command_argv, extra_env={"HERDR_BRIDGE_DISABLE": "1"},
                )
                if not (addr := str(created.get("address") or "").strip()):
                    raise HcError(f"hc run payload missing 'address': {created!r}")
        bindings.bind(pane_id, addr, workspace_id=ws_id, tab_id=tab_id)
    except (OSError, HcError, StateCorruptionError, ValueError) as exc:
        print(f"[herdr-bridge] hc unavailable ({exc}); falling back to local shell.", file=sys.stderr)
        return DETACHED_RETURN_CODE

    hc.attach_interactive(addr, history=history)
    try:
        after = hc.get_terminal(addr)
    except (OSError, HcError) as exc:
        print(f"[herdr-bridge] Cannot verify hc {addr} ({exc}); keeping shell open.", file=sys.stderr)
        return DETACHED_RETURN_CODE

    if after and after.get("state") == "live":
        try:
            hc.set_labels(addr, {"tui.attached": "0"})
        except (OSError, HcError) as exc:
            print(f"[herdr-bridge] Warning: failed to mark {addr} detached ({exc}).", file=sys.stderr)
        print(f"\n[herdr-bridge] Detached from hc {addr}. Run 'hb attach {addr}' to return, or 'exit' to close pane.", file=sys.stderr)
        return DETACHED_RETURN_CODE
    bindings.unbind_pane(pane_id)
    return 0
