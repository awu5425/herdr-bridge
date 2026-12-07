"""Pure mapping logic between Herdr topology and hc terminal state/labels."""

from __future__ import annotations

import hashlib
import re
from typing import Any, NamedTuple

from .config import VALID_ERROR_MODES, validate_name_template

_BRIDGE_SPACE_PREFIX = "spb0d6e0"

_DISALLOWED = re.compile(r"[^a-z0-9_-]+")
_MULTI_DASH = re.compile(r"[-_]{2,}")
_DEFAULT_TPL = "{ws_slug}-{pane_short}"
# Herdr 0.9.5 ignores pane.report_agent for Antigravity aliases; report as "hc" + preserve display_agent.
_AGENT_FALLBACKS = frozenset({"agy", "antigravity", "antigravity-cli"})
_STATE_MAP = {"working": "working", "blocked": "blocked", "idle": "idle", "done": "idle"}


class HerdrAgentReport(NamedTuple):
    agent: str
    state: str
    message: str | None
    resume_argv: list[str]


class HerdrMetadataReport(NamedTuple):
    title: str | None
    display_agent: str | None
    state_labels: dict[str, str]
    tokens: dict[str, str]


class MappedHcUpdate(NamedTuple):
    hc_address: str
    is_live: bool
    agent_report: HerdrAgentReport | None
    release_agent: str | None
    metadata_report: HerdrMetadataReport
    notify_blocked: bool
    blocked_message: str | None

    def digest_key(self) -> tuple[Any, ...]:
        ar, mr = self.agent_report, self.metadata_report
        return (
            (ar.agent, ar.state, ar.message, tuple(ar.resume_argv)) if ar else None,
            self.release_agent, mr.title, mr.display_agent,
            tuple(sorted(mr.state_labels.items())), tuple(sorted(mr.tokens.items())),
        )


def slugify_hc_component(text: str, fallback: str = "ws") -> str:
    """Sanitize arbitrary text into lowercase [a-z0-9_-] suitable for hc names."""
    return _MULTI_DASH.sub("-", _DISALLOWED.sub("-", text.strip().lower())).strip("-_") or fallback


def build_hc_name(
    ws_label: str, ws_id: str, pane_id: str, existing_names: set[str], template: str = _DEFAULT_TPL
) -> str:
    """Generate a unique <=32 char hc name matching [a-z0-9_-]{1,32} in O(log K) collisions."""
    if not template:
        raise ValueError("template must be non-empty when calling build_hc_name")
    if template != _DEFAULT_TPL:
        validate_name_template(template)
    ws_id_slug = slugify_hc_component(ws_id, "ws")
    ws_slug = slugify_hc_component(ws_label, ws_id_slug)
    pane_short = slugify_hc_component(pane_id.split(":")[-1], "pane")
    raw = f"{ws_slug}-{pane_short}" if template == _DEFAULT_TPL else template.format(
        ws_slug=ws_slug, pane_short=pane_short, ws_id=ws_id_slug
    )
    base = slugify_hc_component(raw, f"{ws_id_slug}-{pane_short}")
    if (cand := base[:32].strip("-_") or "pane") not in existing_names:
        return cand

    def _suf(i: int) -> str:
        s = f"-{i}"
        return f"{base[: 32 - len(s)].strip('-_') or 'p'}{s}"

    lo, hi, step = 1, 2, 1
    while _suf(hi) in existing_names:
        lo, hi, step = hi, hi + step, step * 2
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if _suf(mid) in existing_names else (lo, mid)
    return _suf(hi)


def build_hc_labels(
    workspace: dict[str, Any] | None, tab: dict[str, Any] | None,
    pane: dict[str, Any] | None, pane_id: str, attached: bool = True,
) -> dict[str, str]:
    """Build tui.* labels for an hc terminal from Herdr topology objects."""
    if not pane_id.strip():
        raise ValueError("pane_id must be a non-empty string")
    ws, tb, pn = workspace or {}, tab or {}, pane or {}
    ws_id = str(ws.get("workspace_id") or pn.get("workspace_id") or "")
    tab_id = str(tb.get("tab_id") or pn.get("tab_id") or "")
    labels = {
        "tui.ws": ws_id, "tui.ws_name": str(ws.get("label") or ws_id),
        "tui.tab": tab_id, "tui.tab_name": str(tb.get("label") or tab_id),
        "tui.pane": pane_id, "tui.attached": "1" if attached else "0",
    }
    if title := str(pn.get("label") or pn.get("title") or pn.get("terminal_title_stripped") or ""):
        labels["tui.pane_title"] = title[:128]
    return labels


def map_hc_terminal_to_herdr(
    terminal: dict[str, Any], error_as: str = "blocked",
    prev_agent: str | None = None, prev_hc_state: str | None = None,
) -> MappedHcUpdate:
    """Translate an hc Terminal dict into Herdr agent/metadata updates."""
    if not (addr := str(terminal.get("address") or "").strip()):
        raise ValueError(f"hc terminal dict missing non-empty 'address': {terminal!r}")
    if error_as not in VALID_ERROR_MODES:
        raise ValueError(f"Invalid error_as={error_as!r}; expected one of: {', '.join(VALID_ERROR_MODES)}")

    is_live = terminal.get("state") == "live"
    status = terminal.get("status") if isinstance(terminal.get("status"), dict) else None
    fg = terminal.get("foreground") if isinstance(terminal.get("foreground"), dict) else None
    hc_name = str(terminal.get("name") or addr)
    tokens = {"hc_addr": addr, "hc_state": str(terminal.get("state") or "unknown")}
    if terminal.get("name"):
        tokens["hc_name"] = str(terminal["name"])[:64]
    if fg and fg.get("name"):
        tokens["hc_fg"] = str(fg["name"])[:64]

    if not is_live or status is None:
        title = f"[hc:{hc_name} exited]" if not is_live else (str(terminal.get("title") or "").strip() or f"[hc:{hc_name}]")
        return MappedHcUpdate(addr, is_live, None, prev_agent, HerdrMetadataReport(title, None, {}, tokens), False, None)

    raw_state = str(status.get("state") or "unknown")
    tokens["hc_agent_state"] = raw_state
    agent_label = str(status.get("app") or (fg or {}).get("name") or terminal.get("template") or "hc")
    cleaned = slugify_hc_component(agent_label, "hc")[:32]
    report_agent = "hc" if (not cleaned[0].isalpha() or cleaned in _AGENT_FALLBACKS) else cleaned
    herdr_state = error_as if raw_state == "error" else _STATE_MAP.get(raw_state, "unknown")

    parts = [str(status[k]) for k in ("kind", "msg") if status.get(k)]
    if status.get("progress") is not None:
        parts.append(f"{status['progress']}%")
    msg = " · ".join(parts) or None
    state_labels = (
        {"idle": "Done (hc)"} if raw_state == "done" else
        {herdr_state: "Error (hc)"} if raw_state == "error" else
        {"blocked": f"Blocked: {status['kind']}"} if raw_state == "blocked" and status.get("kind") else {}
    )
    title = str(status.get("title") or terminal.get("title") or "").strip() or f"[hc:{hc_name}]"
    return MappedHcUpdate(
        addr, True, HerdrAgentReport(report_agent, herdr_state, msg, ["hb", "attach", addr]), None,
        HerdrMetadataReport(title, agent_label, state_labels, tokens),
        raw_state == "blocked" and prev_hc_state != "blocked",
        msg or f"{agent_label} requires attention in hc {hc_name}",
    )


def _bridge_doc_id(prefix: str, raw_id: str) -> str:
    digest = hashlib.sha256(f"herdr-bridge:{prefix}:{raw_id}".encode()).hexdigest()[:26]
    return f"{prefix}b0d6e0{digest}"


def build_mobile_spaces(
    workspaces: dict[str, dict[str, Any]],
    tabs: dict[str, dict[str, Any]],
    panes: dict[str, dict[str, Any]],
    hc_terminals: dict[str, dict[str, Any]],
    bindings: list[Any],
) -> list[dict[str, Any]]:
    """Build herdr-app Space entries mirroring desktop Herdr workspaces/tabs/panes."""
    # Group live bound panes by workspace -> tab, preserving Herdr order.
    by_ws: dict[str, dict[str, list[Any]]] = {}
    for b in bindings:
        pane = panes.get(b.pane_id)
        if not pane or b.hc_address not in hc_terminals:
            continue
        ws_id = str(pane.get("workspace_id") or b.workspace_id or "")
        tab_id = str(pane.get("tab_id") or b.tab_id or "")
        if not ws_id or not tab_id:
            continue
        by_ws.setdefault(ws_id, {}).setdefault(tab_id, []).append(b)

    ws_order = [wid for wid in workspaces if wid in by_ws] + sorted(wid for wid in by_ws if wid not in workspaces)
    tab_rank = {tid: i for i, tid in enumerate(tabs)}
    spaces: list[dict[str, Any]] = []
    for ws_id in ws_order:
        ws = workspaces.get(ws_id, {})
        ws_tabs = by_ws[ws_id]
        ordered_tids = sorted(ws_tabs, key=lambda tid: (tab_rank.get(tid, 10**9), tid))
        folder = ""
        doc_tabs: list[dict[str, Any]] = []
        for tab_id in ordered_tids:
            tb = tabs.get(tab_id, {})
            tab_doc_id = _bridge_doc_id("tb", tab_id)
            children: list[dict[str, Any]] = []
            for b in ws_tabs[tab_id]:
                pane = panes.get(b.pane_id, {})
                term = hc_terminals.get(b.hc_address, {})
                if not folder:
                    folder = str(pane.get("cwd") or pane.get("foreground_cwd") or term.get("cwd") or "")
                children.append({
                    "content": {"terminal": b.hc_address},
                    "id": _bridge_doc_id("p", b.pane_id),
                    "type": "block",
                })
            if children:
                doc_tabs.append({
                    "id": tab_doc_id,
                    "name": str(tb.get("label") or tab_id),
                    "root": {"children": children, "id": tab_doc_id, "type": "row"},
                })
        if doc_tabs:
            spaces.append({
                "folder": folder,
                "id": _bridge_doc_id("sp", ws_id),
                "name": str(ws.get("label") or ws_id),
                "tabs": doc_tabs,
            })
    return spaces


def extract_bridge_spaces(existing: Any) -> list[dict[str, Any]]:
    """Return bridge-managed space entries currently stored in a herdr-app doc."""
    if not isinstance(existing, dict) or not isinstance(existing.get("spaces"), list):
        return []
    return [
        sp for sp in existing["spaces"]
        if isinstance(sp, dict) and str(sp.get("id") or "").startswith(_BRIDGE_SPACE_PREFIX)
    ]


def merge_herdr_app_doc(existing: Any, bridge_spaces: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge bridge-managed spaces into herdr-app doc without disturbing native spaces."""
    doc = dict(existing) if isinstance(existing, dict) else {}
    raw_spaces = doc.get("spaces") if isinstance(doc.get("spaces"), list) else []
    native_spaces = [
        sp for sp in raw_spaces
        if isinstance(sp, dict) and not str(sp.get("id") or "").startswith(_BRIDGE_SPACE_PREFIX)
    ]
    doc["spaces"] = [*bridge_spaces, *native_spaces]
    return doc
