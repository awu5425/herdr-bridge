# Changelog

All notable changes to `herdr-bridge` are documented in this file.

## [0.2.0] - 2026-12-07

### Added
- **Mobile `Spaces` Mirroring (`sync_mobile_spaces = true`)**: Automatically mirrors desktop Herdr workspaces, tabs, and split panes (including plain Linux shell tabs) into `hc`'s `herdr-app` document via atomic CAS (`doc.get`/`doc.set`), preserving native non-bridge Spaces and self-healing on external `doc` overwrites.
- **SQLite WAL B-Tree State Store (`bindings.db`)**: Replaced flat-file `bindings.json` O(N²) full-file rewrites with indexed `sqlite3` WAL persistence (`PRIMARY KEY(pane_id)`, `UNIQUE(hc_address)`, workspace/tab indexes) and batch transactions, delivering **~184x** speedup on reconciliation and event bursts (N=200).
- **Nanosecond HLC Sequence Generator**: Zero-disk-I/O monotonic `uint64` `next_seq()` resilient to wall-clock jumps.
- **Post-`agy` Cursor & Title Protection**: Shell hook (`hb hook-init`) resets terminal scroll region and moves cursor cleanly to the bottom row after `agy`/`antigravity` exits (preserving `$?`), and strips embedded `PS1` OSC-0 title overwrites inside `hc` terminals so mobile titles remain synced after agent exit.
- **Daemon Cgroup Isolation**: `hb daemon start` launches via `systemd-run --user` when available (with `SIGHUP` ignored and `start_new_session` fallback) so closing a Herdr/`hc` pane never kills the background daemon; enforced single-instance `daemon.lock`.
- **Fail-Fast Validation & 3AM Observability**: Strict `ConfigError` / `StateCorruptionError` validation, structured `op=... pane=... hc=... err=...` logs, reconnect counters and `last_error` in `daemon-status.json` & `hb doctor`.
- **Hardening Test Suite (`tests/test_hardening.py`)**: 12 concurrency, real Unix socket, oversized-frame, stderr-drain, and incident-blocking tests (27 tests total).

### Changed
- Default `name_template` changed to `""` (omitting static `hc --name` so mobile Herdr displays dynamic `Terminal.title`; set `name_template = "{ws_slug}-{pane_short}"` in `config.toml` to restore static naming).
- `build_hc_name()` upgraded to O(log K) galloping + binary search, eliminating collisions past `-99`.

### Fixed
- Prevented `hc connect` 64 KiB `stderr` pipe deadlock via background draining and raised stream frame limits to 4 MiB.
- Classified retryable transport errors vs non-retryable RPC errors and disabled blind retries on `terminal.kill` / `doc.set`.
- Eliminated `pane_closed` vs in-flight `hc` sync race via per-pane locks and `_pane_sync` GC, and deferred `_last_hc_state` commit until after `notification.show` succeeds so jitter never drops P0 `blocked` alerts.
- Guarded `_sync_mobile_spaces()` with `_herdr_connected` to prevent startup `spaces=0` flashes before `reconcile_all()` completes.

## [0.1.0] - 2026-11-15

### Added
- Initial open-source release of `herdr-bridge` (`hb`): transparent `hc` PTY hosting inside Herdr TUI panes, bidirectional Herdr ↔ `hc` metadata/OSC 7501 status sync, guarded shell hook, and zero third-party runtime dependencies.
