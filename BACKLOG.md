# 后续可选补测 Backlog

> 来源：v1.6.45 收口评审（2026-12-23）。以下均为**真实环境实测**项，自动化回归已覆盖的部分见各版本 `_test/verify_au_v*.py`；本清单不阻塞 v1.6.45 收口，按优先级在后续版本择机执行。

## 待办与下一轮入口

- **待办（网络恢复后执行）**：`db923db`（v1.6.48）尚未 push。2026-12-24 08:43 曾成功 push 过 v1.6.47（`0b837de`，此前积压 6 个提交全清）；08:55 尝试 push v1.6.48 时连续三次网络错误（SSL unexpected eof / CONNECT tunnel 502），网络波动待重试。
- **下一轮入口**：高优先级 7 项已跑一轮（结果见下）；D1 与 O1 已于 v1.6.46 修复并回归（见下方 v1.6.46 记录），长稳 24h 到期后回收判定，再按需做低优先级 8–11。
- **记录原则**：实测结论必须来自真实执行，未跑的项目保持未验证状态，不编造结论；遇到阻塞直接上报。

## v1.6.46 修复与回归（2026-12-24）

| 项 | 判定 | 关键证据 / 说明 |
| --- | --- | --- |
| D1 修复（proxy_ports 读取位置） | **通过** | `SettingsPage` 输入框改读顶层 `cfg["proxy_ports"]`；回归 7/7：初始显示、flush_edits 不覆盖、编辑写回、落盘保留、空 proxy 子字典均正确（`verify_v1646/regress_d1.py`） |
| O1 修复（撤销后 local 显示矛盾） | **通过** | 版本未知时清空 `it.local`（不再残留 16.0.0），界面 unknown 分支不显示远端版本；回归 20/20：record/json 四场景撤销、records 纠正、快照一致、ProgramRow 显示无矛盾（`verify_v1646/regress_o1.py`） |
| 版本与部署 | **完成** | `core.py` 1.6.45 → **1.6.46**；PyInstaller 打包（70,171,943 B），旧实例已中断、旧 exe 已删除、新 exe 覆盖至 `D:\玩机工具\更新\AutomateUpdater.exe`，以 `--tray` 运行，无 crash.log |
| 长稳 T7 | **进行中（不判定）** | 未到 24h 观察窗口，本轮不写通过；2026-12-25 00:39 后读取 `metrics.csv` 判定 |

## 本轮补测结果（2026-12-24，v1.6.45）

| # | 项 | 判定 | 关键证据 / 说明 |
| --- | --- | --- | --- |
| 1 | 真实端到端更新一次 | **通过** | ripgrep 14.1.0→16.0.0，真实 exe `--check --update --notify --quit-after`；22 项断言全过，含失败自动回滚逐文件哈希一致（`verify_v1645/evidence/t1_e2e.txt`、`shots/t1_restart.png`） |
| 2 | 真实网络异常 | **部分通过（1 子项阻塞）** | 26 项断言通过：镜像 502/404/429/错误页回退、真实 Token 401、仓库 404、Content-Length 不符、取消续传；真实系统级断网阻塞（本环境 api.github.com 解析 127.0.0.1 回环，防火墙出站规则不拦回环，详情 `evidence/t2_blocked_addendum.txt`） |
| 3 | CLI 计划任务多指令 | **通过** | 8 项断言全过：真实常驻 exe + 3 个转发进程，启动扫描占用与 CLI 更新占用期间 FIFO 排队、不并发、参数不串、常驻不退出（`evidence/t3_cli.txt`） |
| 4 | 配置分层真实升级 | **失败（新缺陷 D1）** | 20/21 通过；旧单层 config.json 成功迁到 config.user.json，自定义/排除项/手动版本/install_mode_map/preserve_map/新默认/删除不复活均正确；但自定义 `proxy_ports` 被默认端口表覆盖（`evidence/t4_upgrade.txt`） |
| 5 | 四种安装模式真实程序 | **通过** | 38 项断言全过：clean/overwrite/wipe/incremental 语义、incremental 不删除、preserve 仅第一层、anchor 校验中止、失败回滚不写 records（`evidence/t5_install_modes.txt`） |
| 6 | 真实撤销 | **通过** | 19 项断言全过：真实更新 3 个程序后撤销，文件恢复、同名多根备份不串、records 纠正、快照刷新、重启不回弹；未知版本分支为 unknown（`evidence/t6_undo.txt`、`shots/t6_restart.png`） |
| 7 | 长稳 24h+ | **进行中（未判定）** | 2026-12-24 00:39 启动隔离实例（app PID 15780 / 采样 PID 17020），运行 24h 后才判定；采样见 `verify_v1645/envs/t7/evidence/metrics.csv`；详见下方“长稳进行中” |

## 本轮发现（待确认是否修复）

### D1（真实缺陷，预存于 v1.6.45）：自定义 `proxy_ports` 在正常退出/升级时被默认端口表覆盖 — **[已修复 v1.6.46]**

- **最小复现**：单层 `config.json` 写入 `"proxy_ports": [7890, 9999]`（其余配置正常）；运行 v1.6.45 exe `--tray --notify --quit-after`；退出后查看 `config.user.json` / `config.json`，`proxy_ports` 变为默认 10 个端口（`7890, 7891, 1080, ..., 10801`），自定义的 `9999` 丢失。
- **根因**：`pages.py` 的 `SettingsPage` 初始化代理端口输入框时读取 `pcfg.get("proxy_ports")`（`pcfg` 是 `self.cfg["proxy"]` 子字典），而该键实际是顶层 `cfg["proxy_ports"]`；界面因此显示默认端口。退出时 `_shutdown` → `flush_edits()` → `_commit_proxy()` 把界面文本写回 `cfg["proxy_ports"]`，覆盖用户值。
- **影响**：任何用户自定义的自动探测代理端口列表，在正常关闭（含升级后首次退出）时静默丢失；设置页也显示错误端口。
- **证据（修复前）**：`verify_v1645/evidence/t4_upgrade.txt`（合并后 `proxy_ports` 变为默认表）。
- **修复（v1.6.46）**：`pages.py` 初始化处改用 `self.cfg.get("proxy_ports")`；回归 7/7 通过（`verify_v1646/regress_d1.py`）。
- **证据等级**：实测确认（真实 exe + 真实配置文件，非模拟）。

### O1（观察项，低严重度）：撤销后版本未知时界面仍显示旧 local 版本号 — **[已处理 v1.6.46]**

- 撤销 C 程序后状态为 `unknown`、`records.versions` 已清、快照 detail 正确提示“无法确认当前版本，请重新检查”，但 `it.local` 保留撤销前的 `16.0.0`，界面右侧显示 `16.0.0` 与“待确认”徽章并存（实际文件已还原为 14.1.0）。状态未被误标 `latest`，不阻塞撤销结论。
- **证据（修复前）**：`verify_v1645/evidence/t6_undo.txt`、`shots/t6_restart.png`。
- **修复（v1.6.46）**：① 数据层 `_undo_update_locked` 版本未知时清空 `it.local`（`it.local = new_local`），不再保留撤销前旧值；② 界面层 `ProgramRow` 的 unknown 分支不再把远端版本号显示为本地版本。回归 20/20 通过（`verify_v1646/regress_o1.py`），覆盖 record/json 四场景、records 纠正、快照一致与 ProgramRow 显示。
- **证据等级**：实测确认 + 隔离回归。

## 高优先级（真实端到端 / 高风险路径）

1. **真实端到端更新一次** — `[通过 2026-12-24]`
   - 选一个真实 GitHub Release 程序，走完整链路：检查 → 下载 → sha256 校验 → 备份 → 解压覆盖 → 启动。
   - 验收：版本号推进、`records.versions` 与快照一致、`dlcache` 整包清理、重启状态正确、失败可自动回滚。
   - 本轮：ripgrep 14.1.0→16.0.0 实测通过；备份/快照/records/重启截图/失败回滚均验证。

2. **真实网络异常** — `[部分通过 2026-12-24；真实系统级断网阻塞]`
   - 覆盖断网、镜像 502/404/429/错误页、Token 失效、仓库 404、Content-Length 不符、下载中断续传。
   - 本轮：除“真实系统级断网”因环境回环代理无法执行外，其余通过；未发现新缺陷。
   - 备注：未知期望大小且服务端虚报 Content-Length 时按设计保留可续传 `.part`（不产出最终文件）。

3. **CLI 计划任务多指令** — `[通过 2026-12-24]`
   - 本轮：真实 exe 常驻 + 3 个转发进程，事件顺序 `scan → scan → updated → scan → scan`，转发带 `--quit-after` 不误退常驻；参数不串、FIFO 不并发。

4. **配置分层真实升级** — `[失败 2026-12-24：D1]` → **`[D1 已修复 2026-12-24 v1.6.46]`**
   - 本轮：旧单层 `config.json`（version=4）→ 分层迁移、保留项/新默认/删除不复活全部通过；`proxy_ports` 被重置为 D1。
   - 修复后：v1.6.46 已改读顶层 `proxy_ports`，隔离回归 7/7 通过；待下次真实升级回归以关闭该项。

5. **四种安装模式真实程序** — `[通过 2026-12-24]`
   - 本轮：真实 ripgrep 包分别跑 clean/overwrite/wipe/incremental；`incremental` 更新前后路径集合为超集（从未删除）；`clean` 只保留第一层命中目录；锚点错误中止且目录未动；overwrite 冲突失败自动回滚且不写 records。

6. **真实撤销** — `[通过 2026-12-24；观察项 O1 已处理 v1.6.46]`
   - 本轮：真实更新 3 个程序（含同名不同根）后经真实 UndoWorker 链路撤销；文件恢复、备份不串、records 纠正、快照刷新、重启不回弹；缺元数据时标 unknown。
   - 修复：v1.6.46 清空 unknown 时的旧 `it.local` 且界面不显示远端版本，隔离回归 20/20 通过（`verify_v1646/regress_o1.py`）。

7. **长稳** — `[进行中：2026-12-24 00:39 启动，24h 后再判定]` **（v1.6.46 收口时仍未到期，不写通过）**
   - 托盘常驻 24 小时以上，跨睡眠/唤醒与多次定时扫描、跨天 `daily_bootstrap`。
   - 验收：内存/句柄无持续增长、无线程泄漏、无 `crash.log` 新增、定时器不漂移、UI 无卡顿。
   - **长稳进行中**：隔离源码实例 `verify_v1645/envs/t7/run`（独立 APP_ID，不干扰真实 exe），采样器 `envs/t7/monitor/monitor_metrics.py`（纯 ctypes，60s 一次），启动 2026-12-24 00:39，app PID 15780 / 采样 PID 17020；输出 `envs/t7/evidence/metrics.csv`、`latest.json`。停止方式：创建 `envs/t7/STOP` 文件或结束后终止两 PID；回收后按 24h 曲线判定，当前不写通过。下次判定窗口：2026-12-25 00:39 之后。

## 低优先级（回归补充 / 体验与边界）

8. **自启 / 托盘 / 单实例** — `[未跑]`
9. **日志清理真实目录** — `[未跑]`
10. **三套皮肤** — `[未跑]`
11. **大文件续传** — `[未跑]`

## 已知边界（不修代码，用户须知）

### B1：launcher/app 分层结构的程序（探测路径与实际主程序分离）

- **现象**：BetterPetitPlanet 类程序是「根目录 launcher exe（旧版本号）+ `app\` 子目录主程序（新版本号）」结构。若探测/anchor 指向根 launcher，实读永远是旧版本号，扫描持续显示「实读旧版 → 远端新版 待更新」；通过本更新器装了也没用（装到根目录层，与其自带更新器的 `app\` 结构冲突）。
- **v1.6.47 修复后的行为**：records 会以实读（launcher 版本）回写，状态判定正确（确实提示待更新），但**这是配置问题不是判定 bug**——探测读的就是 launcher，不是主程序。
- **用户选择（二选一）**：
  1. 把该程序的探测/anchor 改指到实际主程序（如 `app\BetterPetitPlanet.exe`）；
  2. 这个程序交给它自带的更新器，在本更新器里把它**排除**（右键「排除此程序」），避免反复无效更新。
- **证据**：`verify_v1646/evidence/repro_mark.txt`（BPP 案例：根 launcher 0.7.1.0 / app 主程序 0.7.2.0）。

### B2：record 型探测的外部更新边界

- **现象**：`version_spec.type == "record"` 的程序（版本只能从 records 读，无独立事实源）被外部更新后，旧手动标记仍会残留——扫描时无法用「实读 vs 标记」判定过期，因为实读来源就是 records 自身。
- **影响**：低频（record 型多用于确实读不到版本文件的程序）；旧标记与新 records 冲突时沿用「记录比标记新才清除」规则，多数情况能自愈；外部更新且记录为空时标记保留（用户可手动重标）。
- **处置**：已知边界，不阻塞。后续若做「启动时实读一遍全部 record 型程序目录」可关闭，暂无计划。

## 本轮环境说明

- 跑前备份 `D:\玩机工具\更新` 的 `config.json`/`config.user.json`/`records.json`/exe 哈希；测试全程使用隔离目录与测试程序，未改动部署配置。
- 匿名 GitHub API 配额在测试中耗尽（IP 60 次/小时），后续 t3/t5/t6 的隔离配置临时注入了基线 Token（未打印/未写入日志）；证据中不含任何 Token 值。
- 部分真实 exe 启动触发 `autostart.repair()` 把 HKCU Run 指向测试路径，测试后已恢复为基线 `"D:\玩机工具\更新\AutomateUpdater.exe" --tray`。
