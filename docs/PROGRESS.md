# 项目进展日志 (`herdr-bridge`)

> 按时间倒序记录每次会话的工作内容、关键决策、验证状态与遗留事项。

## 2026-12-07（`main`）：修复关 Tab 误杀 daemon、外部覆写 `herdr-app` 自愈与启动 `spaces=0` 闪清竞态

### 问题排查
- 用户关闭临时测试 Tab（`t23`）后发现手机端 Spaces 清空。实查定位三处根因：
  1. `hb daemon start` 此前直接 `Popen` 在调用方 `hc` 终端进程树下，关闭该 Tab 时 daemon 被连带终止（`daemon: stopped`）；
  2. 外部客户端（`herdr-app`）曾以旧缓存覆写 `doc("herdr-app")`（`version=6`），而 daemon 未监听 `hc` 的 `doc` 事件进行自愈；
  3. daemon 启动瞬间若 `watch_hc` 的 `snapshot` 早于 `watch_herdr` 的 `reconcile_all` 到达，会在 `self.panes` 尚为空时短暂写入 `spaces=0`。

### 完成事项
- **`src/herdr_bridge/daemon.py` / `mapper.py`**：
  - `ensure_daemon_running()` 在 Linux 存在 `systemd --user` 时优先通过 `systemd-run --user --collect --no-block` 启动独立 transient unit（彻底脱离调用方窗格 cgroup，无 systemd 环境自动回退 `start_new_session=True`），且 `run_daemon_blocking()` 忽略 `SIGHUP`。
  - 新增 `extract_bridge_spaces()` 与 `handle_hc_event` `doc` 事件监听：若外部客户端覆写 `herdr-app` 导致桥接 Space 丢失，自动重合并恢复（带 1.5s 冷却与幂等比对，不产生 ping-pong）。
  - `_sync_mobile_spaces()` 增加 `if not self._herdr_connected: return` 门禁，杜绝启动瞬间写入 `spaces=0`。
- **`tests/test_daemon.py`**：补齐 `snapshot` 先于 `reconcile_all` 不写空 Spaces、外部覆写 `doc` 事件自愈与无漂移零写入回归测试。

### 验证状态
- `ruff check src tests`：通过（0 errors）。
- `pytest -v`：27/27 通过。
- 本机实测：重启 `hb daemon` 确认运行在独立 `systemd --user` unit（`PPID=1409`、`app.slice/run-*.service`），`hb doctor` 为 `herdr=True hc=True bindings=5`，`op=sync_mobile_spaces` 直接同步 5 个工作区且无 `spaces=0` 闪清。
- 发布落地：升级版本至 `0.2.0`、补充 `README.md` 与 `CHANGELOG.md`、更新 `HANDOFF.md`，打 tag `v0.2.0` 并发布 GitHub Release。

---

## 2026-12-07（`main`）：自动将主机 Herdr 工作区 / Tab / 分屏同步到手机端 Spaces（`doc.set("herdr-app")`）

### 问题排查
- 手机端 **Inbox** 仅展示含 OSC 7501 状态的 Agent 会话，纯 Linux 命令的普通 `bash` Tab（`status=None`）不进 Inbox；而手机端 **Spaces** 页读取 `hc` 的 `doc.get(name="herdr-app")`，此前仅有一条指向失效终端 `t1` 的默认空 Space（`~`），导致普通 shell 终端在手机端不可见。

### 完成事项
- **`src/herdr_bridge/config.py`**：新增布尔配置项 `sync_mobile_spaces = true`（默认开启）。
- **`src/herdr_bridge/hc_client.py`**：为 `AsyncHcRpc` 新增 `get_doc()` / `set_doc()`（并将 `doc.set` 加入 `_NON_RETRYABLE`，由调用方按 CAS 版本号安全重试）。
- **`src/herdr_bridge/mapper.py`**：新增 `build_mobile_spaces()` 与 `merge_herdr_app_doc()`，用确定性前缀 ID（`spb0d6e0...` / `tbb0d6e0...` / `pb0d6e0...`）镜像全部桌面工作区、Tab（含普通 shell 与 Agent）与分屏，严格保留原生非桥接 Space 与其他顶层键。
- **`src/herdr_bridge/daemon.py`**：新增 `_sync_mobile_spaces()`（带结构去重与 CAS 冲突重试），在 `reconcile_all` 及工作区/Tab/窗格/终端生命周期变更时自动同步；按用户偏好保留退出 `agy` 后残留在 Inbox 中的 `idle` 状态不做清空。
- **`tests/test_daemon.py`**：新增 `test_daemon_syncs_mobile_spaces_and_preserves_native_spaces` 覆盖普通 shell + Agent 混合镜像、原生 Space 保留、CAS 版本冲突重试与状态事件零多余写入。

### 验证状态
- `ruff check src tests`：通过（0 errors）。
- `pytest -v`：27/27 通过（1.25s）。
- 本机实机 UAT：重启 `hb daemon` 后 `op=sync_mobile_spaces spaces=5 version=3` 零报错写入 `herdr-app` 文档，用户确认手机端 **Spaces** 页已正常看到全部桌面工作区与普通 Linux shell 终端 `t23`（UAT 通过）。

---

## 2026-12-07（`main`）：剥离 `hc` 内层 `PS1` 的 OSC 0 覆写，防止退出 `agy` 后手机端标题退回 `user@host`

### 问题排查
- 实查 `t21` 发现：退出 `agy-3` 后，桌面 Herdr Tab 保留了 `agy: martin [P3] [idle]`，但 Ubuntu 默认 `~/.bashrc` 中 `PS1="\[\e]0;\u@\h: \w\a\]$PS1"` 在每次打印提示符时重新发出 OSC 0，将 `hc` 的 `Terminal.title` 覆盖为 `agentuser@VM-0-4-ubuntu: ~/workspace/herdr-bridge`，导致手机端标题跳变。

### 完成事项
- **`src/herdr_bridge/cli.py`**：在 `hb hook-init bash` 中检测到处于 `HC_TERMINAL_ID` 内层 shell 时，自动剥离 `PS1` 中内嵌的 `\e]0;`/`\e]2;`/`\033]0;`/`\033]2;` 标题覆写段（仅在首次初始化时输出一次短目录名 `${PWD##*/}` 作为初始标题），使退出 `agy`/`claude` 后 `Terminal.title` 与桌面 Tab 保持一致。
- **`tests/test_cli.py`**：在真实 PTY 交互式 `bash -i` 用例中注入 Ubuntu 默认 OSC-0 `PS1`，验证退出 `agy-panya` 后不再输出 `\x1b]0;`。

### 验证状态
- `ruff check src tests`：通过（0 errors）。
- `pytest -v`：26/26 通过（1.18s）。
- `hb hook-init bash | bash -n`：语法通过。
- 本机实机 UAT：用户确认在 Herdr 窗格内退出 `agy` 后手机端标题保持与主机 Tab 一致，不再跳回 `user@host`（UAT 通过）。

---

## 2026-12-07（`main`）：默认不设静态 `hc --name`，避免遮蔽动态 `Terminal.title`

### 改动原因
- 核查 `hc schema`（`herdr-core 0.1.17`）无 `terminal.rename` 接口且 `Terminal.name` 创建后不可改，导致原本传入的 `--name {ws_slug}-{pane_short}`（如 `herdr-bridge-p6`）在手机端遮蔽了 `agy` 动态更新的 `Terminal.title`（如 `agy: martin [P3]`）。

### 完成事项
- **`src/herdr_bridge/config.py` / `pane_entry.py` / `mapper.py` / `cli.py`**：允许并默认 `name_template = ""`（新建 `hc` 终端时不传 `--name`，`Terminal.name` 为 `None`；如需旧版静态命名可在 `config.toml` 配 `name_template = "{ws_slug}-{pane_short}"`）；`hb ls` 在无静态 `name` 时回退展示 `Terminal.title`。
- **`tests/test_pane_entry.py`**：验证默认创建 `hc` 终端 `name is None`。

### 验证状态
- `ruff check src tests`：通过（0 errors）。
- `pytest -v`：26/26 通过（1.29s）。
- 本机实机 UAT：用户在 Herdr 新开 Tab 运行 `agy-3` 后，手机端标题已实时与主机端保持一致（UAT 通过）。

---

## 2026-12-07（`main`）：修复退出 `agy`/`antigravity` 后 shell prompt 覆写屏幕中上部问题

### 问题排查
- 对比实机 `hc read t7`/`t8` 与 `herdr pane read wD:p1`/`wE:p1` 行分布，确认 `agy`（及 `agy-*` 封装）以主屏内联模式运行，退出后未将光标移至渲染内容底部（`t7` 停在第 6/20 行、`t8` 在 `hc` 停在第 5/52 行而在 `herdr` 停在第 13/52 行），导致 `bash` 紧接着把 `PS1` 直接写屏覆写在 `agy` 对话文本中上部。

### 完成事项
- **`src/herdr_bridge/cli.py`**：在 `_hook_snippet()` 中新增 `_cursor_fix_snippet(shell)`（同时支持 `bash` `DEBUG` trap + `PROMPT_COMMAND` 与 `zsh` `preexec`/`precmd`），仅在交互式 Herdr/`hc` 会话中检测到刚执行的命令为 `agy`/`agy-*`/`antigravity`/`antigravity-*` 时，在打印下一条 `PS1` 前输出 `\033[r\033[999;1H\n\033[?25h\033[0m`（复位滚动区、光标归底并新起一行、恢复光标可见与文本属性），保留原 `$?`、不覆盖已有 `DEBUG` trap、重复 `source` 幂等。
- **`tests/test_cli.py`**：新增 `test_hook_snippet_bash_syntax_and_post_agy_cursor_reset`，在真实 Linux PTY + 交互式 `bash -i` 中验证 `agy-panya`（含环境变量前缀与连续执行）触发复位且保留退出码 `7`，普通命令不触发。

### 验证状态
- `ruff check src tests`：通过（0 errors）。
- `pytest -v`：26/26 通过（含真实 PTY 交互式 `bash -i` 验证）。
- `hb hook-init bash | bash -n`：语法通过。
- 本机实机 UAT：已重启 `hb daemon` 验证 `bindings.db` 自动回链、`uint64` HLC `seq` 在 `herdr 0.9.5` 同步正常；用户真机确认退出 `agy-*` 光标复位效果测试通过。

---

## 2026-12-07（分支 `refactor/hardening-10x`）：百倍性能算法重构、并发静默漏洞清零与 3AM 可观测性升级

### 关键发现与根因
对全仓 2,356 行源码进行算法剖析、并发/抖动压测与 Principal Engineer 级评审，定位并根治了以下核心隐患：
1. **O(N²) 全量 JSON 读写瓶颈**：原 `BindingStore` 每次 `get_by_hc`/`bind`/`next_seq`/`unbind` 均加 `flock` 全量读/解析/写/原子替换 `bindings.json`，N=200 窗格对账 + 1000 次事件耗时 6.33 秒；`build_hc_name()` 仅试探 `-2..-99` 且超过 99 次冲突后静默返回重复名。
2. **高危静默失败与并发竞态**：
   - `hc_client.py` 开启 `stderr=PIPE` 却永不读取，长期运行超 64KB 会引发 `hc connect` 管道死锁；且 `AsyncHcRpc.call()` 对应用错误与非幂等 `terminal.kill` 也杀进程重试；`HcCli._run_json()` 无超时且非 JSON 输出未包装为 `HcError`；`asyncio` 默认 64KB 缓冲会在大快照上触发 `LimitOverrunError`。
   - `daemon.py` 双事件流无单窗格锁，`pane_closed` 与在途 `hc` 同步竞态会导致幽灵状态；`_last_hc_state` 在 RPC 成功前就被修改，网络抖动会永久吞掉 `blocked` 通知；`ensure_daemon_running` 泄露日志文件 FD 且对秒退子进程静默返回死 PID；无进程级独占锁允许双 daemon 并跑；`self.panes` 为空时误回链僵尸终端。
   - `state.py` 在文件损坏时静默返回空字典并覆盖丢失绑定；`config.py` 静默忽略拼写错误键与非法枚举，`hc_keep = "false"` 被 `bool()` 误判为 `True`。

### 完成事项
- **`state.py`**：改为纯标准库 `sqlite3` WAL B-tree 索引表（`bindings.db`：`pane_id PK`、`hc_address UNIQUE`、`idx_ws`、`idx_tab`），批量 `bind_many`/`unbind_panes` 单事务；`next_seq()` 改为零磁盘 I/O 的 `time_ns` 混合逻辑时钟（已对照 `herdr api schema --json` 核实 `seq` 为 `uint64`）；文件损坏抛 `StateCorruptionError`。
- **`mapper.py`**：`build_hc_name()` 改用指数探查 + 二分查找（O(log K) 且永不碰撞）；新增轻量元组 `digest_key()` 替代 `json.dumps(asdict(...))`；缺 `address` 或非法 `error_as` 立即抛 `ValueError`。
- **`config.py`**：新增 `ConfigError`，拒绝未知 TOML 键、非布尔值、非法枚举及非法 `name_template` 占位符。
- **`herdr_client.py` / `hc_client.py`**：同步 `HerdrClient` 收口为 `AsyncHerdrClient` 门面去重；全链路帧上限提至 4 MiB；`hc connect` 增加后台 `stderr` 排空任务；`HcError` 区分 `retryable` 并禁止非幂等 RPC 自动重试；`HcCli` 增加默认 10s 超时与 JSON 异常包装。
- **`daemon.py` / `pane_entry.py` / `cli.py`**：删除推测性 flat-delta 死分支；四份独立字典收口为单窗格 `_PaneSync`（带锁与退出 GC）；`run()` 加 `daemon.lock` 独占锁；仅在所有 RPC 成功后提交本地状态；结构化 `op=... pane=... hc=... err=...` 日志与 `daemon-status.json`（含 `last_error` 与重连计数）；`cli.py` 安全 `shlex.quote` hook、标记损坏保护与顶层友好报错。
- **`tests/test_hardening.py`**：新增 12 项事故拦截与真实 Socket/子进程管道压测用例（含并发竞态、抖动不丢告警、256KiB 大包、200KiB stderr 不死锁、8 线程并发 + 时钟回拨、500 次 CJK 冲突、Fail-Fast 校验等）。

### 验证状态
- **静态检查**：`ruff check src tests` → 通过（0 errors）。
- **离线单测 + 压测**：`pytest -v` → **25/25 通过（0.90s）**。
- **微基准实测（N=200，无缓存）**：`reconcile_all` **328x**（1474.5ms → 4.49ms）、1000 条 `hc` 事件 **169x**（4616.4ms → 27.33ms）、`workspace_closed` **94x**（243.6ms → 2.58ms），端到端合计 **184x**（6334.5ms → 34.40ms）。
- **未在本次会话实测**：本机在线 `hb daemon` 重启后的实机 TUI + 手机端交互（按约定未改动用户运行中的旧 Herdr 窗格进程）。

---

## 2026-12-03：修复 Herdr TUI 左下角 Agent 会话面板条目消失问题

### 问题排查
用户在 Herdr TUI 界面发现左下角 Agent 会话面板不再显示活跃会话与状态图标。经实机核查 `herdr agent list`、`herdr api snapshot`、`hc get --json` 与 `bindings.json` 定位到根因：
1. **`_merge_hc_event_params()` 将 `turn` 事件的 `data.state` 误覆写为 `Terminal.state`**：`hc` 中 `Terminal.state` 仅表示终端存活态（`live`/`finished`），而 `turn` 事件的 `data.state` 是 Agent 状态（如 `done`）。原代码在 `ev_type in ("title", "labels", "keep", "turn")` 与 `else` 分支直接执行 `existing.update(data)`，将 `hc_terminals[addr]["state"]` 覆写为 `"done"`，导致 `map_hc_terminal_to_herdr()` 误判终端已退出，调用 `pane.release_agent` 把会话从 Agent 面板移除并写入 `[hc:<name> exited]` 标题、解绑 `bindings.json`，后续状态更新也无法恢复。
2. **解绑重绑后 `seq` 从 1 重新计数**：`BindingStore.next_seq()` 每次新绑定从 `1` 开始，存在低于 Herdr 服务端历史 `seq` 的风险。
3. **关闭 Tab / Workspace 时缺少级联清理，且未跳过 `tui.attached="0"`**：`tab_closed` 与 `workspace_closed` 未同步清理对应窗格绑定，且按 `tui.pane` 自动回链未检查 `tui.attached != "0"`。

### 完成事项
- **`src/herdr_bridge/daemon.py`**：
  - 将 `_merge_hc_event_params()` 改为按事件类型白名单合并字段，禁止未知/非终端事件及 `turn` 事件覆写 `Terminal.state`；对次级 7501 record（非空 `data["id"]`）与纯尺寸 `size` 事件予以忽略，对 `data is None` 回退分支限制仅合法的 `"live"`/`"finished"` 才可更新 `state`。
  - 在 `handle_herdr_event()` 中为 `tab_closed` 与 `workspace_closed` 增加 `_close_panes_for_scope()` 级联清理。
  - 在 `reconcile_all()` 与 `_sync_hc_terminal_to_herdr()` 按 `tui.pane` 自动回链时要求 `tui.attached != "0"`。
- **`src/herdr_bridge/state.py`**：`BindingStore.next_seq()` 改为 `max(last_seq + 1, now_ms)`，保证解绑重绑后单调递增。
- **回归测试**：在 `tests/test_daemon.py` 新增 `test_daemon_turn_event_does_not_clobber_terminal_live_state` 与 `test_daemon_tab_and_workspace_closed_cleanup_bindings`，并更新 `tests/test_state.py`。

### 验证状态
- `ruff check src tests`：通过（0 errors）。
- `pytest -v`：13/13 通过（离线单测 + Mock 双事件流）。
- 本机实测：重启 `hb daemon` 后，`hb doctor` 显示活跃绑定从 16 收敛为 6（`herdr=True hc=True`）；`herdr agent list` 与 `herdr api snapshot` 恢复列出全部 4 个活跃 Agent 会话（`working`/`idle`、`display_agent="antigravity"`、`tokens.hc_state="live"`）；`hb ls` 与 `hb daemon logs` 正常（仅启动瞬间对历史遗留已关窗格触发清理）。

---

## 2026-11-15（接管、实机联调修复与开源准备）：修复 `hb ls` 崩溃、Herdr 状态同步与脱敏发布

### 问题排查（基于真实 `herdr` + `hc` 联调）
在真实多端运行环境联调时，发现 3 个在纯 Mock 测未暴露的协议差异：
1. **`hb ls` 遇到活跃 Agent 时崩溃**：`hc ls --json` 返回的 `TerminalSummary.status` 为字符串（如 `"working"`），而 `hc get --json` / `hc connect` 返回字典；`cli.py` 直接调用 `status.get("state")` 导致 `AttributeError`。
2. **`pane.report_agent` 首次上报携带 `resume_argv` 被拒**：`herdr 0.9.5` 要求汇报方先不带 `resume_argv` 调用 `pane.report_agent` 持有窗格，否则返回 `resume_not_accepted: resume_argv requires the reporter to hold the pane; report its state with pane.report_agent first`，导致后续 `report_metadata` 与 `digest` 更新全部被跳过。
3. **`herdr 0.9.5` 静默忽略 `agy`/`antigravity`/`antigravity-cli` 的 `pane.report_agent`**：实测 `herdr` 对这 3 个别名返回 `{"type":"ok"}` 但保持 `agent_status="unknown"`（因其内置期望直接对本地终端做屏幕识别，而 `hc attach` 隔离了进程树与识别）。实测传入 `agent="hc"` 则可正常持有窗格并同步 `working`/`blocked`/`idle` 及 `resume_argv`。

### 完成事项
- **`src/herdr_bridge/cli.py`**：新增 `_extract_hc_state()` 兼容 `str` 与 `dict` 两种 `status` 形态，修复 `hb ls`。
- **`src/herdr_bridge/daemon.py`**：新增 `_push_agent_report()`，首次认领或切换 agent 时先不带 `resume_argv` 认领窗格，再附加 `resume_argv`，并在遇到 `resume_not_accepted` 时自动降级重认领；同时在 `clear_state_labels=True` 时避免再传空 `state_labels={}`。
- **`src/herdr_bridge/mapper.py`**：新增 `_resolve_report_agent()`，将 `agy`/`antigravity`/`antigravity-cli` 及非法 agent 名在 `pane.report_agent` 中映射为 `"hc"`，同时在 `metadata_report.display_agent` 中保留原始名称（如 `"antigravity"`）。
- **回归测试**：新增 `tests/test_cli.py`，并在 `tests/test_daemon.py` 与 `tests/test_mapper.py` 补充对应测试用例。
- **开源整理**：新增 `LICENSE`（MIT）、完善 `README.md`、将 `graphify-out/` 加入 `.gitignore`、清理文档中本机路径/主机名/进程号与邮箱痕迹。

### 验证状态
- `ruff check src tests`：通过（0 errors）。
- `pytest -v`：11/11 通过。
- 本机实测：`hb doctor`、`hb ls`、`herdr pane get` 与 `herdr agent list` 确认同步正常且服务端无报错。

---

## 2026-11-15（首次会话）：需求对齐、架构实现与测试验证

### 背景与目标
将老版 `herdr`（`0.9.5`）的本地 TUI 工作区/Tab/分屏体验，与新版 `hc` / `herdr-core`（`0.1.17`）的后台持久化 PTY、OSC 7501 状态感知及手机端远程流打通：本地 Herdr 界面保持原样操作，每个工作区窗格的内容与状态同步到 `hc`，支持本地与手机端双向查看与回应。

### 关键架构决策
1. **透明内胆托管（`hc` inside Herdr pane）替代抓屏桥接**：核查 `hc schema` 确认 `hc` 无“接管外部已有 PTY”的 RPC；通过 shell hook 在 Herdr 窗格内自动执行 `hc run --bg --keep` + `hc attach`，使本地与手机端共享同一 PTY 字节流。
2. **独立标签命名空间 `tui.*`**：实测发现 `hc` 中已存在 `herdr.space` / `herdr.tab` / `herdr.seen` 等 `herdr-app` 内部标签，为避免冲突，桥接同步标签采用 `tui.ws` / `tui.ws_name` / `tui.tab` / `tui.tab_name` / `tui.pane` / `tui.pane_title` / `tui.attached`。
3. **协议实测对齐**：
   - `herdr.sock` 对普通 RPC 为“单连接单请求”模式，仅 `events.subscribe` 保持长连接推流；`herdr_client.py` 据此实现短连接 RPC + 长连接事件订阅。
   - 实测 `hc connect` 的 `events.subscribe` 实时事件包为 `{"terminal": "<addr>", "type": "created|title|labels|foreground|finished|...", "data": {...}}`，已同步修正 `daemon.py` 事件合并逻辑。
4. **生命周期与逃生舱策略**：
   - `on_pane_close = "keep"`：在 Herdr 中直接关闭窗格时，默认保留后台 `hc` 终端仅置 `tui.attached=0`。
   - `ctrl+\` Detach 返回退出码 `10`，退回外层本地 shell 并提示重连命令；内层 shell 正常 `exit` 返回 `0`，外层同步退出以关闭窗格。
   - **纯标准库 Python 3.12 (`asyncio`)**：零第三方运行时依赖的事件驱动架构。

### 完成事项
- 完成 `herdr-bridge`（`hb`）全套源码（`config.py`、`state.py`、`mapper.py`、`herdr_client.py`、`hc_client.py`、`daemon.py`、`pane_entry.py`、`cli.py`）与 `README.md`。
- 完成 4 个测试模块共 8 项单测与异步集成测试（mock Herdr socket 与 `hc` 事件流）。
- 补齐项目协作与交接文档（`AGENTS.md`、`HANDOFF.md`、`docs/PROGRESS.md`、`.gitignore`）并初始化本地 Git 仓库。

### 验证状态
- `ruff check src tests`：通过（0 errors）。
- `pytest -v`：8/8 通过。
- `hb doctor`：`herdr.sock`、`hc server`、daemon 双连接均正常；`bash -ic` 验证 `.bashrc` 加载正常。

### 遗留 / 待验收
- [ ] 在真实多端场景中持续验证 `blocked` 通知与 `ctrl+\` 脱离重连手感。
- [ ] 按需配置 `~/.config/herdr-bridge/config.toml`。
