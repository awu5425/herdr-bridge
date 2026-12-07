"""Sync CLI and async JSON-RPC 2.0 clients for hc (herdr-core)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
import logging
import os
import subprocess
from typing import Any

log = logging.getLogger("herdr_bridge.hc")
_STREAM_LIMIT = 4 * 1024 * 1024  # 4 MiB; avoids LimitOverrunError on large snapshots
_NON_RETRYABLE = frozenset({"terminal.kill", "terminal.rm", "terminal.run", "doc.set"})


class HcError(RuntimeError):
    """Error communicating with or returned by hc."""

    def __init__(self, message: str, *, retryable: bool = False, code: str | None = None) -> None:
        super().__init__(message)
        self.retryable, self.code = retryable, code


async def _drain_stderr(stream: asyncio.StreamReader | None) -> None:
    if stream is None:
        return
    try:
        while line := await stream.readline():
            if text := line.decode("utf-8", errors="replace").rstrip():
                log.warning("op=hc_stderr msg=%s", text[:300])
    except (asyncio.CancelledError, OSError, ValueError):
        return


async def _spawn_connect(hc_bin: str) -> tuple[asyncio.subprocess.Process, asyncio.Task[None]]:
    proc = await asyncio.create_subprocess_exec(
        hc_bin, "connect", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, limit=_STREAM_LIMIT,
    )
    if proc.stdin is None or proc.stdout is None:
        await _terminate(proc)
        raise HcError("hc connect did not attach stdio pipes", retryable=True)
    return proc, asyncio.create_task(_drain_stderr(proc.stderr))


async def _terminate(proc: asyncio.subprocess.Process, task: asyncio.Task[None] | None = None) -> None:
    if task:
        task.cancel()
    if proc.stdin:
        try:
            proc.stdin.close()
        except OSError:
            pass
    if proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except TimeoutError:
            proc.kill()
            await proc.wait()


def _unwrap_term(res: Any) -> dict[str, Any] | None:
    return (res["terminal"] if isinstance(res.get("terminal"), dict) else res) if isinstance(res, dict) else None


def _req_target(target: str) -> str:
    if not target.strip():
        raise ValueError("target must be a non-empty hc address or name")
    return target


class HcCli:
    """Synchronous subprocess wrapper around hc --json commands with timeouts."""

    def __init__(self, hc_bin: str = "hc", timeout: float = 10.0) -> None:
        if not hc_bin.strip() or timeout <= 0:
            raise ValueError(f"hc_bin must be non-empty and timeout > 0 (got {hc_bin!r}, {timeout!r})")
        self.hc_bin, self.timeout = hc_bin, timeout

    def _run_json(self, args: list[str], extra_env: dict[str, str] | None = None) -> Any:
        cmd = [self.hc_bin, *args]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, env={**os.environ, **extra_env} if extra_env else None, timeout=self.timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise HcError(f"{' '.join(cmd)} timed out after {self.timeout:.1f}s", retryable=True) from exc
        except OSError as exc:
            raise HcError(f"failed to execute {self.hc_bin!r}: {exc}", retryable=True) from exc
        if proc.returncode != 0:
            raise HcError(f"{' '.join(cmd)} failed: {proc.stderr.strip() or proc.stdout.strip() or f'exit {proc.returncode}'}")
        if not (out := proc.stdout.strip()):
            return {}
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            raise HcError(f"{' '.join(cmd)} emitted invalid JSON: {exc}") from exc

    def server_status(self) -> dict[str, Any]:
        return res if isinstance(res := self._run_json(["server", "status", "--json"]), dict) else {}

    def list_terminals(self, include_finished: bool = False) -> list[dict[str, Any]]:
        res = self._run_json(["ls", "--json", *(["--all"] if include_finished else [])])
        return list(res.get("terminals", [])) if isinstance(res, dict) else (list(res) if isinstance(res, list) else [])

    def get_terminal(self, target: str) -> dict[str, Any] | None:
        try:
            return _unwrap_term(self._run_json(["get", "--json", _req_target(target)]))
        except HcError:
            return None

    def set_labels(self, target: str, labels: dict[str, str]) -> None:
        _req_target(target)
        if pairs := [f"{k}={v}" for k, v in labels.items()]:
            self._run_json(["label", "--json", target, *pairs])

    def run_bg_terminal(
        self, *, cwd: str, name: str | None = None, labels: dict[str, str] | None = None,
        keep: bool = True, argv: list[str] | None = None, extra_env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        args = ["run", "--bg", "--json", "--no-parent", "--outlive-parent", "--cwd", cwd]
        args += (["--keep"] if keep else []) + (["--name", name] if name else [])
        for k, v in (labels or {}).items():
            args.extend(["--label", f"{k}={v}"])
        args += ["--", *argv] if argv else []
        if not (term := _unwrap_term(self._run_json(args, extra_env=extra_env))) or not term.get("address"):
            raise HcError(f"hc run payload missing 'address': {term!r}")
        return term

    def attach_interactive(self, target: str, history: int = 0) -> int:
        return subprocess.run([self.hc_bin, "attach", *(["--history", str(history)] if history > 0 else []), _req_target(target)], check=False).returncode


class AsyncHcRpc:
    """Persistent JSON-RPC 2.0 client over `hc connect` stdio with stderr draining."""

    def __init__(self, hc_bin: str = "hc", timeout: float = 10.0) -> None:
        if timeout <= 0:
            raise ValueError(f"timeout must be > 0, got {timeout!r}")
        self.hc_bin, self.timeout = hc_bin, timeout
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._lock, self._next_id = asyncio.Lock(), 1

    async def _send_locked(self, method: str, params: dict[str, Any]) -> Any:
        if self._proc is None or self._proc.returncode is not None:
            self._proc, self._stderr_task = await _spawn_connect(self.hc_bin)
            if method != "hello":
                await self._send_locked("hello", {})
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise HcError(f"hc connect pipes unavailable during {method}", retryable=True)
        req_id, self._next_id = self._next_id, self._next_id + 1
        try:
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n").encode())
            await asyncio.wait_for(proc.stdin.drain(), timeout=self.timeout)
            while True:
                if not (line := await asyncio.wait_for(proc.stdout.readline(), timeout=self.timeout)):
                    raise HcError(f"hc connect closed during {method}", retryable=True)
                msg = json.loads(line.decode("utf-8"))
                if not isinstance(msg, dict) or msg.get("id") != req_id:
                    continue
                if "error" in msg:
                    err = msg["error"] if isinstance(msg["error"], dict) else {}
                    raise HcError(f"{method} rejected ({err.get('code')}): {err.get('message')}", retryable=False, code=str(err.get("code", "")))
                return msg.get("result", {})
        except HcError:
            raise
        except (OSError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise HcError(f"hc connect transport failure during {method}: {exc}", retryable=True) from exc

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        async with self._lock:
            try:
                return await self._send_locked(method, params or {})
            except HcError as exc:
                if not exc.retryable or method in _NON_RETRYABLE:
                    raise
                log.warning("op=hc_rpc_reconnect method=%s err=%s", method, exc)
                await self.close()
                return await self._send_locked(method, params or {})

    async def list_terminals(self, include_all: bool = False) -> list[dict[str, Any]]:
        return list((await self.call("terminal.list", {"all": include_all})).get("terminals", []))

    async def set_labels(self, terminal: str, labels: dict[str, str]) -> None:
        if labels:
            await self.call("terminal.label", {"terminal": terminal, "labels": labels})

    async def kill_terminal(self, terminal: str) -> dict[str, Any]:
        return await self.call("terminal.kill", {"terminal": terminal})

    async def get_doc(self, name: str) -> tuple[Any, int]:
        res = await self.call("doc.get", {"name": name})
        return res.get("value"), int(res.get("version", 0))

    async def set_doc(self, name: str, value: Any, version: int) -> int:
        res = await self.call("doc.set", {"name": name, "value": value, "version": version})
        return int(res.get("version", version + 1))

    async def close(self) -> None:
        if self._proc:
            await _terminate(self._proc, self._stderr_task)
            self._proc = self._stderr_task = None


async def subscribe_hc_events(hc_bin: str = "hc", timeout: float = 10.0) -> AsyncIterator[dict[str, Any]]:
    """Open a dedicated `hc connect` stream subscribed to terminal events."""
    proc, stderr_task = await _spawn_connect(hc_bin)
    try:
        if proc.stdin is None or proc.stdout is None:
            raise HcError("hc connect pipes missing", retryable=True)
        proc.stdin.write(
            b'{"jsonrpc":"2.0","id":1,"method":"hello","params":{}}\n'
            b'{"jsonrpc":"2.0","id":2,"method":"events.subscribe","params":{}}\n'
        )
        await asyncio.wait_for(proc.stdin.drain(), timeout=timeout)
        got_ack = False
        while True:
            coro = proc.stdout.readline()
            if not (line := await (asyncio.wait_for(coro, timeout=timeout) if not got_ack else coro)):
                break
            try:
                msg = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HcError(f"hc event stream invalid JSON: {exc}", retryable=True) from exc
            if not isinstance(msg, dict) or msg.get("id") == 1:
                continue
            if msg.get("id") == 2:
                if "error" in msg:
                    raise HcError(f"events.subscribe rejected: {msg['error']}", retryable=False)
                got_ack = True
                yield {"type": "snapshot", "result": msg.get("result", {})}
            elif (method := msg.get("method")) in ("missed", "event"):
                yield {"type": method, "params": msg.get("params", {})}
    finally:
        await _terminate(proc, stderr_task)
