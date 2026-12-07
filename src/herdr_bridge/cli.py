"""Command-line interface for herdr-bridge (`hb`)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import sys
import time

from . import __version__
from .config import BridgeConfig, ConfigError, default_config_path, load_config
from .daemon import ensure_daemon_running, is_pid_alive, read_daemon_pid, run_daemon_blocking
from .hc_client import HcCli, HcError
from .herdr_client import HerdrClient, HerdrError
from .pane_entry import DETACHED_RETURN_CODE, enter_pane_session
from .state import BindingStore, StateCorruptionError

HOOK_START = "# >>> herdr-bridge initialize >>>"
HOOK_END = "# <<< herdr-bridge initialize <<<"


def _cursor_fix_snippet(shell: str) -> str:
    """Restore cursor to bottom line after agy/antigravity exits so prompts never overwrite mid-screen."""
    seq = r"\033[r\033[999;1H\n\033[?25h\033[0m"
    if shell == "zsh":
        return (
            'if [[ $- == *i* ]] && { [[ "${HERDR_ENV:-}" == "1" ]] || [[ -n "${HC_TERMINAL_ID:-}" ]]; }; then\n'
            "  _hb_preexec() {\n"
            "    local _w\n"
            "    for _w in ${(z)1}; do\n"
            '      case "$_w" in *=*) continue ;; esac\n'
            '      case "${_w:t}" in agy|agy-*|antigravity|antigravity-*) _hb_fix_agy=1 ;; esac\n'
            "      break\n"
            "    done\n"
            "  }\n"
            "  _hb_precmd() {\n"
            "    local _rc=$?\n"
            '    if [[ "${_hb_fix_agy:-0}" == "1" ]]; then\n'
            "      _hb_fix_agy=0\n"
            f"      printf '{seq}'\n"
            "    fi\n"
            "    return $_rc\n"
            "  }\n"
            "  autoload -Uz add-zsh-hook\n"
            "  add-zsh-hook -d preexec _hb_preexec 2>/dev/null\n"
            "  add-zsh-hook -d precmd _hb_precmd 2>/dev/null\n"
            "  add-zsh-hook preexec _hb_preexec\n"
            "  add-zsh-hook precmd _hb_precmd\n"
            "fi\n"
        )
    return (
        'if [[ $- == *i* ]] && { [[ "${HERDR_ENV:-}" == "1" ]] || [[ -n "${HC_TERMINAL_ID:-}" ]]; }; then\n'
        "  _hb_debug_trap() {\n"
        '    [[ -z "${_hb_in_prompt:-}" ]] || return 0\n'
        "    local _w\n"
        "    local -a _words\n"
        '    read -ra _words <<< "$1"\n'
        '    for _w in "${_words[@]}"; do\n'
        '      case "$_w" in *=*) continue ;; esac\n'
        '      case "${_w##*/}" in agy|agy-*|antigravity|antigravity-*) _hb_fix_agy=1 ;; esac\n'
        "      break\n"
        "    done\n"
        "  }\n"
        "  _hb_post_cmd() {\n"
        "    local _rc=$?\n"
        "    _hb_in_prompt=1\n"
        '    if [[ "${_hb_fix_agy:-0}" == "1" ]]; then\n'
        "      _hb_fix_agy=0\n"
        f"      printf '{seq}'\n"
        "    fi\n"
        "    unset _hb_in_prompt\n"
        "    return $_rc\n"
        "  }\n"
        '  if [[ -z "$(trap -p DEBUG)" ]]; then\n'
        "    trap '_hb_debug_trap \"$BASH_COMMAND\"' DEBUG\n"
        "  fi\n"
        '  if [[ "${PROMPT_COMMAND[*]:-}" != *_hb_post_cmd* ]]; then\n'
        '    if [[ "$(declare -p PROMPT_COMMAND 2>/dev/null)" == "declare -a"* ]]; then\n'
        '      PROMPT_COMMAND=(_hb_post_cmd "${PROMPT_COMMAND[@]}")\n'
        "    else\n"
        '      PROMPT_COMMAND="_hb_post_cmd${PROMPT_COMMAND:+;$PROMPT_COMMAND}"\n'
        "    fi\n"
        "  fi\n"
        '  if [[ -n "${HC_TERMINAL_ID:-}" ]] && [[ -n "${PS1:-}" ]]; then\n'
        r"""    for _hb_osc in '\[\e]0;|\a\]' '\[\e]2;|\a\]' '\[\033]0;|\a\]' '\[\033]0;|\007\]' '\[\033]2;|\a\]' '\[\033]2;|\007\]'; do""" + "\n"
        '      _hb_s="${_hb_osc%%|*}"\n'
        '      _hb_e="${_hb_osc#*|}"\n'
        '      case "$PS1" in\n'
        '        *"$_hb_s"*"$_hb_e"*)\n'
        '          PS1="${PS1%%"$_hb_s"*}${PS1#*"$_hb_e"}"\n'
        '          if [[ -z "${_hb_title_inited:-}" ]]; then\n'
        "            _hb_title_inited=1\n"
        r"            printf '\033]0;%s\007' " + '"${PWD##*/}"\n'
        "          fi\n"
        "          ;;\n"
        "      esac\n"
        "    done\n"
        "    unset _hb_osc _hb_s _hb_e\n"
        "  fi\n"
        "fi\n"
    )


def _hook_snippet(hb_bin: str = "hb", shell: str = "bash") -> str:
    q = shlex.quote(hb_bin)
    return (
        "# Auto-host interactive Herdr panes inside persistent hc terminals\n"
        'if [[ $- == *i* ]] && [[ "${HERDR_ENV:-}" == "1" ]] && [[ -n "${HERDR_PANE_ID:-}" ]] '
        '&& [[ -z "${HC_TERMINAL_ID:-}" ]] && [[ "${HERDR_BRIDGE_DISABLE:-}" != "1" ]]; then\n'
        f"  if command -v {q} >/dev/null 2>&1; then\n    {q} pane-entry\n    _hb_rc=$?\n"
        "    if [[ $_hb_rc -eq 0 ]]; then\n      exit 0\n    fi\n    unset _hb_rc\n  fi\nfi\n"
        + _cursor_fix_snippet(shell)
    )


def _rc_file(shell: str) -> Path:
    return Path.home() / (".zshrc" if shell == "zsh" else ".bashrc")


def _splice_hook(existing: str, block: str, rc_path: Path) -> str:
    has_s, has_e = HOOK_START in existing, HOOK_END in existing
    if has_s != has_e:
        raise ValueError(f"Corrupted herdr-bridge hook markers in {rc_path}; repair manually.")
    if has_s:
        s, e = existing.index(HOOK_START), existing.index(HOOK_END)
        if e < s:
            raise ValueError(f"Reversed herdr-bridge hook markers in {rc_path}; repair manually.")
        e += len(HOOK_END) + (1 if existing[e + len(HOOK_END) : e + len(HOOK_END) + 1] == "\n" else 0)
        return existing[:s] + block + existing[e:]
    return existing + (("\n" if existing and not existing.endswith("\n") else "") + block if block else "")


def _extract_hc_state(term: dict) -> str:
    raw = term.get("status")
    state = raw.get("state") if isinstance(raw, dict) else (raw if isinstance(raw, str) else None)
    return str(state or term.get("state") or "missing")


def _cmd_ls(cfg: BridgeConfig, as_json: bool) -> int:
    ws_m, tab_m, pane_m, term_m = {}, {}, {}, {}
    try:
        snap = HerdrClient(cfg.herdr_socket).session_snapshot()
        ws_m = {str(w["workspace_id"]): w for w in snap.get("workspaces", [])}
        tab_m = {str(t["tab_id"]): t for t in snap.get("tabs", [])}
        pane_m = {str(p["pane_id"]): p for p in snap.get("panes", [])}
    except (OSError, HerdrError):
        pass
    try:
        term_m = {str(t["address"]): t for t in HcCli(cfg.hc_bin).list_terminals(False)}
    except (OSError, HcError):
        pass
    rows = []
    for b in BindingStore(cfg.bindings_path).all_bindings():
        p = pane_m.get(b.pane_id, {})
        w = ws_m.get(str(p.get("workspace_id", b.workspace_id)), {})
        tb = tab_m.get(str(p.get("tab_id", b.tab_id)), {})
        tm = term_m.get(b.hc_address, {})
        rows.append({
            "workspace_id": w.get("workspace_id", b.workspace_id), "workspace": w.get("label", b.workspace_id),
            "tab": tb.get("label", b.tab_id), "pane_id": b.pane_id, "hc_address": b.hc_address,
            "hc_name": tm.get("name") or tm.get("title") or "", "hc_state": _extract_hc_state(tm),
        })
    if as_json:
        print(json.dumps({"bindings": rows}, indent=2))
    elif not rows:
        print("No active herdr-bridge pane bindings.")
    else:
        hdr = f"{'WORKSPACE':<18} {'TAB':<12} {'PANE':<10} {'HC':<6} {'HC_NAME':<24} {'STATE':<10}"
        print(f"{hdr}\n{'-' * len(hdr)}")
        for r in rows:
            print(f"{str(r['workspace'])[:18]:<18} {str(r['tab'])[:12]:<12} {str(r['pane_id'])[:10]:<10} "
                  f"{str(r['hc_address'])[:6]:<6} {str(r['hc_name'])[:24]:<24} {str(r['hc_state'])[:10]:<10}")
    return 0


def _cmd_doctor(cfg: BridgeConfig) -> int:
    ok, cfg_path = True, default_config_path()
    hb = shutil.which(cfg.herdr_bin) or (cfg.herdr_bin if Path(cfg.herdr_bin).exists() else None)
    hc = shutil.which(cfg.hc_bin) or (cfg.hc_bin if Path(cfg.hc_bin).exists() else None)
    print(f"herdr-bridge : {__version__}\nconfig       : {cfg_path} ({'exists' if cfg_path.exists() else 'defaults'})"
          f"\nmode         : {cfg.mode} (on_pane_close={cfg.on_pane_close})\nherdr bin    : {hb or 'MISSING'}\nhc bin       : {hc or 'MISSING'}")
    for label, fn in (
        ("herdr socket", lambda: f"OK ({cfg.herdr_socket}, v{HerdrClient(cfg.herdr_socket).ping().get('version')})"),
        ("hc server   ", lambda: f"OK ({HcCli(cfg.hc_bin).server_status().get('core', {}).get('name', 'running')})"),
    ):
        try:
            print(f"{label} : {fn()}")
        except (OSError, HerdrError, HcError) as exc:
            print(f"{label} : FAIL ({exc})")
            ok = False
    pid = read_daemon_pid(cfg)
    print(f"daemon       : {'running (pid ' + str(pid) + ')' if pid else 'stopped'}")
    if cfg.status_path.exists():
        try:
            ds = json.loads(cfg.status_path.read_text(encoding="utf-8"))
            print(f"daemon sync  : herdr={ds.get('herdr_connected')} hc={ds.get('hc_connected')} "
                  f"bindings={ds.get('bindings')} reconnects=({ds.get('herdr_reconnects', 0)}/{ds.get('hc_reconnects', 0)})")
            if ds.get("last_error"):
                print(f"last error   : {ds['last_error']}")
        except (OSError, json.JSONDecodeError) as exc:
            print(f"daemon sync  : UNREADABLE ({exc})")
    rc = _rc_file("zsh" if "zsh" in os.environ.get("SHELL", "") else "bash")
    print(f"shell hook   : {'installed' if (rc.exists() and HOOK_START in rc.read_text(encoding='utf-8')) else 'not installed'} ({rc})")
    return 0 if ok else 1


def _cmd_daemon(cfg: BridgeConfig, action: str) -> int:
    if action == "run":
        return run_daemon_blocking(cfg)
    if action == "start":
        print(f"herdr-bridge daemon running (pid {ensure_daemon_running(cfg)})")
        return 0
    if action == "status":
        if (pid := read_daemon_pid(cfg)) is None:
            print("herdr-bridge daemon is stopped.")
            return 1
        print(f"herdr-bridge daemon running (pid {pid})")
        if cfg.status_path.exists():
            print(cfg.status_path.read_text(encoding="utf-8"))
        return 0
    if action == "stop":
        if (pid := read_daemon_pid(cfg)) is None:
            print("herdr-bridge daemon is already stopped.")
            return 0
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return 0
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and is_pid_alive(pid):
            time.sleep(0.05)
        if is_pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        print(f"Stopped herdr-bridge daemon (pid {pid}).")
        return 0
    if not cfg.log_path.exists():
        print(f"No daemon log at {cfg.log_path}")
        return 0
    print("\n".join(cfg.log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]))
    return 0


def build_parser() -> argparse.ArgumentParser:
    sh = "zsh" if "zsh" in os.environ.get("SHELL", "") else "bash"
    p = argparse.ArgumentParser(prog="hb", description="Bridge Herdr TUI workspaces/panes with hc persistent terminals.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("pane-entry")
    h = sub.add_parser("hook-init")
    h.add_argument("shell", choices=["bash", "zsh"], nargs="?", default="bash")
    h.add_argument("--bin", default="hb")
    ins = sub.add_parser("install-hook")
    ins.add_argument("--shell", choices=["bash", "zsh"], default=sh)
    ins.add_argument("--bin", default="hb")
    sub.add_parser("uninstall-hook").add_argument("--shell", choices=["bash", "zsh"], default=sh)
    att = sub.add_parser("attach")
    att.add_argument("target", nargs="?")
    att.add_argument("--history", type=int, default=0)
    sub.add_parser("run").add_argument("argv", nargs=argparse.REMAINDER)
    sub.add_parser("ls").add_argument("--json", action="store_true")
    sub.add_parser("status")
    sub.add_parser("doctor")
    sub.add_parser("daemon").add_argument("action", choices=["start", "stop", "status", "run", "logs"])
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = load_config()
        if args.cmd == "pane-entry":
            return enter_pane_session(cfg, auto=True)
        if args.cmd == "hook-init":
            print(_hook_snippet(args.bin, args.shell), end="")
            return 0
        if args.cmd == "install-hook":
            rc, q = _rc_file(args.shell), shlex.quote(args.bin)
            block = f'{HOOK_START}\neval "$({q} hook-init {args.shell} --bin {q})"\n{HOOK_END}\n'
            rc.write_text(_splice_hook(rc.read_text(encoding="utf-8") if rc.exists() else "", block, rc), encoding="utf-8")
            print(f"Installed herdr-bridge hook into {rc}")
            return 0
        if args.cmd == "uninstall-hook":
            rc = _rc_file(args.shell)
            if rc.exists() and (HOOK_START in (txt := rc.read_text(encoding="utf-8")) or HOOK_END in txt):
                rc.write_text(_splice_hook(txt, "", rc), encoding="utf-8")
                print(f"Removed herdr-bridge hook from {rc}")
            else:
                print(f"Hook not present in {rc}")
            return 0
        if args.cmd == "attach":
            rc = enter_pane_session(cfg, auto=False, target_hc=args.target, history=args.history)
            return 0 if rc == DETACHED_RETURN_CODE else rc
        if args.cmd == "run":
            cmd_argv = list(args.argv[1:] if args.argv and args.argv[0] == "--" else args.argv)
            rc = enter_pane_session(cfg, auto=False, command_argv=cmd_argv or None)
            return 0 if rc == DETACHED_RETURN_CODE else rc
        if args.cmd == "ls":
            return _cmd_ls(cfg, as_json=args.json)
        if args.cmd in ("status", "doctor"):
            return _cmd_doctor(cfg)
        if args.cmd == "daemon":
            return _cmd_daemon(cfg, args.action)
    except (ConfigError, StateCorruptionError, HerdrError, HcError, ValueError, RuntimeError) as exc:
        print(f"[herdr-bridge] Error: {exc}", file=sys.stderr)
        return 2 if isinstance(exc, (ConfigError, ValueError)) else 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
