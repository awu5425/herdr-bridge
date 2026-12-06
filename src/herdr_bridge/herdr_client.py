"""Sync and async Unix socket clients for the Herdr server API."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
from pathlib import Path
from typing import Any
import uuid

_STREAM_LIMIT = 4 * 1024 * 1024  # 4 MiB; prevents LimitOverrunError on large snapshots


class HerdrError(RuntimeError):
    """Error communicating with or returned by the Herdr Unix socket API."""

    def __init__(self, code: str, message: str, *, method: str = "", socket_path: Path | None = None) -> None:
        loc = f" ({socket_path})" if socket_path else ""
        super().__init__(f"{code}{f' [{method}]' if method else ''}: {message}{loc}")
        self.code, self.message, self.method, self.socket_path = code, message, method, socket_path


def _decode(line: bytes, method: str, sock_path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HerdrError("invalid_response", f"malformed JSON ({exc})", method=method, socket_path=sock_path) from exc
    if not isinstance(payload, dict):
        raise HerdrError("invalid_response", f"expected object, got {type(payload).__name__}", method=method, socket_path=sock_path)
    if "error" in payload:
        err = payload["error"] if isinstance(payload["error"], dict) else {}
        raise HerdrError(str(err.get("code", "unknown")), str(err.get("message", "")), method=method, socket_path=sock_path)
    res = payload.get("result", {})
    return res if isinstance(res, dict) else {"value": res}


def _omit_none(**kw: Any) -> dict[str, Any]:
    return {k: v for k, v in kw.items() if v is not None}


class AsyncHerdrClient:
    """Async Unix socket client for Herdr RPCs and event subscriptions."""

    def __init__(self, socket_path: Path, timeout: float = 5.0) -> None:
        if timeout <= 0:
            raise ValueError(f"timeout must be > 0, got {timeout!r}")
        self.socket_path, self.timeout = Path(socket_path), timeout

    async def _request(self, method: str, params: dict[str, Any] | None) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, dict[str, Any]]:
        if not isinstance(method, str) or not method.strip():
            raise ValueError(f"method must be a non-empty string, got {method!r}")
        raw = (json.dumps({"id": uuid.uuid4().hex[:12], "method": method, "params": params or {}}) + "\n").encode()
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.socket_path), limit=_STREAM_LIMIT), timeout=self.timeout
            )
        except (TimeoutError, OSError) as exc:
            raise HerdrError("connect_failed", f"{exc} (is Herdr running?)", method=method, socket_path=self.socket_path) from exc
        try:
            writer.write(raw)
            await asyncio.wait_for(writer.drain(), timeout=self.timeout)
            if not (line := await asyncio.wait_for(reader.readline(), timeout=self.timeout)):
                raise HerdrError("eof", "socket closed before response", method=method, socket_path=self.socket_path)
            return reader, writer, _decode(line, method, self.socket_path)
        except TimeoutError as exc:
            writer.close()
            raise HerdrError("timeout", f"timed out after {self.timeout:.1f}s", method=method, socket_path=self.socket_path) from exc
        except (OSError, ValueError) as exc:
            writer.close()
            raise HerdrError("io_error", str(exc), method=method, socket_path=self.socket_path) from exc
        except Exception:
            writer.close()
            raise

    async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        _, writer, res = await self._request(method, params)
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        return res

    async def ping(self) -> dict[str, Any]:
        return await self.call("ping")

    async def session_snapshot(self) -> dict[str, Any]:
        return (r := await self.call("session.snapshot")).get("snapshot", r)

    async def report_agent(self, **kw: Any) -> dict[str, Any]:
        return await self.call("pane.report_agent", _omit_none(**kw))

    async def release_agent(self, **kw: Any) -> dict[str, Any]:
        return await self.call("pane.release_agent", _omit_none(**kw))

    async def notify(self, title: str, body: str | None = None) -> dict[str, Any]:
        return await self.call("notification.show", _omit_none(title=title, body=body))

    async def report_metadata(self, *, clear_display_agent: bool = False, clear_state_labels: bool = False, **kw: Any) -> dict[str, Any]:
        return await self.call("pane.report_metadata", _omit_none(
            **kw, clear_display_agent=True if clear_display_agent else None, clear_state_labels=True if clear_state_labels else None,
        ))

    async def subscribe_events(self, subscription_types: list[str]) -> AsyncIterator[dict[str, Any]]:
        if not subscription_types:
            raise ValueError("subscription_types must be a non-empty list")
        reader, writer, _ = await self._request("events.subscribe", {"subscriptions": [{"type": t} for t in subscription_types]})
        try:
            while line := await reader.readline():
                try:
                    msg = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise HerdrError("invalid_event", f"malformed JSON: {exc}", method="events.subscribe", socket_path=self.socket_path) from exc
                if isinstance(msg, dict) and "event" in msg:
                    yield msg
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


class HerdrClient:
    """Blocking facade over AsyncHerdrClient for short-lived CLI commands."""

    def __init__(self, socket_path: Path, timeout: float = 5.0) -> None:
        self._async = AsyncHerdrClient(socket_path, timeout=timeout)
        self.socket_path, self.timeout = self._async.socket_path, self._async.timeout

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return asyncio.run(self._async.call(method, params))

    def ping(self) -> dict[str, Any]:
        return self.call("ping")

    def session_snapshot(self) -> dict[str, Any]:
        return (r := self.call("session.snapshot")).get("snapshot", r)
