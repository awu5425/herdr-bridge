# HANDOFF — `herdr-bridge` (`hb`)

## 基本信息

- **项目名称**：`herdr-bridge`（CLI 命令：`hb` / `herdr-bridge`）
- **仓库地址**：`https://github.com/awu5425/herdr-bridge`（主分支 `main`，Release `v0.2.0`）
- **当前版本**：`0.2.0`（见 `pyproject.toml` 与 `CHANGELOG.md`）
- **当前状态 / 更新时间**：`v0.2.0` 已发布到 GitHub（184x 算法/SQLite WAL 提速、并发与静默失败加固、退出 `agy` 光标归底与内层 `PS1` 标题保护、手机端 Spaces 自动同步与 `doc` 事件自愈、`systemd-run --user` daemon 隔离） · `2026-12-07`

---

## 已对齐的核心需求与架构决策

1. **核心目标**：保留本地老版 Herdr TUI 的工作区/分屏/快捷键体验，同时将新建窗格的交互 PTY 透明托管给新版 `hc`（`herdr-core`），实现桌面 Herdr 与手机端 HC 内容一致、状态同步、双向可回应。
2. **PTY 托管路线**：采用“全自动透明内胆托管”（guarded shell hook 触发 `hb pane-entry` → `hc run --bg --keep` + `hc attach`），而非抓屏/模拟输入（`hc` 无外部 PTY 接管 RPC，抓屏无法保真 TUI 与 OSC 7501）。
3. **窗格关闭策略**：`on_pane_close = "keep"`（默认以 Herdr 工作台为主，关闭窗格仅断开连接并置 `tui.attached=0`，保留后台 `hc` 终端）。
4. **`ctrl+\` 脱离行为**：按 `ctrl+\` 从 `hc attach` 脱离后退回外层本地 shell（返回码 `10`），提示 `hb attach <addr>` 可随时重连；在内层正常 `exit` 时同步关闭 Herdr 窗格（返回码 `0`）。
5. **运行时与存储选型**：Python 3.12 + 纯标准库（`asyncio` + `sqlite3` WAL B-tree，零第三方运行时依赖，纯事件驱动无轮询）。
6. **状态与并发保障**：
   - `BindingStore` 改用 SQLite WAL（`pane_id PRIMARY KEY`、`hc_address UNIQUE`、`idx_ws`、`idx_tab`），数据库损坏直接抛 `StateCorruptionError` 而非静默清空；`next_seq()` 使用无盘 I/O 的 `time_ns` 混合逻辑时钟（HLC），抗系统时钟回拨。
   - `BridgeDaemon` 使用单窗格 `_PaneSync`（合并 `lock`/`agent`/`hc_state`/`digest`）消除 `pane_closed` 与在途 `hc` 同步竞态与内存泄漏；`run()` 持有独占 `daemon.lock` 禁止双实例；仅在所有 RPC（含 `notify`）成功后提交本地状态，防止网络抖动吞掉 P0 `blocked` 告警。
   - `hc_client` 为 `hc connect` 启用后台 `stderr` 排空任务防 64KB 管道死锁、4 MiB 帧上限防 `LimitOverrunError`，并区分可重试传输错误与不可重试应用/非幂等错误（如 `terminal.kill`）。

---

## 安装、测试与验证入口

### 测试与静态检查入口

```bash
uv run --with pytest --with pytest-asyncio --python .venv/bin/python pytest -v
ruff check src tests
```

### 最近验证结果（`main` 分支）

- **静态检查**：`ruff check src tests` → **All checks passed! (exit 0)**
- **离线单测 + 并发/抖动/真实 PTY 测试**：`pytest -v` → **27 passed in 1.25s (exit 0)**
  - `tests/test_cli.py`（`hc ls --json` 字符串/字典 `status` 兼容、`hb hook-init bash` 真实 PTY 交互式 `bash -i` 退出 `agy-panya` 光标复位与 `$?` 保留验证）
  - `tests/test_mapper.py`（名称清洗、CJK/长度截断、`tui.*` 标签、OSC 7501 状态映射、`antigravity`/`agy` 回退 `hc`）
  - `tests/test_state.py`（SQLite WAL 1:1 约束、单调 `seq`、`pane_moved` 迁移）
  - `tests/test_pane_entry.py`（递归防护、`ctrl+\` 脱离 vs `exit` 关闭行为）
  - `tests/test_daemon.py`（双向同步、`pane_moved`、`blocked` 通知、`keep`/`kill` 策略、两段式 `pane.report_agent` 认领与 `resume_not_accepted` 恢复、`turn`/`doc` 不覆写 `Terminal.state`、`tab_closed`/`workspace_closed` 清理）
  - `tests/test_hardening.py`（12 项事故拦截用例：`pane_closed` 与在途 `hc` 同步竞态与 `_pane_sync` 回收、瞬时 `notify` 失败不吞告警、真实 Unix Socket 256KiB 大包/畸形 JSON/超时、200KiB `stderr` 不死锁与 `terminal.kill` 不盲目重试、次级 7501 隔离、8 线程并发写入 + 时钟回拨、损坏 DB 显式报错、500 次 CJK/Emoji 名称冲突零碰撞、空窗格不回链僵尸终端、配置拼写/布尔字符串/模板错用 Fail-Fast、`pane_entry` 故障不锁死 shell、双 daemon 独占锁拦截）
- **算法/数据结构微基准对比（N=200，无缓存、纯内存 mock RPC）**：
  - `reconcile_all`：`1,474.5 ms` → `4.49 ms`（**328x**）
  - `hc_event_burst`（1000 条状态事件）：`4,616.4 ms` → `27.33 ms`（**169x**）
  - `workspace_closed`（200 窗格）：`243.6 ms` → `2.58 ms`（**94x**）
  - 端到端守护进程三项合计：`6,334.5 ms` → `34.40 ms`（**184x**）
  - `build_hc_name`（200 次冲突）：原实现碰撞丢弃仅 100/200 唯一 → 现 O(log K) 指数二分实现 200/200（及 500/500）唯一
- **协议 Schema 核验（只读）**：已对照本机 `herdr api schema --json` 与 `hc schema` 核实 `seq` 为 `uint64` 及 `events.subscribe` 事件类型与参数。
- **本机实机 UAT 验证**：
  - 重启 `hb daemon` 后，`hb doctor` 确认 `herdr=True hc=True bindings=5 reconnects=(0/0)`，无 `last_error`；`hb daemon logs` 确认 `op=reconcile panes=5 hc=16 active=5 linked=5 pruned=0 elapsed_ms=381.3`；`herdr agent list` 确认纳秒级 `uint64` HLC `seq` 正常同步活跃 Agent 状态。
  - 用户实机验证退出 `agy`/`agy-*` 后终端光标正确归底并新起一行，不再覆写屏幕中上部（UAT 通过）。
  - 用户实机验证默认不设静态 `hc --name`（`name_template = ""`）后，新开 Herdr Tab 运行 `agy` 时手机端实时显示与主机一致的动态 `Terminal.title`（UAT 通过）。
  - 用户实机验证剥离 `hc` 内层 `PS1` OSC-0 标题覆写后，退出 `agy` 时手机端标题保持与主机 Tab 一致（UAT 通过）。
  - 用户实机验证重启 `hb daemon` 后 `op=sync_mobile_spaces spaces=5 version=3` 成功写入 `herdr-app` 文档，手机端 **Spaces** 页已完整显示全部桌面工作区及普通 Linux shell Tab（如 `herdr-bridge / 2` → `t23`）（UAT 通过）。

---

## 文件清单与结构

- `pyproject.toml`：包配置、`hb` / `herdr-bridge` CLI 入口及 `pytest` / `ruff` 配置
- `LICENSE`：MIT 开源协议
- `README.md`：项目简介、安装、配置与排障说明
- `CHANGELOG.md`：版本变更记录（Keep a Changelog）
- `AGENTS.md`：本项目协作与测试约定
- `HANDOFF.md`：本交接文档
- `docs/PROGRESS.md`：按时间倒序记录会话进展与决策
- `src/herdr_bridge/`（纯标准库，当前共 1,667 行，较基线 2,356 行删减 1,776 行旧代码 / 净减 689 行）
  - `config.py`：严格校验 `config.toml`（未知键、错误类型、非法模板立即抛 `ConfigError`）
  - `state.py`：SQLite WAL B-tree 持久化（`bindings.db`）与 HLC 单调 `next_seq`
  - `mapper.py`：Herdr 拓扑与 `hc` 名称（指数二分防撞）/标签/OSC 7501 状态映射及轻量元组摘要
  - `herdr_client.py`：`herdr.sock` 异步客户端（4 MiB 帧限、严格 JSON/超时包装）及同步门面
  - `hc_client.py`：`hc` CLI（带超时）与 `hc connect` JSON-RPC 2.0 异步客户端/事件流（后台 `stderr` 排空、错误可重试分类）
  - `daemon.py`：双事件流守护进程（单窗格 `_PaneSync` 锁、独占进程锁、批量对账、3AM 结构化日志与状态诊断）
  - `pane_entry.py`：窗格自动托管入口与防递归/全路径回退保护
  - `cli.py`：`hb` 命令行（安全 `shlex.quote` hook、标记校验、3AM `doctor`、顶层友好报错）
- `tests/`：`test_cli.py`、`test_mapper.py`、`test_state.py`、`test_pane_entry.py`、`test_daemon.py`、`test_hardening.py`

---

## 待办与下一步

1. 持续使用中如遇新的多端边界问题，先通过 `hb doctor`（含 `last_error` 与重连计数）及 `hb daemon logs`（`op=...` 结构化日志）快速定位。
2. 如需静态 `hc` 命名而非跟随动态 `Terminal.title`，可在 `~/.config/herdr-bridge/config.toml` 配置 `name_template = "{ws_slug}-{pane_short}"`。
