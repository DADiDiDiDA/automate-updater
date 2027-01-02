# 自动化更新器（AutomateUpdater）· AI 接手须知与项目地图

> 面向接手本项目的 AI / 新维护者。目标：5 分钟内建立系统模型、知道哪些约束不能破、改完怎么验证。
> 用户视角见 [README.md](README.md)，版本变更见 [update.md](update.md)，实测待办与边界见 [BACKLOG.md](BACKLOG.md)。
> 代码事实核对基线：`core.py:45 APP_VERSION = "1.6.66"`。
> 正文 §1–§9 为当前事实（权威）；文末「附录」保留原《PROJECT.md》全文与逐版本补记，
> 章节编号沿用原版。附录与正文冲突时以正文与代码为准。

---

## 1. 30 秒看懂

| 问题 | 答案 |
| --- | --- |
| 解决什么 | 批量扫描本机「从 GitHub 下载的绿色版程序」（git 仓库 + Release 压缩包两类来源），比对版本、下载校验、备份后覆盖、失败回滚；自动代理探测、镜像测速、社区节点同步、断点续传、托盘常驻与计划任务 CLI |
| 不做什么 | 不做游戏日常检查（姊妹项目 daily-checker）；不碰未绑定程序；不改用户文件夹名称；不安装系统级依赖；不弹控制台窗口 |
| 入口在哪 | 应用入口 `app.py:2037 main()`；纯逻辑引擎 `core.py:2067 Engine`；UI `app.py:466 MainWindow` + `pages.py`；托盘 `tray.py:113 TrayIcon`；自启 `autostart.py` |
| 一次检查 | `MainWindow.start_scan()` → `ScanWorker` → `Engine.daily_bootstrap()` → `Engine.scan_all()`（默认 3 并发、0.35s 错峰、仅 error 重试 2 次）→ 写 `records.json` 的 `snapshot` |
| 一次更新 | `UpdateWorker` → `Engine._update_release()` → `download()` → `extract_archive()` → `locate_root(anchor)` → `backup_dir()` → `_install_with_retry()`（四种模式）→ 清 `manual_versions` → 写 `records.versions` → 刷新快照 |
| 关键约束 | 下载与镜像策略返工最多，**改之前务必读 §4 与附录 §8 的不变量**；业务判定几乎都在 `core.py`，`core.py` 不 import PySide6 |

## 2. 系统模型

**依赖方向（单向）**：

```
app.py ──> pages.py ──> widgets.py ──> theme.py / backdrop.py
   │             │
   └──> core.py（纯标准库，不认识 Qt） <── pages.py 也直接调用
```

`app.py` 定义 5 个后台 `QThread` worker（`ScanWorker` / `UpdateWorker` / `UndoWorker` / `MirrorWorker` / `NodesSyncWorker`），`pages.py` 另有 2 个轻量 worker（`_DingTestWorker` / `_TokenCheckWorker`）。worker 通过 `Signal` 回主线程；`ItemListView` 用行级 signal 冒泡操作给 `MainWindow`，页面之间不互相引用。`core.py` 所有子进程带 `SILENT = {"creationflags": 0x08000000}`。

**数据分层**：`default_config()`（代码默认）+ `config.user.json`（唯一权威稀疏用户层）→ `apply_config_delta()` 展开为 `config.json`（给人看/兼容老版本）；`records.json` 存版本记录、更新时间与 `snapshot` 离线快照；`config_backups/` 存写盘前备份。

**启动 / 检查 / 更新流程**：

```
启动 → autostart.repair() → 单实例/CLI 参数解析
  ├─ 带任务指令(--check/--update/--notify)：_run_cli_action()（绕过「当天已检查」闸门）
  └─ 普通启动：_load_cached_items() 离线铺列表 → scan_pending() 决定是否 start_scan()
        → ScanWorker: daily_bootstrap()（内置测速→sync_nodes→_probe_daily）→ scan_all()
        → MainWindow: save_snapshot()；后台定时器按 background.interval_min 反复查版本
更新 → _install_with_retry() 按 install_mode_for(name) 分派 → 成功清 manual_versions / 写 records / 刷新快照
     → 任何异常回滚备份、不写 records、不标 latest
```

## 3. 模块职责表

| 文件 | 层 | 职责 / 关键入口 |
| --- | --- | --- |
| `core.py` | 纯逻辑 | `BUILTIN_PROGRAMS`（8 款内置精确规则，含 BetterPetitPlanet `subdir`）、`default_config()` / `_normalize()` / `load_config()` `:937` / `save_config()` `:1096` / `config_delta()` `:849`；`Item` `:2001`、`Engine` `:2067`；`download()` `:1701`、`_norm_digest()` `:1865`、`http_json()` `:1605`、`http_get_official()` `:1305`、`check_github_token()` `:1404`、`sync_nodes()` `:1510`、`send_dingtalk_raw()` `:3487`；`normalize_exclude()` `:3546`、`Excludes` `:3568`、`extract_archive()` `:3972`、`locate_root()` `:4053`、`backup_dir()` `:4310`、四种覆盖函数 `:4145`–`:4223`、`cleanup_dlcache()` `:203`、`cleanup_runtime()` `:251` |
| `app.py` | 应用 | 5 个 worker `:117`/`:159`/`:197`/`:222`/`:239`；`MainWindow` `:466`（`_apply_schedule()` `:1101`、`_run_cli_action()` `:1169`、`_shutdown()` `:1284`、`_load_cached_items()` `:1376`、`_on_update_all_done()` `:1712`）；单实例与 `main()` `:2037`、`_excepthook()` `:2206` |
| `diag.py` | 诊断 | 统一日志目录 `log_dir()`、崩溃钩子写 `crash.log`、`collect()` 导出脱敏诊断包（最近 7 天日志 + 配置摘要）、`open_log_dir()`；不依赖 PySide6 | `log_dir()`、`install_crash_hook()`、`collect()` |
| `verify_smoke.py` / `check_docs.py` | 开发脚本 | 常驻一键回归冒烟（ruff + 文档一致性 + 发布候选 / 定时判定 / 诊断包纯逻辑）与文档版本一致性校验，不参与打包 | 各文件 main |
| `pages.py` | 页面 | `HomePage`、`ItemListView`（行级持有 `rows`，不是 `.list`）、`SettingsPage`、`StrategyPage`（`_NAV_ORDER = home/programs/strategy/settings`）、各 `ThemedDialog`、`_DingTestWorker` / `_TokenCheckWorker`、`_date_ord` / `_time_ord` |
| `widgets.py` | 控件 | 与 daily-checker 同源的通用控件（`NumberStepper`、`WrapLabel`、`ThemedCombo`、`Card`、`Badge`、`ModeChip`、`StatTile`、`ElideLabel`、`ThemedMenu`、`ThemedDialog`） |
| `theme.py` / `backdrop.py` | 主题 | 3 套皮肤 × 明暗；`tint()` / `flat()` / `scoped()`；玻璃背景实时取景 |
| `tray.py` | 托盘 | 蓝紫渐变 + 白箭头 + 红点角标、右键菜单、悬停提示 |
| `autostart.py` | 系统 | v1.6.65 起管理员计划任务 `AutomateUpdater` 为主（`schtasks /Create /XML`，LogonTrigger + InteractiveToken + HighestAvailable）；旧 `HKCU\...\Run` 值名 `AutomateUpdater` 兼容读取/回退/迁移；`repair()` 便携自愈 + 任务路径过时重建 |
| `diag.py` | 系统 | 诊断包与脱敏；v1.6.65 起 `is_admin()` / `elevation_command()` / `relaunch_as_admin()` 提权助手与 `install_thread_hooks()`（线程/unraisable 异常写 crash.log）；v1.6.66 起 `crash_recent()`（近期异常检测，供启动托盘提示） |
| `AutomateUpdater.spec` | 构建 | PyInstaller onedir（v1.6.50 起）：`EXE(exclude_binaries=True)` + `COLLECT(contents_directory="_internal")`，`assets/` 与 `update.md` 打进 `_internal\`，`console=False`、不启用 UPX |
| `assets/` · `tools/` | 资源 / 开发脚本 | 图标；诊断用脚本（多数被 `.gitignore` 排除） |

## 4. 关键不变量（改代码前必须看）

| 不变量（一句话） | 代码位置 |
| --- | --- |
| `config.user.json` 存在时是唯一权威，**绝不**读 `config.json` 参与加载（展开层存着旧默认值，会盖掉升级后的新默认） | `core.py:937 load_config()` |
| 写盘顺序先用户层后展开层；写前持 `_CFG_LOCK` + pid 临时文件 + `os.replace`；外部改写过则先合并保护字段 | `core.py:1096 save_config()` |
| `sha256` 校验必须走 `_norm_digest()` 剥 `sha256:` 前缀（GitHub `assets[].digest` 带前缀），不可识别格式跳过校验而非判失败 | `core.py:1865 _norm_digest()` / `:1883 _verify_digest()` |
| 下载断流只看「20 秒无任何数据」，先同源 `Range` 续传最多 3 次；**绝不恢复按速度换源**（`slow_switch` 等已删） | `core.py:139 STALL_TIMEOUT` / `:1701 download()` |
| `progress_cb` 只更新进度，不覆盖 `message`；换源时 `UpdateWorker` 用 `peak[item.key]` 保最高进度不回退 | `app.py:159 UpdateWorker` |
| `app.py::_on_update_progress` 必须遍历 `(self.page_home.list, self.progs_list)`：只有 `HomePage` 包一层 `.list`，`ItemListView` 直接有 `rows` | `app.py`、`pages.py:146 ItemListView` |
| 资产选择优先级固定「用户正则 > 选中文件 > 自动规则」，多候选无正则无选择 → `status="choose"` 禁止直接更新 | `core.py:2715 _scan_release()`、`pages.py` `AssetDialog` |
| GitHub Token 只随官方 `api.github.com` 本体请求发送，且无代理或本机代理；系统环境变量代理强制绕开；镜像/社区节点/非本机代理一律不带 | `core.py:1605 http_json()` / `:1404 check_github_token()` |
| `/releases/latest` 404 回退 `releases?per_page=20`：先找正式版，全无才取最新预发布并给所有提前 return 分支拼 `premark` | `core.py:2715 _scan_release()` |
| `Engine.install_mode_for(name)` 是安装策略唯一取值入口（单程序覆盖 > 全局）；`incremental_over()` 绝不删除任何文件，依赖解压还原 mtime | `core.py:2550`、`core.py:4223`、`core.py:3972 extract_archive()` |
| 解压后 `locate_root(anchor)` 必须命中 anchor，否则中止且不动原目录；任何异常回滚备份、不写 `records`、不标 `latest` | `core.py:4053`、`core.py:3191 _update_release()` |
| 手动标记在 `config.json`，更新结果在 `records.json`：更新成功必须 `set_manual_version(it.name, "")`，扫描时还要做「记录比标记新 → 清标记」自愈；两处写配置走 `Engine._cfg_lock`。跳过版本（v1.6.55）存 `records.skipped`，扫描命中时 `it.status = "skip"`、详情「已跳过此版本（vX.Y.Z）…」；`update_all` / `silent_update_all` 只挑 `update/unknown`，skip 项不会被批量更新 | `core.py:2139 set_manual_version()`、`core.py:2715 _scan_release()`、`Engine.skip_version()/unskip_version()` |
| 离线快照两条路都要刷新：`apply_snapshot()` 用 `records.versions` 纠正过期快照；更新/撤销收尾 `save_snapshot()`；新增需离线还原的 `Item` 字段必须进 `SNAP_FIELDS` | `core.py:2303 SNAP_FIELDS` / `:2318 apply_snapshot()`、`app.py:1712 _on_update_all_done()` |
| 排除项 `normalize_exclude()` 一律折叠为小写相对路径，`Excludes.hit()` 沿祖先链比前缀；不再按 basename 到处匹配；从根外起步的枚举要显式传 `excl=` | `core.py:3546` / `:3568` / `:3666` |
| 导航按 `_NAV_ORDER`（home/programs/strategy/settings）定位，不硬编码 stack index；带任务指令的 CLI 绕开「当天已检查」闸门，忙时排队不并发，转发前去掉 `quit_after` | `app.py:35 _NAV_ORDER` / `:1169 _run_cli_action()` / `:2037 main()` |

## 5. 常见坑（现象 → 原因 → 怎么避免）

| 现象 | 原因 | 怎么避免 |
| --- | --- | --- |
| 进度到 60% 多重置、所有源都「校验失败」 | GitHub `assets[].digest` 带 `sha256:` 前缀，直接与 `hexdigest()` 比恒 False | 必须 `_norm_digest()` |
| 更新刚装完，重启又显示「待更新」 | `manual_versions` 未清或 `records.snapshot` 未刷新，当天扫描闸门已满足不再联网 | 成功分支清标记 + 刷新快照；`apply_snapshot()` 用 `records.versions` 单向纠正 |
| 设置「丢失」/ 被旧实例覆盖 | 旧实例退出时用过期内存覆盖新配置；展开层参与加载盖掉新默认 | 写前 mtime 保护 + 保护字段合并；`config.user.json` 唯一权威；从 `config_backups/` 恢复 |
| 自定义 `proxy_ports` 退出时被重置 | 设置页曾从 `cfg["proxy"]["proxy_ports"]` 读，权威位置是顶层 `cfg["proxy_ports"]` | 只从顶层读写（v1.6.46 D1 修复） |
| 撤销后版本显示矛盾 | 版本未知时残留旧 `it.local` | 清空 `it.local`，界面 unknown 分支不显示远端版本（v1.6.46 O1 修复） |
| 备份写 manifest 时 `FileNotFoundError` | `shutil.copytree` 的 `copystat` 让新备份 mtime = 源目录 mtime，按 mtime 清理时把刚建的删掉 | `backup_dir()` 复制后 `os.utime(out, None)`，清理候选排除本次产物 |
| 只复制了 `AutomateUpdater.exe`，双击报缺少 DLL / 起不来 | onedir 依赖同级 `_internal\`（DLL、`assets\`、`update.md` 都在其中） | 部署/迁移时 `AutomateUpdater.exe` 与 `_internal\` 一起复制（v1.6.50 起）；`app.py:2032 resource_path()` 走 `sys._MEIPASS`（onedir 下即 `_internal\`） |
| 更新后某些程序一直误报旧版本 | launcher/app 分离结构，探测指向根 launcher 旧版本 | `version_spec.subdir` 指向 `app` 子目录（v1.6.49 B1） |
| 界面正常但后台没做事 | Qt 槽异常被吞 | `_excepthook` 写 `crash.log`，提交前检查是否新增异常 |
| `save_records()` 偶发 `WinError 17 系统无法将文件移到不同的磁盘驱动器` | `config_dir()` 每次调用重新探测且探测文件同名，并发时互删探测文件导致误判不可写、在 exe 目录与 `%APPDATA%` 间来回切换；同一函数两次取 `records_path` 落在不同盘 | `config_dir()` 按进程缓存 + 唯一探测名；写盘前路径解析一次，临时文件与目标同目录（v1.6.62 修复） |
| 排除项写了却没生效 | 写成路径或带尾斜杠；v1.6.20 起只按填写的小写相对路径匹配 | 用 `Excludes(root, entries)` 与 `excluded_hits()` 校验，勿手写字符串前缀 |
| 长稳 T7 无法判定 | 本机每日重启，24h 连续观察被中断 | 记为「环境限制、不写通过」，见 BACKLOG.md |

## 6. 配置与状态文件

便携目录 `config_dir()`（`core.py`）：exe 同目录可写就用旁边，否则 `%APPDATA%\AutomateUpdater`。v1.6.62 起结果按进程缓存（键为 exe 所在目录），探测文件名带 pid + 线程号；`save_records()` / `_load_records()` 路径解析一次存局部变量，保证 `os.replace` 的临时文件与目标同目录同盘。

| 文件 | 写方 / 读方 | 损坏或回落行为 |
| --- | --- | --- |
| `config.user.json` | `save_config()` 写稀疏用户层（唯一权威）；`load_config()` 读 | 坏 JSON → 另存 `.corrupt`、回落 `default_config()`；用户 map（`install_mode_map` / `preserve_map` / `manual_versions`）非 dict 时 `_user_map_or_set()` 置空修复 |
| `config.json` | `save_config()` 写展开层（兼容老版本/人工查看）；加载时**不读** | 仅当 `config.user.json` 不存在时作为老安装迁移来源；坏 JSON 另存 `.corrupt` |
| `records.json` | `Engine` 写 `versions` / `updated_at` / `last_check` / `snapshot` / `skipped`（v1.6.55：`{记录键: 版本号}`，右键「跳过此版本」写入） | 损坏副本另存 `records.json.corrupt`；启动 `apply_snapshot()` 用 `records.versions` 纠正过期快照；`SNAP_FIELDS` 白名单决定离线还原字段；`skipped` 非法类型在 `_load_records` 规范化为 `{}`，远端出现更高版本时 `_scan_release` 自动 pop 解除 |
| `config_backups/` | `_backup_config_file()` 写 `config-*` 与 `userlayer-*` | 按分钟去重；**保留 7 天内全部 + 400 份数量兜底**（不是 20 份） |
| `config.save.log` | `save_config()` 追加审计（时间 / pid / 关键项计数 / MERGED） | 600/200 行截断；绝不写 webhook 与密钥 |
| `crash.log` | `_excepthook()` 写 Qt 槽异常 | 60 秒同类合并 + 600 行绝对兜底 |
| `logs/error.log` | `core.log_error()` 写完整堆栈 | 超过 1 MB 只留最后 400 KB；`cleanup_runtime()` 按 7 天清 |
| `dlcache/`（`*.part`） | `download()` 写，成功路径删整包 | `cleanup_dlcache(keep_days=7, max_bytes=2GB)` 启动后台清，10 分钟内刚写过的文件宽限不清 |

## 7. 怎么扩展

| 扩展点 | 固定接点 |
| --- | --- |
| 新增内置程序规则 | `core.py:BUILTIN_PROGRAMS` 加 `name` / `match` / `repo` / `asset_regex` / `anchor` / `version`（`type` 支持 json/exe/regex/record，`subdir` 用于 launcher/app 分离） |
| 新增配置项 | `core.py:default_config()` 加默认值 + `_normalize()` 做类型/枚举校验；新增用户 map 时加进 `USER_OWNED_MAPS`；需要离线还原的 `Item` 字段加进 `Engine.SNAP_FIELDS` |
| 新增安装模式 | `INSTALL_MODES` / `INSTALL_MODE_LABELS` / `INSTALL_MODE_SHORT` + `_install_with_retry()` 分支 + `StrategyPage._sync_mode_desc()` 文案 |
| 新增页面 / 导航 | `app.py:_NAV_ORDER` 与 `_NAV_TITLES` + `MainWindow` 内 `QStackedWidget` + `pages.py` 页面类；所有定位按 key，不按索引 |
| 新增通知渠道 | `default_config()` 对应段 + `MainWindow` 通知分派；钉钉口径见 `send_dingtalk_raw()`（仅认 `errcode == 0`，非 JSON 返回 False） |
| 新增随包资源 | `AutomateUpdater.spec` 的 `datas` + `resource_path()` 读取（源码运行与打包运行都要能读；onedir 下 `sys._MEIPASS` 指向 `_internal\`） |

## 8. 怎么验证

```powershell
pip install PySide6 pillow py7zr pyinstaller
python verify_smoke.py              # 一键冒烟（约 1 秒）
python app.py                       # 直接运行
python app.py --tray                # 后台静默启动（开机自启用这个）
python -m PyInstaller AutomateUpdater.spec --noconfirm --clean
```

- v1.6.50 起为 onedir：产物 `dist\AutomateUpdater\`（`AutomateUpdater.exe` + `_internal\`）；部署时 `AutomateUpdater.exe` 与 `_internal\` 必须同级整体复制，`config_dir()` 取 exe 所在目录（不是 `_internal\`）。
- 回归脚本惯例：放 `_test/`（不入库），命名 `verify_au_v<版本>.py`；核心逻辑优先纯 Python 断言，UI 改动补离屏 `MainWindow` 冒烟（`win._save_cfg` 打 no-op，避免写真实配置）。截图前改 `core.APP_ID` 防撞单实例。
- 提交前确认：`config.json` / `config.user.json` / `records.json` 未入库、无真实凭证、版本号与 `core.APP_VERSION` 一致、`crash.log` 无新增异常。
- 真机已验证路径（见 BACKLOG.md）：真实端到端更新（ripgrep 14.1.0→16.0.0）、真实网络异常（502/404/429/错误页/Token 401/Content-Length 不符）、CLI 计划任务 FIFO 排队、四种安装模式、真实撤销、B1/B2/D1/O1 修复回归。

## 9. 已知边界与未验证项

**已知边界（不修代码，用户须知）**：
- `.7z` 包需要 `py7zr` 或本机 7-Zip；未绑定程序不更新；程序占用时等待或跳过；系统通知依赖 Windows 通知中心。
- 手动代理仅支持 `http://`，不支持 `socks5://`。
- 长稳 T7（24h+ 托盘常驻）：**环境限制，无法判定，不写通过**（本机每日重启中断 15 分钟样本，详见 BACKLOG.md）。
- 低优先级补测 8–11（自启/托盘/单实例、日志清理真实目录、三套皮肤、大文件续传）：**未跑，待验证**。
- **分发形态（v1.6.50）**：onedir 目录分发（`AutomateUpdater.exe` + 同级 `_internal\`），不能只拷 exe；已在本机完成构建与启动冒烟，未做代码签名与多版本 Windows 矩阵实测。
- 真实系统级断网子项：**阻塞，未验证**（本环境 `api.github.com` 解析回环，防火墙出站规则不拦回环）。
- BACKLOG.md 中 `verify_v1645/` / `verify_v1646/` / `evidence/` 等路径为测试期产物，当前仓库不含这些文件，仅作实测结论留档。

---

# 附录：原《PROJECT.md》全文与逐版本补记（原文保留）

> 以下章节编号属于原始文档，与正文 §1–§9 无关。其中 §6「`load_config()` = 默认 + 浅合并」已被 v1.6.22「默认 + 用户层」取代；§14 的「滚动 20 份」已被 v1.6.43「7 天 + 400 份」取代；§9 的验证脚本与截图说明反映当时测试环境，当前以正文 §8 与 BACKLOG.md 为准。

---

# PROJECT · 项目地图（给 AI / 开发者）

> 本文面向「需要接着改这份代码」的人或 AI。读完应该能回答：代码在哪、一次检查/更新怎么走、哪些约定不能破、改完怎么验证。
> 人类用户请看 [README.md](README.md)，版本变更请看 [update.md](update.md)。

**30 秒版**：`core.py` 是不带 Qt 的纯逻辑引擎（扫描 / 下载 / 解压 / 覆盖 / 回滚 / 网络），`app.py` 是窗口 + 5 个后台 worker + 单实例入口，`pages.py` 是首页/列表/设置/更新策略与弹窗。业务判定集中在 `core.py`；**下载与镜像策略经过多次返工，改之前务必读第 8 节的不变量**。

---

## 1. 定位与边界

| 做什么 | 不做什么 |
| --- | --- |
| 扫描本机若干根目录，识别其中的 git 仓库 / GitHub Release 绿色程序，比对版本并更新 | 不做游戏日常检查（那是姊妹项目 [daily-checker](https://github.com/DADiDiDiDA/daily-checker) 的职责） |
| 自动代理探测、镜像测速、社区加速节点同步、断点续传、校验、备份与回滚 | 不碰未绑定的程序、不改动用户的文件夹名称、不安装系统级依赖 |
| 托盘常驻、按间隔后台查版本、通知与静默更新 | 准备流程（拉节点 + 测速）每天一次，用日期闸门控制；查版本不按天限制 |

两个仓库 `daily-checker` / `automate-updater` 的 `app.py` 前 ~110 行、`theme.py`、`backdrop.py`、`widgets.py` 大量代码同源；在一个项目修了通用控件的坑，评估是否同步到另一个。

## 2. 运行环境

- Windows 10/11（`ctypes` 亚克力、注册表自启、托盘、`tasklist` 判断进程占用、`CREATE_NO_WINDOW`）
- Python 3 + `PySide6`；`pillow`（图标）；`pyinstaller`（打包）；`py7zr` 或本机 7-Zip（`.7z` 解压）；`git`（仓库类程序）
- `core.py` **只依赖标准库**（`urllib` / `zipfile` / `concurrent.futures` / `subprocess` / `threading`…），不 import PySide6，可独立测试
- 子进程一律带 `SILENT = {"creationflags": 0x08000000}`（Windows），禁止弹控制台窗口

## 3. 文件地图

| 文件 | 层 | 职责 / 关键入口 |
| --- | --- | --- |
| `core.py` | 逻辑 | 常量与 `BUILTIN_PROGRAMS`、`default_config()` / `_normalize()`、镜像与节点管理、`Item` dataclass、`Engine`（扫描/更新/回滚/通知，`clear_download_cache()` 按程序名前缀清理整包与 `.part`）、`download()`、解压与覆盖工具 |
| `app.py` | 应用 | `ScanWorker` / `UpdateWorker` / `UndoWorker` / `MirrorWorker` / `NodesSyncWorker`；`MainWindow`（含 `redownload_one()`：清本程序下载缓存后强制重装最新版）、`AssetDialog`、`BindDialog`、单实例、`main()`、`_excepthook` |
| `pages.py` | 页面 | `HomePage`、`ItemListView`（列表行直接持有 `rows`，含 `row_redownload` 冒泡）、`SettingsPage`、`StrategyPage`（更新策略页：全局策略 + 检查调度 + 按程序统计/入口）、`ChipFlow`（自适应流式胶囊布局）、各 `ThemedDialog`（`MirrorDialog` / `NodesDialog` / `PreserveDialog`（按实际关键词匹配语义展示单程序保留目录）/ `StrategyDialog` / `VersionDialog` / `ExcludeDialog`）、`_date_ord` / `_time_ord` 排序辅助 |
| `widgets.py` | 控件 | 与姊妹项目同源的通用控件（`NumberStepper`、`WrapLabel`、`ThemedCombo`、`Card`、`Badge`…） |
| `theme.py` / `backdrop.py` | 主题 | 3 套皮肤 × 明暗；`tint()` / `flat()` / `scoped()`；玻璃背景实时取景 |
| `tray.py` | 托盘 | 图标（蓝紫渐变 + 白箭头 + 红点角标）、右键菜单、悬停提示 |
| `autostart.py` | 系统 | 开机自启：v1.6.65 起为管理员计划任务 `AutomateUpdater`（旧 Run 键值名 `AutomateUpdater` 兼容），`repair()` 便携自愈与迁移 |
| `AutomateUpdater.spec` | 构建 | PyInstaller onefile，`assets/` 打进包，`console=False` |
| `assets/` · `tools/` | 资源 / 开发脚本 | 图标；诊断用脚本（多数被 `.gitignore` 排除） |

依赖方向（**单向**）：

```
app.py  ──>  pages.py  ──>  widgets.py ──> theme.py / backdrop.py
   │             │
   └──> core.py（纯逻辑，不认识任何 Qt 类） <── pages.py 也直接调用
```

`MainWindow` 持有 worker 实例并通过 `Signal` 回主线程；`ItemListView` 用行级 signal（`row_asset` 等）把操作冒泡给窗口，页面之间不互相引用。

## 4. 核心数据模型：`Item`（`core.py`）

| 字段组 | 字段 | 含义 |
| --- | --- | --- |
| 身份 | `key` / `name` / `kind`(git\|release) / `path` / `repo` | `key` 是列表与快照的唯一键 |
| 检查结果 | `status` / `local` / `remote` / `detail` / `published` / `notes` / `notes_url` | 见第 5 节状态机 |
| 资产 | `asset` / `asset_size` / `asset_digest` / `asset_regex` / `asset_pick` / `asset_options` / `download_url` / `anchor` | 见第 7 节资产选择 |
| 更新 | `preserve` / `version_spec` / `state` / `scanned` / `scanning` / `updated_at` | `version_spec` 描述本地版本怎么读 |
| UI | `progress` / `message` / `error` / `archived` / `local_size` / `local_manual` | `message` 是阶段/线路文字，**不要被纯进度刷新覆盖** |

`Item.to_dict()` 直接返回 `__dict__.copy()`；`Engine.SNAP_FIELDS` 是把结果存进 `records.snapshot` 供离线还原的白名单（`status / local / remote / detail / published / local_manual / local_size / asset / asset_size / asset_digest / download_url / anchor / updated_at / notes`）。**新增需要离线还原的字段必须加进 `SNAP_FIELDS`**。

## 5. 状态机

| 字段 | 取值 | 语义 |
| --- | --- | --- |
| `status` | `unknown` · `update` · `latest` · `error` · `skip` · `unbound` · `choose` · `running` | 检查结果。`choose` = 多个安装包等用户选择，**禁止直接更新** |
| `state` | `idle` · `queued` · `running` · `done` · `failed` | 任务执行状态，与 `status` 正交 |
| `scanned` / `scanning` | bool | 本轮已检查 / 正在检查（列表显示「检查中」而不是「待检查」） |

状态到界面文案的映射在 `pages.py`（`choose` → 「待选择」/ warning）。失败时 `it.state = "failed"`，并按原因设 `status` 为 `error` 或 `skip`。

## 6. 配置结构（`config.json`，`version: 6`）

`load_config()` = `default_config()` + 用户文件浅合并 + `_normalize()` 归一化升级（旧字段清理、类型修正、枚举校验）。

| 段 | 关键键 |
| --- | --- |
| `roots[]` | `path` · `exclude[]`（只写文件夹名）· `depth` · `enabled` |
| `preserve` / `preserve_map` | 全局保留关键词；程序名(小写) → `{"custom": true, "list": [...]}`。v1.6.10 起是「名字含关键词」模糊匹配；`config.version` 升到 4（删 data/logs/3rdparty、加 settings）、5（删 configs、saves 改 save）、6（settings 改成词根 setting）各做一次一次性替换，只换默认值、用户自定义原样保留；v6 之后自己填的 `settings` 不再被改写 |
| `proxy_ports` / `proxy` | 探测端口表；`mode` = auto / manual / off，`url`（**仅 `http://`**） |
| `github_token` | GitHub PAT（默认空 = 匿名，60 次/小时）。随 v1.6.29 加入：`http_json()` 只在请求官方 `api.github.com` 本体、且无代理或代理是本机（v1.6.36 收紧）时附带 `Authorization: Bearer`；镜像、社区节点、非本机代理一律不发，防止凭证经第三方中转泄漏。v1.6.37：设置页可点「检测有效性」验证；系统环境变量代理也会被强制绕开。v1.6.38：新增「生成 Token →」跳转 github.com/settings/tokens |
| `manual_versions` | 程序名(小写) → 手动标记的本地版本。**更新成功后必须清除**，否则会压住 `records.versions` 里的新版本（见第 8 节） |
| `mirrors` | `enabled` · `list`（用户可编辑）· `seeded` · `daily_check` · `chosen` · `ranking`([[毫秒, url]]，`-1` = 未响应) · `ranking_sig`（候选 md5）· `auto_nodes` · `nodes_url` · `nodes` · `nodes_fetched` · `nodes_attempt` · `nodes_error` · `probe_before` · `daily` |
| `update` | `timeout_min`(10) · `install_mode`(clean/overwrite/wipe/incremental，默认 clean) · `retry_on_locked` · `retry_wait_min` · `scan_workers`（同时检查数，默认 3、夹到 1–6） |
| `install_mode_map` | 程序名(小写) → `clean` / `overwrite` / `wipe` / `incremental`；缺省或非法值 = 跟随全局 `update.install_mode`。由 `_normalize()` 补默认并清非法值，无需版本迁移 |
| `background` | `close_to_tray` · `run_at_startup` · `check_enabled`（**仅后台定时器**）· `interval_min`（后台查版本间隔，5–1440，默认 60）· `auto_mode`(off/silent/notify) · `notify_methods[]` |
| `backup` / `dingtalk` / `ui` / `programs` / `last_scan` | 备份份数、通知凭证（默认全空）、`ui.sort` + `ui.prior`、程序定制 |

**每日闸门**：`daily_state(cfg)` 读写 `mirrors.daily`，跨天自动清空，记录 `builtin` / `nodes` / `ranked` / `scan` 四段；`mark_scan_done()` **只在未取消时**写。**v1.6.10 语义**：这四段只约束「准备流程 + 本轮检查是否跑完」；`scan_pending()` 现在只被启动流程用于判断「今天是否第一次打开」，后台定时查版本不受它限制。`background.interval_min` 已重新启用（后台查版本间隔）。`slow_switch` / `stall_policy` / `min_speed_kbps` 仍是历史遗留，升级时清理，不要再读它们做决策。

## 7. 主流程

**启动（`app.py` / `MainWindow._startup_check`）**
1. 先 `_load_cached_items()`：`Engine.collect()` 出本地目录 + `apply_snapshot()` 还原 `records.snapshot`，**离线**把上次的结论铺到界面。
2. `scan_pending()` 为真（今天还没跑完一轮）→ `start_scan()` → `ScanWorker` 先 `daily_bootstrap()` 再 `scan_all()`；否则只展示上次结果。**这个判断不看 `background.check_enabled`**：启动首次检查是固定行为，后台开关管不到它。
3. **后台定时器**：`_apply_schedule()` 按 `background.interval_min`（默认 60，夹到 5–1440 分钟）启动；`_on_schedule_tick()` 每次到点都 `start_scan(silent=True)` **真联网查版本**，不再用 `scan_pending()` 拦成一天一次。跨天时 `daily_bootstrap()` 靠 `daily_state()` 日期清空自动补跑准备流程；窗口可见时也照查。
4. 手动「立即检查」/ 托盘「立即检查」不受任何闸门限制。

**每日准备（`Engine.daily_bootstrap`，顺序固定）**：内置加速地址测速 → `sync_nodes()` → `_probe_daily(force=True)`。当天跑过直接返回。
- **v1.6.10 起各步受设置页开关控制**：①③ 由 `mirrors.daily_check`（每天自动测速一次）控制，② 由 `mirrors.auto_nodes`（社区加速节点）控制。关哪个只跳过对应那一步，其余照常，`scan_all()` 始终执行；跳过的步骤也写 `st[...]` 完成标记，避免反复重判。`SettingsPage._save_mirrors()` 在开关变化时清掉对应的 `daily` 标记，让改动立刻生效。
- `sync_nodes()`：从 `NODES_URL`（`hubporg/ghproxy-next/components/nodes.ts`）取 `value:` 域名，`parse_nodes_ts()` 做中文→punycode、过滤 `github.com`、去重；抓取走「代理 → 直连 → `top_mirrors(8)` 转发 `raw.githubusercontent.com`」，24 秒总时限，**不依赖用户开本地加速**。成功/失败都写 `nodes_attempt`（当天不重试），失败保留旧 `nodes`。节点单独存 `mirrors.nodes`，**不混入可编辑的 `list`**。
- `_probe_daily()`：`probe_mirrors()` 并发自适应测速，结果写 `mirrors.ranking` + `ranking_sig`（候选集合指纹，变了就重测）；`sort_by_ranking()` 顺序 = 快 → `-1` 未响应 → 未测速；`top_mirrors(6/8/12)` 分别供 API / 抓取 / 下载。

**检查（`Engine.collect()` → `scan_all()`）**
- `find_git_repos()` / `find_program_dirs()` 按 roots + exclude + depth 收集目录；`sniff_program()` 匹配 `BUILTIN_PROGRAMS`（7 款内置精确规则）或从文件里 `sniff_repo()` 猜仓库。
- **检查调度（v1.6.14）**：`scan_all(workers=0)` 从 `cfg.update.scan_workers` 取并发上限（默认 3）；`ThreadPoolExecutor` 之外还按 `SCAN_SUBMIT_STAGGER=0.35s` 错峰提交，避免瞬时并发打挂线路。只有 `status="error"` 的项走 `_scan_with_retry()`，按 `SCAN_RETRY_DELAYS=(2,4)` 重试 2 次；每次等待用 `cancel.wait()`，点「停止」立刻中断。`on_retry` 回调由 `ScanWorker` 转成进度行提示，**不重置已完成计数**。测试可用 `stagger=0` / 显式 `workers` 关掉随机性。
- `_scan_git()`：`fetch` 后比落后提交数，**不论 behind 是否为 0 都写 `it.published`**（否则「按发布时间」排序会把已是最新的一大半挤到末尾）；`_git_changelog()` 收集提交日志。
- `_scan_release()`：`http_json()` 走镜像/直连回退拿 tag 与 assets，挑资产（下节），填 `download_url` / `asset_size` / `asset_digest` / `anchor`；`ver_gt()` 比较版本（数值分段）。本地版本取值顺序：**目录里读到的 `read_local_version()` > 手动标记 `manual_versions` > 更新记录 `records.versions`**；但 v1.6.11 起会先比对记录与标记，`ver_gt(recorded, mv)` 为真就判定标记已过期，清标记并改用记录值（存量状态自愈）。
- 时间类排序用 `_date_ord()` 转 `YYYYMMDD` 数值、空日期垫底，特殊优先规则（`prior`）**降为同日次要键**，否则会整体打乱时间顺序。

**资产选择（优先级固定：用户正则 > 选中文件 > 自动规则）**
- `asset_candidates()`：只认 `.zip` / `.7z`，排除 `source` / `sha256` / `checksum` / `symbol`；Windows / `win` / `x64` / `x86_64` / `windows` 优先，体积降序。
- 多候选且无正则、无用户选择 → `it.status = "choose"`，检查结束后弹 `AssetDialog` 让用户点选，写入 `cfg.programs[].asset_pick`。**已是 `latest` 的程序不弹**。
- `pick_asset(assets, pattern, picked)`：有 `asset_regex` 就严格匹配（0 匹配直接失败），否则按上述自动规则。
- 跨版本命中：`_picked_pattern()` 把文件名里的版本号段替换成 `\d+(?:\.\d+)+`，所以 `v1.5.1` 选过的包，下一版 `v1.5.2` 照样认得。
- 右键「下载文件筛选…」写 `asset_regex`，对话框实时显示匹配数；填了就严格按正则，匹配不到明确报错，不偷偷选别的包。

**下载（`core.download`）**
1. 候选按测速顺序尝试；`on_source` **只在连接成功、确认可读后**触发（失败的候选不在界面上闪）。
2. `200` 且 `Content-Length != expect_size` → `_BadSource` 直接跳过（错误页镜像实测 557 字节）；`206` 校验 `Content-Range` 起点与总长。
3. 流式写 `.part`；`STALL_TIMEOUT = 20` 秒无任何数据才判断流，先**在同源用 `Range` 续传重试**（`DOWNLOAD_ATTEMPTS = 3`，只有 `progressed` 才重试），续不上才换候选。**完全不看速度**。
4. 下完用 `_verify_digest()` 校验：先 `_norm_digest()` 剥掉 `sha256:` / `SHA256:` / `sha256=` 前缀、只认 64 位 hex，认不出的格式**跳过校验**而不是判失败。
5. 失败原因写 `download.last_error`，界面显示「下载失败：<原因>」；内容类错误（`content_err`）优先于连接错误上报；进度映射 `0.02 + p*0.63 → 0.65` 留给解压。

**安装 / 回滚（`Engine._update_release`）**
`extract_archive()` → `locate_root()` 用 `anchor` 定位程序根目录（**解压后必须命中 anchor，否则中止且不动原目录**）→ `backup_dir()` 备份 → `_install_with_retry()` 按 `Engine.install_mode_for(it.name)`（单程序覆盖优先，否则全局）分派：`clean` → `clean_replace(preserve)`；`overwrite` → `copy_over([])`；`wipe` → `clean_replace([])`（连保留目录也清）；`incremental` → `incremental_over()`（只写更新/缺失文件，从不删除）→ **成功分支清掉 `manual_versions` 里的过期标记、复位 `local_manual`** → `records.versions` 写 `it.remote` → `_stamp_update()` 写 records。两者都走 `should_preserve(name, is_dir, preserve)`：v1.6.10 起只匹配**第一层文件夹**且「名字含关键词即保留」（`preserve_keywords()` 小写去重），文件不参与、不递归深层；`__MACOSX` / `.DS_Store` / `_updater_undo.json` 仍单独跳过。
`retry_on_locked` 时用 `_wait_for_process_close()` / `_install_with_retry()` 每 3 秒重试，超时行按钮变「重试」，**不误标「已最新」**。任何异常回滚到备份（v1.6.55 起回滚遇文件占用最多重试 3 次、间隔 1 秒；无备份写「（未开启备份，无法自动回滚）」、回滚彻底失败写「请手动点撤销上次更新」），**绝不写 records、不标 latest**；撤销走 `undo_update()`，不要把 `_updater_undo.json` 拷回程序目录。

## 8. 关键不变量与已知坑（改动前必读）

**下载与镜像（返工最多，别回退）**
- GitHub API 的 `assets[].digest` 是 **`sha256:<hex>` 带前缀**，直接和 `hexdigest()` 比永远 `False` → 曾导致「每个源下满后判校验失败、删 `.part` 换源」，表现就是「进度到 60 多重置」。必须走 `_norm_digest()`。
- 不要恢复「速度低于 X KB/s 就换源」：`slow_switch` / `stall_policy` / `min_speed_kbps` 已彻底删除。断流判定只看「20 秒无写入」，且先同源续传。
- `progress_cb` **不要覆盖 `message`**（否则「下载中 · 线路」被刷掉）；`UpdateWorker` 用 `peak[item.key]` 记住最高进度，换源也不回退；纯进度刷新节流 0.12s。
- `app.py::_on_update_progress` 必须遍历 `(self.page_home.list, self.progs_list)`：**只有 `HomePage` 才包一层 `.list`，`ItemListView` 直接有 `rows`**。写错时 Qt 槽异常被吞，但 `_excepthook` 每个 chunk 落盘（实测 80 秒 2867 条 / 0.5MB）。异常钩子已按「异常类型 + 位置」60 秒合并计数。
- 镜像地址统一走 `normalize_mirror()` / `add_mirror()` / `remove_mirror()` / `reset_mirrors()`；手动代理**仅 `http://`**，不支持 socks5。
- 解压后 anchor 校验、失败回滚不写 records、取消显示「已取消」、预发布 tag 不顶掉稳定版——都是硬约束。

**版本标记（v1.6.11 修过，别回退）**
- 手动标记在 `config.json`，更新结果在 `records.json`，**两个存储不同步**就是 bug 源头：`_update_release()` 成功后只写 records 不清标记，重启扫描时手动标记优先于 records，刚装好的新版又被判成「待更新」。成功分支必须 `set_manual_version(it.name, "")`。
- 只改更新分支还不够：**升级前就已经是坏状态的用户不会被修复**。`_scan_release()` 里必须有「记录版本比标记新 → 清标记 + 用记录值」的自愈分支，也不用用户重新标记。
- `set_manual_version()` 会被扫描 worker 线程调用（自愈）和主线程调用（右键标记），写配置必须走 `Engine._cfg_lock` 串行化。
- 自愈的方向别写反：只有 `ver_gt(recorded, mv)` 才清；用户在程序外降级后手动标旧版本、或标记比记录新时，都要尊重标记。

**更新策略（v1.6.13，四种模式别混淆）**
- `INSTALL_MODES = (clean, overwrite, wipe, incremental)`，默认 `clean`（删除后覆盖）。`Engine.install_mode_for(name)` 是**唯一**的取值入口：先查 `cfg.install_mode_map[name.lower()]`，合法才用，否则回落到 `cfg.update.install_mode`。
- `_install_with_retry()` 里 `mode` 只在进入时读一次，四种分支的消息文案各不相同，测试/日志按文案能区分。
- `incremental_over()` 的语义是「**绝不删除任何文件**」：只写本地没有、或 `src mtime > dst mtime` 的文件，保留目录整棵跳过。别让它在任何分支里调用 `rmtree`/`os.remove`。
- `preserve`（保留文件夹）只在 `clean` / `incremental` 下有意义；`overwrite` / `wipe` 忽略它，UI 也应把 chips 置灰（`StrategyPage._sync_mode_desc`）。
- 「更新策略」现在是**独立侧边栏页**（`_NAV_ORDER = home/programs/strategy/settings`），设置页已移除该组。导航索引、快捷键、`_dev_shot` 都按 `_NAV_ORDER` 定位，**别再硬编码 index**。
- 策略在更新时读 `cfg` 实时值，改完设置无需重扫即生效。单程序入口只有一处：程序行标题旁的**策略徽章**（`ModeChip`）与右键「更新策略…」都走 `MainWindow.edit_strategy()` → `StrategyDialog`；
  改完由 `MainWindow._sync_item_modes()` 把 `install_mode_for()` 的结果写回 `Item.mode` / `Item.mode_over` 并 `row.refresh()`，不要再让 `StrategyPage` 自己维护一份程序清单（那正是以前两页对不上的原因）。

**检查调度 / 保留词根（v1.6.14）**
- `scan_workers` 只控制**检查**并发，不影响 `UpdateWorker`（更新仍逐个串行）；改成 1 就是严格排队，但错峰间隔仍然生效。
- 重试只在 `_scan_with_retry()` 里做一次包裹，**不要**在 `_scan_git` / `_scan_release` 内部再加重试，否则次数会翻倍；`choose` / `unknown` / `latest` 等状态都不重试。
- `DEFAULT_PRESERVE` 用「词根」`setting` 后，`settings` 由模糊匹配自动覆盖（`should_preserve()` 不区分大小写、只匹配第一层文件夹）；迁移只认**小写等于 settings** 的旧默认值，别把用户自定义的 `my_settings` 也改掉。

**命令行指令（v1.6.15）**
- `main()` 解析 `sys.argv`：`--check` / `--update` / `--notify` / `--quit-after` / `--hidden`（别名 `--tray`/`--silent`/`--background`/`-t`）/ `--show` / `--help`。`--show` 优先于 hidden；`--update` 已包含 `--check` 语义。
- 带任务指令时 `MainWindow.__init__` 走 `_run_cli_action()`，**不要**再走 `_startup_check()` 的「今天已检查就跳过」闸门，否则计划任务会静默失效。
- 执行链：`_run_cli_action()` → `start_scan(silent=True)` → `_cli_on_scan_done()` →（`--update` 时 `_start_update(background=True)`）→ `_on_update_all_done()` → `_cli_finish()`。`_cli_finish()` 按 `--notify` 通知一次、按 `--quit-after` 退出，并 `_drain_cli_pending()` 跑下一条排队指令。
- 忙时（扫描/更新/撤销在跑）新指令存 `_cli_pending`，**不能并发启动第二个 worker**；二次实例转发的 IPC 负载是 `{show, hidden, cli}`，转发前必须 `c.pop("quit_after", None)`，否则常驻托盘会被计划任务退掉。
- CLI 分支在 `_on_scan_finished()` / `_on_update_all_done()` 里提前 return，普通后台自动更新与 `_notify` 去重逻辑不受影响；无指令时所有 `_cli_*` 标志保持 False。

**检查结果快照（`snapshot`）也会过期，别只修「读取」那条路**
- 启动先离线铺列表：`_load_cached_items()` 调 `apply_snapshot()` 把 `records.snapshot` 套回界面；只有当天没检查过才联网重扫（`scan_pending()` 看 `mirrors.daily.scan`）。所以**更新成功若不刷新快照，且当天扫描闸门已满足，重启后一定会把刚装好的新版又显示成「待更新」**——v1.6.12 之前就栽在这。
- 两处都要刷新快照：① `apply_snapshot()` 用 `records.versions`（更新后的权威版本）纠正过期快照项（记录版本比快照本地版本新即以「已更新」处理，并立刻 `save_snapshot()` 回写）；② 更新收尾 `_on_update_all_done()` 调 `save_snapshot(self.items)` 持久化最新结果。
- `apply_snapshot()` 纠正的方向同样别写反：只在 `ver_gt(记录版本, 快照本地版本)` 时改；记录缺失或记录比快照旧时一律不动，避免把盘上真实的新版误判、或向下篡改。**新增需离线还原的 `Item` 字段必须加进 `SNAP_FIELDS`**（否则 `save_snapshot` 不存、下次还原丢数据）。

**Python / Qt 通用**
- **别拿模块名当局部变量**：`except Exception as re` 会让整个函数的 `re.sub(...)` 抛 `UnboundLocalError`（v1.6.1 让所有 Release 更新全废，v1.6.3 改名 `lock_err`）。可用 AST 静态检查守卫。
- `QLineEdit.end()` 在 PySide6 需显式 bool，按数字键可能抛异常 → 用 `setCursorPosition()`。
- Qt 槽里的异常被吞 → 装了 `_excepthook` 写 `crash.log`；界面正常不等于没抛异常。
- 无父级 `show()` 会弹顶层小窗；重建列表用 `hide()` + `removeWidget()` + `deleteLater()`，不要 `setParent(None)`。
- 无选择器的 `setStyleSheet` 会级联进 `QTipLabel` / 子按钮；内联样式走 `theme.scoped()` / `tint()` / `flat()`。`QListWidget` 在深色主题下需 `viewport().setAutoFillBackground(False)` + `QListWidget QWidget{background:transparent}`，否则是一块白底配浅字。
- 折行用 `widgets.WrapLabel`；`NumberStepper` 用透明 `QLineEdit` + `paintEvent` 画单位（输入时单位不消失）。
- 折行/短按钮别用「小 `setFixedHeight` + 大 padding」，会裁字。

**测试与截图**
- `ThemedCombo.set_value()` / `ToggleSwitch.setChecked()` 需 `emit=True`；离屏 `exec()` 要打桩；父窗口不 `show()` 时子 `isVisible()` 恒 `False`。
- UI 改动必须离屏完整构建 `MainWindow` 冒烟，`win._save_cfg` 打 no-op（否则测试写进真实配置）。
- 截图前把 `core.APP_ID` 改成带 `.shot` 的值防撞单实例；先 `THEME.set_mode("light")` + `refresh()` 再构造窗口；离屏中文变方块时用真实 `windows` 平台。

## 9. 构建与验证

```powershell
python -m PyInstaller AutomateUpdater.spec --noconfirm --clean
python app.py                 # 直接运行
python app.py --tray          # 后台静默启动（开机自启用这个）
```

- `.gitignore` 排除 `build/` `dist/` `dist_new/` `_test/` `config.json` `records.json` `crash.log` 与开发截图。
- **两个「日志」别混**：① 每行的「日志」按钮（`ProgramRow.log_btn`，右侧倒数第二个）看的是 `Item.notes`——检查到的该程序最新版本 Release 说明 / Git 提交记录，`notes` 在 `SNAP_FIELDS` 里随快照持久化；按钮**始终显示**，无说明时展开显示占位提示，别再加 `setVisible(bool(notes))` 把它藏掉。② 「设置 → 关于 → 版本日志」看的是程序自身的变更史 `update.md`，随 exe 打包（`spec` 的 `datas` 里 `('update.md', '.')`），走 `MainWindow._view_changelog()` → `ChangelogDialog`，用 `resource_path("update.md")` 读打包快照；源码直接跑时退回同目录的 `update.md`。新增版本条目只需改 `update.md`，不用改 UI。
- 验证脚本放 `_test/`（不入库），命名惯例 `verify_au_v<版本>.py`；核心逻辑改动优先补纯 Python 断言，UI 改动再补离屏冒烟。
- 真机验证过的关键路径：`daily_bootstrap` 全流程（88 条候选中 44 条可用，约 20s）、138MB 资产下载 + 校验 + 进度不回退（约 18s）。
- 提交前确认：`config.json` / `records.json` 没被带上、没有真实凭证、版本号与 `core.APP_VERSION` 一致、`crash.log` 无新增异常。

## 10. 改动自查清单

1. 网络/下载改动是否仍遵守「不看速度、20 秒无写入、同源续传 3 次」？有没有把 `slow_switch` 类逻辑带回来？
2. 新增/修改的 `sha256` 校验是否走 `_norm_digest()`？
3. 新增需离线还原的 `Item` 字段是否加进 `SNAP_FIELDS`？
4. 进度回调有没有覆盖 `message`？换源时进度会不会回退？
5. 准备流程是否仍按天走 `daily_state()`、改动开关时有没有清对应标记？后台 tick 有没有被 `scan_pending()` 误拦？`mark_scan_done()` 是否只在未取消时写？
6. 资产选择优先级是否仍是「用户正则 > 选中文件 > 自动规则」，且 `choose` 状态禁止更新？
7. 失败路径是否回滚、不写 records、不标 `latest`？
8. 解压后 anchor 校验、备份、占用重试是否都还在？
9. Qt 槽里新增代码会不会抛异常？`crash.log` 是否干净？
10. 新增配置键是否补进 `default_config()` 与 `_normalize()`，旧配置能否兼容？
11. 保留名单改动是否仍只匹配第一层文件夹、不递归、不把同名文件当目录？默认值变化是否同步升 `config.version` 并写一次性迁移（用户自定义词不能被吞）？
12. 设置页控件构造顺序变了之后，槽函数里访问后面才创建的控件是否都有 `hasattr` 守卫？
13. 版本比对相关改动是否同时覆盖「更新成功时清标记」和「扫描时自愈存量标记」两条路径？
14. 安装策略取值是否只走 `Engine.install_mode_for()`（单程序覆盖 > 全局）？四种模式的文案是否区分清楚、`incremental` 是否绝不删除文件？
15. 页面/导航改动是否按 `_NAV_ORDER` 定位，而不是硬编码 stack index？切到策略页与右键改策略后是否 `set_items()` 刷新了清单？
16. 检查调度改动是否仍遵守「并发上限 + 错峰提交 + 只重试 error + 停止立即中断」？重试回调有没有把进度计数冲掉？
17. 保留名单默认值变化时是否同步升 `config.version` 并写一次性迁移，且没有改写用户自定义词（含大小写不同的变体）？
18. CLI 改动是否仍保持「忙时排队不并发、转发去掉 quit_after、无指令不改变原流程」？带任务指令是否绕开了「当天已检查」闸门？
19. 新增随程序打包的资源（如 `update.md`）是否同步加进 `.spec` 的 `datas`？关于页入口在源码运行和打包运行两种情况下是否都能读到内容？
20. 改动 `Item` 字段或 `SNAP_FIELDS` 后，离线启动（`apply_snapshot`）能否还原新字段？需要常显的按钮是否被 `setVisible(bool(...))` 藏掉？

## 11. v1.6.18 全量核查补记

- **`save_config` 必须串行化**：UI 线程与后台线程（每日流程 / `set_manual_version`）都会写，固定 `.tmp` 名会互相截断，半截 JSON 被 `os.replace` 成正式文件后，下次启动静默回落默认配置。加模块级 `RLock` + 按 pid 命名临时文件；解析失败另存 `.corrupt`。
- **`dlcache` 有生命周期**：整包只在成功路径删除，失败/取消分支会长留。`cleanup_dlcache(keep_days=7, max_bytes=2GB)` 在启动时后台跑。
- **增量覆盖依赖 mtime**：`_extract_zip` 必须还原 `info.date_time`，否则解出的文件永远比本地「新」，`incremental` 退化成全量覆盖。
- **版本解析要容错**：tag 可能带前缀（`M9A-v1.2.3`）与 `+build`；预发布段按 `.` 拆分后数字段按值、字母段按字典序比较（`beta.10 > beta.2`），不能直接比字符串。
- **资产选择先看架构**：`-win-arm64` 往往体积最大，只按体积会选错；先排除 arm64、优先明确 x64 的包。
- **快照要跟着状态走**：撤销更新后必须 `save_snapshot()`，否则当天不再联网，重启按旧快照显示「已最新」。
- **备份元数据不进程序目录**：`_updater_manifest.json` 要加进 `copy_over` / `incremental_over` 的跳过列表。

## 12. v1.6.19 补记

**排除文件夹（语义：排除即含全部子文件夹；v1.6.20 起只按指定位置匹配）**
- `core.normalize_exclude(entry, root)` 是唯一入口：统一正/反斜杠、压缩重复分隔符、去首尾分隔符与引号空格、绝对路径（且在本根目录内）折算成相对路径、`..` 之外一律丢弃。配置加载时 `_normalize()` 用它批量归一化并去重，`depth` 夹到 1–8。
- `core.Excludes(root, entries)` 是唯一的匹配器：条目按「有没有分隔符」分成 `names` / `paths`，`hit()` 做**祖先链判定**（路径上任意一层命中即整支排除）。`find_git_repos` / `find_program_dirs` 走 `prune()`，`dir_size()` 也接 `excl=` 参数——凡是从根目录之外起步的枚举（体积、以后新增的入口）都必须显式传入，否则会出现「排除了但在统计里还在」。
- 别再用「`rel in excl` 精确比对」：写成 `A/B`、带尾斜杠、贴绝对路径都会静默失效，这正是 v1.6.19 修的主诉。
- `core.excluded_hits(root, entries)` 给界面做校验（命中 / 未匹配），直接按文件系统验证、不依赖扫描剪枝；设置页与「排除…」窗口的实时提示用它。
- `Engine.exclude_path()` 会拒绝三类写入：已存在、与已有条目等价、被上级（含同名规则）覆盖——`Excludes.hit()` 判定，不要再手写字符串前缀比较。

**程序行策略徽章**
- `Item.mode` / `Item.mode_over` 由 `Engine.collect()` 写入（`install_mode_for()` + `install_mode_map` 命中判断），`SNAP_FIELDS` 不含它们，因为策略是配置而不是检查结果，每次 `collect()` 都重算。
- `widgets.ModeChip` 继承 `Badge`，自绘 hover 底色；`ProgramRow.refresh()` 里 Git 行 `setText("")` 直接隐藏。
- 改全局默认策略时 `StrategyPage.config_changed` 连着 `_sync_item_modes()`，否则所有「跟随全局」的徽章会停在旧文案。

## 13. v1.6.20 补记

- **排除项不再按名称到处匹配**：§12 的 `names` 集合已删除。`normalize_exclude()` 一律折叠成小写相对路径，`Excludes.paths` 只存路径，`hit()` 沿祖先链比前缀——写 `Cache` 只匹配 `root\Cache`，写 `MAA\Cache` 才匹配深处同名。别再恢复「basename in names」那套逻辑。
- `excluded_hits()` 因此简化成一次 `os.path.isdir(root\条目)`，不再遍历目录树；扫描判定与界面校验天然一致。
- `.git` 之类的隐藏目录本来就由 `Excludes.prune()` 的 `d.startswith(".")` 跳过，配置里不需要也不该再写；`_normalize()` 会把老配置里的 `.git` / `xxx\.git` 项清掉。
- `proxy_ports` 的权威位置是**配置顶层**（`resolve_proxy()` 读 `cfg["proxy_ports"]`），不是 `cfg["proxy"]["proxy_ports"]`。设置页输入框在「本地代理 = auto」时才显示；`_save_proxy()` 负责解析去重、夹 1–65535，并把规范化文本回填输入框。
- `mirrors.probe_before` 现在由设置页「下载前补测速」开关写入；它只影响下载前是否 `ensure_mirror()`，不动 `mirrors.daily` 的每日流程标记，切它不需要清当天闸门。
- 回归：新语义与两个新选项都收在 `_test/verify_au_v1620.py`（38 项）；v1.6.19 的两条旧断言已改写。

## 14. v1.6.21 补记：配置防丢

- `save_config()` 以前只做「加锁 + pid 临时文件 + os.replace」，能防写坏，但防不住**旧实例退出时用过期内存覆盖新配置**（现象：刚加的排除项 / 单程序策略重启就没了）。
- 现在 `load_config()` 记下文件 mtime（`_CFG_LOADED_MTIME_NS`），`save_config()` 每次写前比对：若 mtime 既不是我们读入时的、也不是自己上次写入的（`_CFG_LAST_WRITE_NS`），说明有别的进程改过 → 先 `_merge_protected_from_disk()` 把磁盘上多出来的 `roots[].exclude` / `install_mode_map` / `preserve_map` / `manual_versions` 并回来（只加不删），再写。写完更新 `_CFG_LAST_WRITE_NS`。
- 合并只针对「磁盘有、内存没有」的键，所以正常删除操作不会被误恢复；同一进程连续写盘也不会重复追加。
- 每次写盘前把上一版复制到 `config_backups/`（按分钟去重，滚动 20 份），`config.save.log` 只记时间 / pid / 关键项计数，**绝不写 webhook 与密钥**。
- 回归见 `_test/verify_au_v1621.py`（13 项）：外部写入合并、正常写盘不误合并、备份与审计、真实重载。

## 15. v1.6.22 补记：排除刷新 + 配置分层

**右键排除必须整支移除并重扫**
- `MainWindow.exclude_item()` 以前只按 `it.key` 删被点的那一行，兄弟子仓库（如 `Git-Maawork\FGO`、`\E7`）还留在程序列表里，用户会以为「排除没生效」。
- 现在写入排除后用 `core.Excludes(root.path, root.exclude).hit(i.path)` 过滤整个列表（一次去掉该文件夹及全部子孙），再 `QTimer.singleShot(200, self.start_scan)` 用新配置重扫；首页 / 程序页 / 策略页三个列表同步刷新。

**配置改成「默认 + 用户层」持久化（core.py §配置持久化）**
- 两个文件：`config.json` 是展开后的完整配置（给人看 / 给老版本读），`config.user.json` 是**唯一权威**的稀疏用户层，只存「与当前默认值不同」的键。
- `config_delta(defaults, cfg)` 生成差异：字典递归、列表整体替换、删除用 `{__au_remove__: True}` 墓碑；`USER_OWNED_MAPS`（`install_mode_map` / `preserve_map` / `manual_versions`）整个存，因为键名完全由用户决定。
- `apply_config_delta(base, delta)` 把用户层叠加到默认上。**加载时如果 `config.user.json` 存在就完全不读 `config.json`**：展开层里存着「写盘那一刻的旧默认值」，一旦参与加载就会把升级后的新默认值盖回去（这正是「更新后配置像被重置」的元凶之一）。只有用户层不存在时才把 `config.json` 当老安装迁移、转成差异。
- 写盘顺序：先写用户层（权威）再写展开层（兼容），崩在中间也不会丢用户设置。v1.6.21 的 mtime 保护、`config_backups/`、审计日志都保留，保护性合并现在从两层文件都读。
-  Consequences：`roots` 这类「整体归用户管」的列表，升级时默认里新增的项不会注入（用户可能故意删过），但用户没碰过的标量/字典默认值（如新增的网络参数、默认策略）会自动升级生效。
- 回归：`_test/verify_au_v1622.py`（25 项）覆盖分层、升级、老配置迁移、删除不复活、外部合并、排除过滤；v1.6.21 及此前全部回归无回退。

## 16. v1.6.23 补记：策略页口径

- `StrategyPage._rebuild_programs()` 只统计 `kind == "release"` 的程序（只有它们需要「替换文件」），但文案写的是「共 N 个程序」，与「程序」页的全部扫描结果（含 Git 仓库、待检查项）差一大截，用户很容易以为策略没生效。
- 现在文案显式区分三类：Release（按默认策略替换）、Git（clone/pull，不受策略影响）、待检查（扫描后自动归类），数字与「程序」页可对上。`n_over` 的统计口径不变（`install_mode_map` 里有合法值的个数）。
- 加了一个例外：没有任何 Release 程序时仍然提示「先在设置里添加目录并检查一次」，不显示 0 个。

## 17. v1.6.24 补记：备份目录的 mtime 陷阱

- `shutil.copytree` 结束会对每个目录 `copystat(src, dst)`，所以**新备份顶层目录的 mtime = 源程序目录的 mtime**。只要程序目录一段时间没动，它就会比历史备份还旧，「保留最新 N 份」按 mtime 排序时会把刚建的这份删掉；随后写 `_updater_manifest.json` 直接 `FileNotFoundError`（报错路径就是这个已消失的备份目录）。
- 现在 `backup_dir()`：复制后 `os.utime(out, None)` 归位；清理候选里显式排除 `out`；`getmtime` 用 try/except 跳过已消失项；保留份数按「新备份 + keep-1 份旧的」计算。**不要再把「按 mtime 排序清理」当成安全操作**，任何新增的清理逻辑都要先保护本次产物。
- 备份失败重试一次（换新目录）；两次都失败才抛出，`core.log_error()` 把完整堆栈写 `config/logs/error.log`（超过 1MB 只留最后 400KB）。界面 `it.detail` 去掉盘符前缀后截 110 字，并注明日志位置——以前 `short(...,90)` 会把路径切成 `..._backup\XXX_202…`，什么也看不出来。
- 清理前缀会撞车：`safe + "_*"` 对 `Maa` 会匹配 `Maa_bbb_*`（Windows 下大小写也不敏感）。清理前读 `_updater_manifest.json` 的 `app_name`，不同就跳过；`undo` 的候选列表也做了同样的容错排序。
- 回归：`_test/verify_au_v1624.py`（15 项）。

## v1.6.25 补记：待选择统计口径 + 首页视觉层次

- **`refresh_stats()` 的三种状态口径**：`upd` = update +（unknown 且已扫描）；
  `prob` 必须包含 `"choose"`。`choose` 表示同一 Release 有多个安装包、等用户右键选，
  它既不是可更新也不是已最新；漏掉就会出现「标题：全部已是最新 / 列表：待选择」。
  筛选栏的 `problem` chip 仍只数 error/skip/unbound（标签是「失败」，语义不同，别顺手合并）。
- **标题分支**：upd+prob → 「N 个有新版本，M 个需要处理」；只有 upd → 原文案；
  只有 prob → 「M 个程序需要处理」；两者都 0 → 「全部已是最新」。
- **`widgets.StatTile`** 新增 `value_size` / `tint_bg`：时间磁贴 18px 且不铺色底，
  三个状态磁贴铺 `color_key` 的 10%（深色 16%）淡底 + 22% 描边，与日常检查器一致。
- **`widgets.ElideLabel`**（从日常检查器移植，修正版）：`sizeHint` 按全文、
  `minimumSizeHint` 宽度 0、`setText` 后 `updateGeometry`；ProgramRow 的副标题改用它。
  注意别让 sizeHint 跟着已省略文本走，否则宽度为 0 时整段文字会消失。
- 主题：浅色 `surface()` 返回 card；亚克力 card `#FCFDFF`、莫奈 `#FEFBFF`、
  Miuix `#FCFCFD`；新增 `#tonal`（重新检查）与输入框 hover 描边。
- 设置行：内边距 17/14、行距 14、最小高 64、分组标题 `(4,12,0,2)`。
- 回归：`_test/verify_au_v1625.py`（19 项）；`_audit_buttons` 全过；历史 1.6.4–1.6.24 全绿。

## v1.6.26 补记：退出前 flush 输入框

- 文本框一律只在 `editingFinished` 保存（`webhook_edit` / `secret_edit` / `proxy_edit` /
  `ports_edit` / `extra_edit`）。用户敲完直接关窗口或从托盘退出，焦点不离开就退出，
  改动会丢——`_shutdown()` 在 `_save_cfg()` 之前调用两个页面的 `flush_edits()`。
- 写入逻辑统一成 `_commit_ding()` / `_commit_proxy()` / `_commit_extras()`（只写 cfg），
  正式保存函数 = commit + `config_changed.emit()`。`flush_edits()` 只调 commit：
  不发信号、不重启代理探测，否则退出时会多跑一轮网络探测。
- 新增文本框时照这个模式补：先写进 `_commit_*`，再让 `_save_*` 调它，
  最后把 commit 加进对应页面的 `flush_edits()`。

## v1.6.27 ~ v1.6.30 补记：徽章行高 / 镜像规范化 / GitHub Token / 预发布回退

- **`_git_fetch` 的 insteadOf 必须 `rstrip("/") + "/"`**（v1.6.28）：社区节点抓下来可能缺尾斜杠，
  `url.{mirror}https://github.com/` 整串拼接会产出 `gh.xxx.comhttps://github.com/...` 坏 URL。
  现在 `all_mirror_candidates` 源头统一 `normalize_mirror`（补 scheme / 尾斜杠 / 去重），
  `_git_fetch` 拼接点再兜底一次。
- **GitHub Token（v1.6.29，v1.6.36 收紧代理）**：配置顶层 `github_token`。
  `http_json(..., token="")` 只在 `u == url`（官方 URL 本体）且 `is_local_proxy(proxy)`
  为真（无代理 / localhost / 127.0.0.1 / ::1）时附带 `Authorization: Bearer`；
  镜像候选（`m.rstrip("/")+"/"+url`）与非本机代理**一律不带**，防凭证经第三方中转。
  `_scan_release`
  从 `cfg["github_token"]` 读活值 → 改设置后下一轮扫描即生效，不用重启。
  设置页输入框走 `SecretEdit`（密码模式 + 显示切换），`_commit_token` 供 `flush_edits` 兜底。
- **Token 有效性检测（v1.6.37）**：设置页 Token 行有「检测有效性」按钮 → 发
  `SettingsPage.token_check` → `_TokenCheckWorker`（QThread）→ `core.check_github_token(token, proxy)`。
  请求 `https://api.github.com/rate_limit`（**不消耗限额**），按 `resources.core.limit`
  是否 ≥1000 判定有效；401→无效、403/429→限流、限额仍是匿名档→`ignored`（多半被代理
  剥掉 Authorization 头）、第三方代理→`proxy_blocked`（不发请求）、网络异常→`network`。
  结果 dict `{"state","ok","message",...}` 回传 `_on_token_checked`，用 `tint()` 着色并
  同步 `_fg_key`（否则 `refresh_theme` 通用兜底会把结果色刷回旧键）。
  `cfg_proxy(cfg)` 是模块级代理解析，与 `Engine.resolve_proxy` 同规则，供检测线程复用。
  `http_get(..., direct=True)` 塞空 `ProxyHandler({})`，彻底忽略系统环境变量代理——
  `check_github_token` 与 `http_json` 的带 Token 官方直连候选都用它，防凭证经系统级
  第三方代理外发。`_shutdown` 统一等待补进 `_nodes_worker` / `_ding_test_worker` /
  `_token_check_worker`，避免网络请求中退出触发 QThread 销毁警告。
- **v1.6.38 生成入口与 Release JSON 结构校验**：Token 行下方内容区 = 结果标签 +
  「生成 Token →」链接按钮（`core.TOKEN_CREATE_URL` + `core.open_url()`，
  样式 `#link`，高度 28）。`http_json(..., validate=None)`：加速镜像可能把
  `{"message":"Not Found"}` 以 HTTP 200 返回，旧逻辑会当有效结果、下游再当空列表
  误报「仓库不存在」。现在 validate 不通过则 `continue` 换下一条候选，收尾对
  `err_out` 追加 `"响应格式异常"`；401/403/429 只记官方源或代理（`official or px`）
  的真实响应，镜像自身拒绝不算限流。`_scan_release` 给 latest 传
  `dict 且 tag_name 非空`、给回退列表传 `list`；回退单带 `rels_errs`：
  404 →「仓库不存在，或当前 Token 无权访问私有仓库」、空数组 →「没有任何 Release 发布」、
  畸形 →「响应格式异常」，不要笼统写成「找不到仓库」。
- **v1.6.39 官方备用 IP 直连（浏览器能开 GitHub 但 api 连不上）**：
  `http_get_official(url, proxy, timeout, headers, direct)`：先走常规 `http_get`；
  HTTPError 原样抛出（401/403/404 是真实响应，不能换 IP 重试）；连接类异常且目标为
  `https://api.github.com` 时，逐个尝试 `GITHUB_API_FALLBACK_IPS`
  （140.82.112.6/113.6/114.6/116.6，GitHub 官方美国边缘 IP，实测可提供 API 且证书有效）。
  实现：`_PinnedHTTPSConnection.connect()` 连到指定 IP，但 `wrap_socket(server_hostname=self.host)`
  保持 SNI/证书主机名为 api.github.com；`_PinnedHTTPSHandler` + 空 `ProxyHandler({})` 不读环境代理。
  成功 IP 记入 `_OFFICIAL_IP_CACHE`（TTL 600s），后续直接复用；缓存失败则作废回常规。
  仅 `official` 候选（`http_json`）与 `check_github_token` 使用；镜像候选仍走普通 `http_get`。
  **背景**：本机 `api.github.com` 默认解析 20.205.243.168 被阻断（TCP False），
  `github.com` 20.205.243.166 可通、但返回 301 不能当 API；140.82.x 返回真实 API。
- **`/releases/latest` 404 回退（v1.6.30，v1.6.39 补镜像 404）**：GitHub 对「没有任何正式版」的仓库返回 404
  （全是 prerelease 的 bot 发布流，如 MaaPetit）。`http_json` 把官方/代理 404 记进 `err_out`
  （`"HTTP 404"`）、镜像 404 记 `"MIRROR404"` 并 `break` 换下一条候选；
  `_scan_release` 只要见到任一就回退 `releases?per_page=20`（直连 api 被阻断时全靠镜像），
  先找 `not draft and not prerelease`，都没有才取最新非 draft 预发布并置 `premark = "　· 预发布版"`。
  **注意 `premark` 要拼进所有提前 return 的分支**（choose / unknown / update / latest）。
  回退也失败时按「HTTP 404（确认仓库不存在/无权）」>「MIRROR404（镜像 404 且官方不可达）」
  >「响应格式异常」>「网络不可达」区分文案。
- **配置诊断日志**：`_cfg_diag()` 只写两种真丢信号——`LOST-ON-LOAD`（磁盘有 token、
  读进 cfg 为空）、`LOST-ON-SAVE`（cfg 有 token 但 delta 是 `__au_remove__` 墓碑）。
  平时零噪音，避免把 300 行的审计日志挤满。**`load_config` 里 disk 可能是坏 JSON 的
  `None`，诊断代码不得直接 `.get()`**（v1.6.30 修过一次启动崩溃）。
- 回归：`_test/verify_au_v1629.py` 35 项（Token 头分支 / 代理与镜像 / 配置兼容 /
  404 回退 7 分支 / 设置页保存链路 / 坏配置不崩）、`verify_au_v1625`(36)、`verify_au_v1619`(53)。

## v1.6.31 补记：弹层常驻累积

- **`ThemedCombo._open()` 必须先收旧弹层**：每次展开新建 `_PopupCard`（父级是下拉自身），
  只覆盖 `self._popup` 不销毁 → 设置页反复点下拉，控件越攒越多（实测 30 次 +120）。
  正确顺序：断开旧 `picked` 信号 → `close()` → `deleteLater()` → 再建新的。
  不能复用同一个弹层：`items` / `current` 会变。
- **`contextMenuEvent` 的 `ThemedMenu` 要 `try/finally: m.deleteLater()`**：
  `exec()` 后 `if act is None: return` 会提前返回，销毁必须放在 `return` 之前且覆盖异常路径。
  三个项目同构，日常检查器早有此处理，更新器 / 音频 v1.6.31 / v1.10.7 补齐。

## v1.6.42 补记：弹层键盘关闭与对话框生命周期

- **自绘弹层必须自己处理 ESC**：`ThemedMenu`（右键菜单 / 托盘菜单）与 `_PopupCard`
  （下拉弹层）没有原生 `QMenu` 的键盘行为——`Qt.Popup` 只在鼠标外点/失焦时关闭，
  按 ESC 处于无效状态菜单/下拉会一直挂着。两者都补了 `keyPressEvent`：
  `Qt.Key_Escape → self.close()`，`exec()` 阻塞循环由 `hideEvent` 收尾（`_loop.quit()`）。
- **`ThemedDialog` 系对话框要 `WA_DeleteOnClose`**：带 parent 的 `QDialog` 在 Python
  引用消失后 C++ 对象仍挂在父窗口 children 下（`exec()` 已返回但没销毁），常驻托盘
  反复打开「绑定仓库 / 手动版本 / 保留 / 策略」等对话框会累积 widget。加
  `setAttribute(Qt.WA_DeleteOnClose, True)`；异步回调（`_on_nodes_synced` → 
  `dlg.set_nodes_info()`）已有 `try/except RuntimeError` 防护，关闭后回调不再崩。
- **`Engine._user_map(key)` / `_user_map_or_set(key)`**：`install_mode_map` /
  `preserve_map` / `manual_versions` 三个用户 map 读取统一走「`isinstance(dict)` 判定」，
  `or {}` 兜不住真值非 dict（手改损坏的 `config.user.json` 把键写成字符串会
  `AttributeError`）。写入侧 `_user_map_or_set` 遇到非 dict 直接置空 dict 修复。
- **crash.log 加 600 行绝对兜底**：60 秒同类合并只挡「同位置」刷屏，不同位置的异常
  轮流出现时每条仍完整落盘（旧版曾刷到 0.5MB）。与 `config.save.log` 的 200/300 行
  截断同一套保护模式。

## v1.6.40 补记：官方请求总时限

- **`http_get_official(..., deadline=0.0)`**：「默认地址 → 4 个官方备用 IP」整条链共享
  `deadline`（`time.time()` 绝对时刻）。每次连接前用 `_remain()` 算剩余预算，余额
  ≤0.2s 直接放弃；未配 `deadline` 时保持原有单请求超时语义。
- 第一次走默认解析地址的探测预算 `min(timeout, 4)` 秒：默认 IP 被阻断属于「连不上」
  而不是「慢」，4 秒足够把好线路和坏线路分开；失败后立刻走官方备用 IP。
  **不要把这个上限去掉**，否则每次冷启动首个请求都要白等满 10～25 秒。
- `http_json()` 的官方直连候选调用 `http_get_official` 时传入函数的 `deadline`
  （扫描总时限），并改用显式 `with` 读取响应；`HTTPError` 仍原样抛出，不触发换 IP。
- **`check_github_token()` 预算 12 秒**：`budget = max(5, min(12, int(timeout)))`，
  `deadline = time.time() + budget`，同时托底给 4s 首次探测。性能/退出要求：
  `app._shutdown` 对 `_token_check_worker` 等 15 秒，线程必须能在 12 秒左右自然结束；
  改预算时同步改 `_shutdown` 的等待值，否则退出仍可能 QThread 警告。

## v1.6.41 补记：钉钉响应不能把解析失败当成功

- `send_dingtalk_raw()` 的返回值用于「测试按钮」与定时通知的成功判定。钉钉返回
  HTTP 200 但响应体不是 JSON（网关错误页 / 空响应 / HTML）时一律返回 `False`，
  不能 `return True`——否则用户以为推送成功，实际根本没送到。
- 判定只认 `errcode == 0`。**别写 `int(data.get("errcode", -1) or -1)`**：`errcode=0`
  会被 `0 or -1` 变成 -1 误判为失败；正确做法是先 `errcode is None` 判缺失，再 `int()`。
  与日常检查器 `send_dingtalk` 的口径保持一致。

## v1.6.43 补记：日志/缓存保留 7 天清理

- **`cleanup_runtime(keep_days=7)`**（core.py，`cleanup_dlcache` 之后）：启动时
  由 `main()`（app.py，dlcache 清理线程旁）同步调一次。
- **删什么**：`crash.log.1/.2/.3` 与 `config.save.log.1/.2`（旧版可能产生的轮转，
  当前版本 600/200 行截断不再轮转，防御性保留）、`config.json.corrupt` /
  `config.user.json.corrupt` / `records.json.corrupt` 损坏副本、`logs/` 下
  `error.log` 等无截断保护的日志——全部按 mtime 超 7 天删除。
- **绝不删**：`config.json` / `config.user.json` / `records.json` / `dlcache`
  正在下载的 `.part`（它们由各自逻辑管理）。
- **`_backup_config_file` 时间+数量双重上限**：`keep_days=7` + `max_keep=400`。
  时间为主（7 天内全部保留可回滚），数量 400 只是同分钟高频写入的极端兜底。
  原 20 份数量上限是坑：保存约每 30 分钟~1 小时一份，20 份只覆盖一天不到，
  旧备份仍永久堆积。调用点无需改（新参数有默认值）。
- 细节：`_RUNTIME_KEEP_DAYS = 7` 常量；清理函数返回删除文件数（测试用）。
  备份 300 份 7 天内不误删、8 天前全清，已由验证脚本确认。
