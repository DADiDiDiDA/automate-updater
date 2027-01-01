# -*- coding: utf-8 -*-
"""
自动化更新器 —— 核心引擎（无界面依赖，可被 GUI 或命令行复用）

能力：
  * 多根目录扫描：可添加任意多个「检查文件夹」，每个可单独排除其内部子文件夹
  * git 仓库：fetch + 比较落后提交数，收集提交日志作为更新日志，ff-only 合并
  * Release 程序：查 GitHub 最新发布、读取 release notes，下载解压后「净化覆盖」
  * 净化覆盖：保留用户数据目录（config / User / data ...），其余旧文件全部删除再解压新版
  * 网络自适应：本地代理探测 → 直连 → GitHub 镜像加速站竞速
  * 任何覆盖前自动备份，可回滚；绝不改动你原有的文件夹名称
"""

from __future__ import annotations

import base64
import copy
from concurrent.futures import ThreadPoolExecutor, as_completed
import errno
import glob
import hashlib
import hmac
import http.client
import json
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field

APP_NAME = "自动化更新器"          # 显示名称（窗口标题 / 托盘 / 关于）
APP_ID = "AutomateUpdater"        # 内部标识：配置回退目录、单实例名、AppUserModelID
APP_VERSION = "1.6.64"

# 子进程（git / tar / tasklist / powershell）都是控制台程序，必须禁止弹窗
CREATE_NO_WINDOW = 0x08000000
SILENT = {"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}

# 常见用户数据目录关键词（默认保留名单，可在设置里改）。
# v1.6.10 起按「文件夹名包含关键词」匹配，不区分大小写，所以写词根即可覆盖各种变体：
# config 已经能保住 configs / MyConfigs，save 已经能保住 saves，不必再列重复变体。
# v1.6.14：settings 改成词根 setting，既保住 setting 也保住 settings。
DEFAULT_PRESERVE = ["User", "config", "save", "profiles", "setting"]

# 设置页里做成「一键开关」的常见保留项（默认全部开启）
# v1.6.10：移除 data / logs / 3rdparty（模糊匹配下太宽泛），加入 settings
# v1.6.11：saves 改成词根 save；v1.6.14：settings 改成词根 setting
COMMON_PRESERVE = [
    ("User", "User"),
    ("config", "config"),
    ("save", "save"),
    ("profiles", "profiles"),
    ("setting", "setting"),
]

# v1.6.9 及更早的默认保留名单，用于一次性配置迁移（见 _normalize）
LEGACY_DEFAULT_PRESERVE = {"user", "config", "configs", "data", "saves", "save",
                           "logs", "profiles", "3rdparty"}

# v1.6.10 的默认保留名单，用于 v4 → v5 一次性迁移（删掉被词根覆盖的 configs / saves）
V4_DEFAULT_PRESERVE = {"user", "config", "configs", "saves", "save",
                       "profiles", "settings"}

# v1.6.11 ~ v1.6.13 的默认保留名单，用于 v5 → v6 一次性迁移（settings → setting）
V5_DEFAULT_PRESERVE = {"user", "config", "save", "profiles", "settings"}

# 检查调度（v1.6.14）：可配置并发 + 错峰启动 + 失败重试
SCAN_WORKERS_DEFAULT = 3
SCAN_WORKERS_MIN = 1
SCAN_WORKERS_MAX = 6
SCAN_SUBMIT_STAGGER = 0.35        # 相邻两个检查之间错开启动的秒数
SCAN_RETRY_DELAYS = (2.0, 4.0)    # 失败后递增等待； tuple 长度=重试次数

# 更新时的文件替换策略（全局默认 + 单程序可覆盖）。
#   clean       删除后覆盖：删掉保留名单以外的旧文件，再解压新版（默认）
#   overwrite   直接覆盖：保留全部旧文件，只用新版同名文件替换
#   wipe        先清空再解压：整个程序目录先清空（连配置/存档也不留），再解压新版
#   incremental 仅增量覆盖：只写入本地没有或比本地新的文件，从不删除任何东西
INSTALL_MODES = ("clean", "overwrite", "wipe", "incremental")
DEFAULT_INSTALL_MODE = "clean"
INSTALL_MODE_LABELS = {
    "clean": "删除后覆盖",
    "overwrite": "直接覆盖",
    "wipe": "先清空再解压",
    "incremental": "仅增量覆盖",
}
INSTALL_MODE_HINTS = {
    "clean": "删掉保留名单以外的旧文件，再解压新版（默认，推荐）",
    "overwrite": "保留全部旧文件，只用新版同名文件替换",
    "wipe": "先清空整个程序目录（连配置/存档也不留）再解压，慎用",
    "incremental": "只写入比本地新的文件，从不删除任何东西",
}
# 程序行上的策略徽章用短标签：完整名字（「删除后覆盖」）会把标题行挤窄
INSTALL_MODE_SHORT = {
    "clean": "覆盖",
    "overwrite": "只替换",
    "wipe": "清空",
    "incremental": "增量",
}

# 旧文件删除方式（v1.6.59）：更新时「清理旧文件」这一步怎么删。
#   purge    彻底删除：直接删除，不进回收站（默认，与 v1.6.58 及之前行为一致）
#   recycle  移至回收站：走 Windows Shell API（SHFileOperationW + FOF_ALLOWUNDO），
#            删掉的旧文件可在回收站找回。仅作用于「清理旧文件」这一步——下载
#            缓存 .part、解压临时目录、备份轮转等内部清理始终彻底删除。
# 注意：回收站放不下的超大文件会报错（不会静默改回彻底删除），此时换用
# purge 策略或清空回收站后重试。
DELETE_POLICIES = ("purge", "recycle")
DEFAULT_DELETE_POLICY = "purge"
DELETE_POLICY_LABELS = {
    "purge": "彻底删除",
    "recycle": "移至回收站",
}
DELETE_POLICY_HINTS = {
    "purge": "旧文件直接删除，不进回收站（默认，最省空间）",
    "recycle": "删掉的旧文件进系统回收站，误删可从回收站找回；大文件删除会慢一些",
}

DEFAULT_MIRRORS = [
    "https://gh-proxy.com/",
    "https://ghfast.top/",
    "https://ghproxy.net/",
    "https://github.moeyy.xyz/",
    "https://ghproxy.cc/",
    "https://gh.llkk.cc/",
    "https://gh-proxy.net/",
    "https://hub.whtrys.space/",
    "https://gitproxy.click/",
    "https://gh.api.99988866.xyz/",
]
DEFAULT_PROXY_PORTS = [7890, 7891, 1080, 10809, 10808, 8080, 2080, 33210, 7897, 10801]

# 社区维护的 GitHub 加速节点列表（hubporg/ghproxy-next），每天自动同步一次
NODES_URL = ("https://raw.githubusercontent.com/hubporg/ghproxy-next/"
             "main/components/nodes.ts")
# 设置页「生成 Token」一键跳转的 GitHub 页面
TOKEN_CREATE_URL = "https://github.com/settings/tokens"
# api.github.com 的官方备用 IP：有些网络只阻断 api.github.com 默认解析到的 IP
# （例如 20.205.243.168），但 GitHub 自己的美国边缘节点仍能正常提供 API 且证书有效。
# 仅当正常直连失败时才逐个尝试；连接仍用 SNI=api.github.com 并按主机名校验证书。
GITHUB_API_FALLBACK_IPS = ("140.82.112.6", "140.82.113.6", "140.82.114.6", "140.82.116.6")
# 下载策略：不看速度，只看「有没有数据进来」。连续 STALL_TIMEOUT 秒一个字节都没有，
# 就认为这条连接已经死了，关掉并从 .part 断点续传；同一条线路先自己重试，
# 连续 DOWNLOAD_ATTEMPTS 次都续不上才换下一个加速地址。
STALL_TIMEOUT = 20                 # 无数据多少秒算断流（秒）
DOWNLOAD_ATTEMPTS = 3              # 同一条线路最多尝试次数（每次都从断点续传）
DOWNLOAD_CHUNK = 128 * 1024        # 单次读取块大小（越小越不容易被慢速误判断流）

# 程序 → GitHub 仓库的预置映射（按文件夹名匹配，跨根目录通用）
BUILTIN_PROGRAMS = [
    {"name": "M9A", "match": "M9A", "repo": "MAA1999/M9A",
     "asset_regex": r"M9A-win-x86_64-.*\.zip$", "anchor": "interface.json",
     "version": {"type": "json", "file": "interface.json", "key": "version"}},
    {"name": "MaaEnd", "match": "MaaEnd", "repo": "MaaEnd/MaaEnd",
     "asset_regex": r"MaaEnd-win-x86_64-.*\.zip$", "anchor": "interface.json",
     "version": {"type": "json", "file": "interface.json", "key": "version"}},
    {"name": "Maa_bbb", "match": "Maa_bbb", "repo": "miaojiuqing/Maa_bbb",
     "asset_regex": r"Maa_bbb-win-x86_64-.*\.zip$", "anchor": "interface.json",
     "version": {"type": "json", "file": "interface.json", "key": "version"}},
    {"name": "MAA", "match": "MAA", "repo": "MaaAssistantArknights/MaaAssistantArknights",
     "asset_regex": r"MAA-v.*-win-x64\.zip$", "anchor": "MAA.exe",
     "version": {"type": "exe", "file": "MAA.exe"}},
    {"name": "BetterGI", "match": "BetterGI", "repo": "babalae/better-genshin-impact",
     "asset_regex": r"BetterGI_v.*\.(7z|zip)$", "anchor": "BetterGI.exe",
     "version": {"type": "exe", "file": "BetterGI.exe"}},
    {"name": "March7thAssistant", "match": "March7thAssistant", "repo": "moesnow/March7thAssistant",
     "asset_regex": r"March7thAssistant_full\.7z$", "anchor": "March7th Assistant.exe",
     "version": {"type": "regex", "file": "assets/config/version.txt", "regex": r"[0-9]+(?:\.[0-9]+)+"}},
    {"name": "OneDragon ScriptChainer", "match": "OneDragon ScriptChainer",
     "repo": "OneDragon-Anything/OneDragon-ScriptChainer",
     "asset_regex": r"OneDragon-ScriptChainer-v.*\.zip$", "anchor": "OneDragon ScriptChainer.exe",
     "version": {"type": "record"}},
    {"name": "BetterPetitPlanet", "match": "BetterPetitPlanet", "repo": "Sonder9999/better-petit-planet",
     "asset_regex": r"BetterPetitPlanet-v.*-win-x64\.zip$", "anchor": "BetterPetitPlanet.exe",
     "version": {"type": "exe", "file": "BetterPetitPlanet.exe", "subdir": "app"}},
]

# 嗅探仓库时应当忽略的常见无关链接
_REPO_NOISE = re.compile(r"(MaaFramework|MaaAssistantArknights/MaaFramework|shields\.io|/tree/|/blob/|"
                         r"github\.com/features|github\.com/about|nodejs|python)", re.I)


# ==================================================================== 配置

_CFG_DIR_LOCK = threading.RLock()
_CFG_DIR_CACHE: dict = {}


def _probe_writable(path: str) -> bool:
    """试写一个探测文件判断目录可写。

    探测文件名带 pid + 线程号：config_dir 会被 UI 线程和多个扫描线程同时调用，
    共用 `.write_test` 时后一个线程可能正好删掉前一个刚写的文件，`os.remove`
    抛 FileNotFoundError 被当成「不可写」而退回下一个候选目录。
    """
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".write_test.%d.%d" % (os.getpid(), threading.get_ident()))
        with open(probe, "w") as f:
            f.write("1")
        try:
            os.remove(probe)
        except OSError:
            pass
        return True
    except Exception:
        return False


def config_dir() -> str:
    """配置/缓存目录：程序所在目录可写就用旁边，否则用 %APPDATA%。

    结果按进程缓存（键为程序所在目录）：records.json / config.json 的原子写依赖
    「临时文件与目标同目录同磁盘」的 os.replace，路径一旦在中途从 exe 目录切到
    %APPDATA%（或反过来）就直接抛 WinError 17「系统无法将文件移到不同的磁盘驱动器」，
    并可能把配置拆到两个盘各写一份（crash.log 里曾记录 5 次）。缓存后一个进程生命周期
    内路径固定；缓存目录若被手删，写入处的 os.makedirs(exist_ok=True) 会重建。
    """
    base = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
    # 打包时 sys.executable 是 exe 本身，取它所在目录（onedir 下即 exe 目录，不是 _internal）
    with _CFG_DIR_LOCK:
        cached = _CFG_DIR_CACHE.get(base)
        if cached:
            return cached
        appdata = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "AutomateUpdater")
        for cand in (base, appdata):
            if _probe_writable(cand):
                _CFG_DIR_CACHE[base] = cand
                return cand
        fallback = os.path.expanduser("~")
        _CFG_DIR_CACHE[base] = fallback
        return fallback


def config_path() -> str:
    return os.path.join(config_dir(), "config.json")


_DL_RECENT_WRITE_SEC = 600      # 「刚写入」宽限期：总量超限也不清这 10 分钟内写过的文件


def cleanup_dlcache(keep_days: int = 7, max_bytes: int = 2 * 1024 ** 3) -> int:
    """清理下载缓存（dlcache）：返回释放的字节数。

    `.part` 断点和整包只在成功更新后才会被删；解压失败、锚点不符、备份失败、
    用户取消这些分支都直接 return，压缩包（几百 MB 到 GB）就一直留着。
    启动时按「超过保留期」+「总量超上限」两条规则清理；正在下载时不会调用。
    """
    cache = os.path.join(config_dir(), "dlcache")
    if not os.path.isdir(cache):
        return 0
    now = time.time()
    files = []
    try:
        for n in os.listdir(cache):
            p = os.path.join(cache, n)
            try:
                if os.path.isfile(p):
                    st = os.stat(p)
                    files.append((p, st.st_size, st.st_mtime))
            except OSError:
                continue
    except OSError:
        return 0
    freed = 0
    total = sum(f[1] for f in files)
    # `.part` 是正在续传（或上次取消/断网留下的）断点：这里绝不能删，否则每次
    # 启动都从头重下。只有下载流程里的校验失败/成功安装才会删它。
    # 总量超限分支也留时间宽限：刚写过的文件（任务可能还没真正结束、或启动清理
    # 线程与下载线程交错）不能因为总量刚好超标就被顺手清掉。
    for p, size, mtime in sorted(files, key=lambda f: f[2]):
        if p.lower().endswith(".part"):
            continue
        expired = keep_days > 0 and (now - mtime) > keep_days * 86400
        over = total > max_bytes and (now - mtime) > _DL_RECENT_WRITE_SEC
        if not expired and not over:
            continue
        try:
            os.remove(p)
            freed += size
            total -= size
        except OSError:
            continue
    return freed


CRASH_LOG_MAX_BYTES = 512 * 1024   # crash.log 体积上限；超过即按 .1–.3 轮转
CRASH_LOG_KEEP = 3


def rotate_crash_log(path: str, max_bytes: int = CRASH_LOG_MAX_BYTES,
                     keep: int = CRASH_LOG_KEEP) -> bool:
    """crash.log 超过 max_bytes 时轮转为 .1–.N（旧档依次后移，超出 keep 的丢弃）。

    行数截断（600 行）防的是高频短异常，但单条堆栈很长或异常各位置轮换时
    体积仍可能持续增长；大小轮转与 cleanup_runtime() 的按天清理配合：
    轮转只搬同目录文件（os.replace 同盘原子），任何一步失败都不抛异常。
    返回是否发生了轮转。
    """
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < max_bytes:
            return False
    except OSError:
        return False
    try:
        for i in range(int(keep), 0, -1):
            src = f"{path}.{i - 1}" if i > 1 else path
            dst = f"{path}.{i}"
            if i == int(keep):
                try:
                    if os.path.exists(dst):
                        os.remove(dst)
                except OSError:
                    pass
            if os.path.exists(src):
                try:
                    os.replace(src, dst)
                except OSError:
                    pass
        return True
    except Exception:
        return False


_RUNTIME_KEEP_DAYS = 7      # 运行期日志/残留文件统一保留 7 天


def cleanup_runtime(keep_days: int = _RUNTIME_KEEP_DAYS) -> int:
    """清理运行期累积的日志与残留文件，返回清理的文件数。

    crash.log / config.save.log 已有行数截断，但轮转与截断都不改时间维度：
    `.corrupt` 损坏副本、logs/error.log、陈旧备份等文件长期运行会永久堆积。
    这里把「超过 keep_days 天没再写过」的日志/残留下游文件一并清掉。
    """
    removed = 0
    now = time.time()
    cutoff = now - keep_days * 86400
    base = config_dir()

    # 1) 配置目录里的日志轮转 / 损坏副本
    for n in ("crash.log.1", "crash.log.2", "crash.log.3",
              "config.save.log.1", "config.save.log.2",
              "config.user.json.corrupt", "config.json.corrupt"):
        p = os.path.join(base, n)
        try:
            if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                os.remove(p)
                removed += 1
        except OSError:
            pass

    # 2) logs/ 目录（error.log 等，无截断保护，按时间清）
    logs_dir = os.path.join(base, "logs")
    try:
        for f in os.listdir(logs_dir):
            p = os.path.join(logs_dir, f)
            try:
                if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                    os.remove(p)
                    removed += 1
            except OSError:
                pass
    except OSError:
        pass

    # 3) ancestors 记录（records.json.corrupt 等备份）
    for n in ("records.json.corrupt",):
        p = os.path.join(base, n)
        try:
            if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                os.remove(p)
                removed += 1
        except OSError:
            pass
    return removed


def default_config() -> dict:
    return {
        "version": 6,
        "roots": [{"path": "D:\\Automate", "exclude": ["My-maawork", "Cache", "_updater", "_backup"],
                   "depth": 4, "enabled": True}],
        "preserve": list(DEFAULT_PRESERVE),
        "preserve_map": {},                    # 程序名(小写) → {"custom": True, "list": [...]}
        "install_mode_map": {},                # 程序名(小写) → clean/overwrite/wipe/incremental（缺省跟随全局）
        "delete_policy_map": {},               # 程序名(小写) → purge/recycle（缺省跟随全局）
        "proxy_ports": list(DEFAULT_PROXY_PORTS),
        "proxy": {"mode": "auto", "url": ""},   # auto 自动探测 | manual 手动指定 | off 不用
        # GitHub Personal Access Token：填了之后 API 限额从匿名 60 次/小时提到 5000 次/小时，
        # 只发给 api.github.com 本体（直连 / 本地代理），绝不下发给第三方镜像，防止 token 泄漏
        "github_token": "",
        "manual_versions": {},                  # 程序名(小写) → 手动标记的本地版本
        "mirrors": {
            "enabled": True,                 # 默认开启镜像加速
            "list": list(DEFAULT_MIRRORS),
            "seeded": len(DEFAULT_MIRRORS),  # 已注入的内置镜像数量（用于版本升级时自动补充新增项）
            "daily_check": True,             # 每天自动测速一次
            "last_check": "",
            "chosen": "",
            "ranking": [],                  # 当天测速结果 [[毫秒, 地址]]，毫秒 -1 = 未响应
            "ranking_sig": "",              # 测速时候选集合的指纹，候选变了就重测
            "auto_nodes": True,              # 每天自动抓取社区加速节点
            "nodes_url": NODES_URL,
            "nodes": [],                    # 自动抓取到的加速地址
            "nodes_fetched": "",             # 上次成功同步时间
            "nodes_attempt": "",             # 上次尝试日期（失败也记，避免每次扫描重试拖慢）
            "nodes_error": "",
            "probe_before": True,            # 下载前确保测速结果可用
            # 每天一次的准备工作：内置加速地址测速 → 拉取社区节点 → 全量测速 → 检查更新。
            # 只用日期做闸门，当天做过就不再重复，避免每次开程序都把网络跑一遍。
            "daily": {},
        },
        # install_mode：全局默认策略，见 INSTALL_MODES（默认 clean=删除后覆盖）
        # delete_policy：更新时旧文件的删除方式，见 DELETE_POLICIES（默认 purge=彻底删除）
        # retry_on_locked：目标文件被其它进程占用时自动暂停并重试，而不是直接判失败
        # scan_workers：同时联网检查的程序数（默认 3，逐个错峰启动，1 = 严格排队）
        "update": {"timeout_min": 10, "install_mode": DEFAULT_INSTALL_MODE,
                   "delete_policy": DEFAULT_DELETE_POLICY,
                   "retry_on_locked": True, "retry_wait_min": 5,
                   "scan_workers": SCAN_WORKERS_DEFAULT,
                   "prerelease": False},          # 是否把 GitHub 预发布版纳入更新候选
        "background": {
            "close_to_tray": True,           # 关闭窗口时最小化到托盘
            "run_at_startup": False,         # 开机自启（后台静默）
            "check_enabled": True,           # 常驻时按间隔自动检查更新（只管后台定时器，不影响启动首次检查）
            "interval_min": 60,              # 后台检查间隔（分钟），v1.6.10 重新启用
            "auto_mode": "off",              # off 只通知 | silent 静默更新 | notify 静默更新后提示
            "notify_methods": ["tray"],      # tray 系统通知 | dingtalk 钉钉 | window 弹出主界面
            "daily_check_time": "",          # 每日固定时刻检查（HH:MM，空=不启用）
            "last_daily_check": "",          # 上次每日定时检查的日期（当天只查一次）
        },
        "backup": {"enabled": True, "keep": 2},
        "dingtalk": {"enabled": False, "webhook": "", "secret": ""},
        "ui": {"theme": "auto", "preset": "acrylic", "blur": True,
               "sort": "name", "prior": "update"},   # sort=基础排序, prior=特殊优先规则
        "programs": [],
        "last_scan": "",
    }


def _normalize(cfg: dict) -> dict:
    """兼容旧版配置：mirrors 曾是纯数组，update 段可能缺失。"""
    m = cfg.get("mirrors")
    base = default_config()["mirrors"]
    if isinstance(m, list):
        base.update({"list": [x for x in m if isinstance(x, str) and x], "seeded": 0})
        cfg["mirrors"] = base
    elif isinstance(m, dict):
        base.update({k: v for k, v in m.items() if k in base})
        if not isinstance(base.get("list"), list):
            base["list"] = list(DEFAULT_MIRRORS)
        cfg["mirrors"] = base
    else:
        cfg["mirrors"] = base
    # 版本升级后自动补充新增的内置镜像（删掉的旧镜像不会被加回来）
    mm = cfg["mirrors"]
    for key in ("nodes", "ranking"):
        if not isinstance(mm.get(key), list):
            mm[key] = []
    for key in ("auto_nodes", "probe_before"):
        if not isinstance(mm.get(key), bool):
            mm[key] = True
    if not isinstance(mm.get("daily"), dict):
        mm["daily"] = {}
    if not str(mm.get("nodes_url") or "").strip():
        mm["nodes_url"] = NODES_URL
    try:
        seeded = int(mm.get("seeded") or 0)
    except Exception:
        seeded = 0
    if seeded < len(DEFAULT_MIRRORS):
        have = {x.rstrip("/") for x in mm["list"] if isinstance(x, str)}
        for url in DEFAULT_MIRRORS[seeded:]:
            if url.rstrip("/") not in have:
                mm["list"].append(url)
        mm["seeded"] = len(DEFAULT_MIRRORS)
    if not isinstance(cfg.get("update"), dict):
        cfg["update"] = {}
    u = cfg["update"]
    u.setdefault("timeout_min", 10)
    u.setdefault("install_mode", DEFAULT_INSTALL_MODE)
    u.setdefault("retry_on_locked", True)
    u.setdefault("retry_wait_min", 5)
    if u.get("install_mode") not in INSTALL_MODES:
        u["install_mode"] = DEFAULT_INSTALL_MODE
    # 全局删除方式（v1.6.59）：非法值回落默认
    u.setdefault("delete_policy", DEFAULT_DELETE_POLICY)
    if u.get("delete_policy") not in DELETE_POLICIES:
        u["delete_policy"] = DEFAULT_DELETE_POLICY
    # 单程序安装策略：只保留合法键值，键统一小写，非法值直接丢弃（跟随全局）
    mm = cfg.get("install_mode_map")
    if not isinstance(mm, dict):
        cfg["install_mode_map"] = {}
    else:
        clean_mm = {}
        for k, v in mm.items():
            key = str(k).strip().lower()
            if key and v in INSTALL_MODES:
                clean_mm[key] = v
        cfg["install_mode_map"] = clean_mm
    # 单程序删除方式：同 install_mode_map 清洗规则
    dm = cfg.get("delete_policy_map")
    if not isinstance(dm, dict):
        cfg["delete_policy_map"] = {}
    else:
        clean_dm = {}
        for k, v in dm.items():
            key = str(k).strip().lower()
            if key and v in DELETE_POLICIES:
                clean_dm[key] = v
        cfg["delete_policy_map"] = clean_dm
    try:
        u["timeout_min"] = max(1, int(u.get("timeout_min") or 10))
    except Exception:
        u["timeout_min"] = 10
    u["retry_on_locked"] = bool(u.get("retry_on_locked", True))
    try:
        u["retry_wait_min"] = max(1, min(60, int(u.get("retry_wait_min") or 5)))
    except Exception:
        u["retry_wait_min"] = 5
    try:
        u["scan_workers"] = max(SCAN_WORKERS_MIN, min(
            SCAN_WORKERS_MAX, int(u.get("scan_workers") or SCAN_WORKERS_DEFAULT)))
    except Exception:
        u["scan_workers"] = SCAN_WORKERS_DEFAULT
    # v1.6.57：预发布版本通道（默认关闭，保持只跟正式版；打开后连 pre-release 一起检查）
    u["prerelease"] = bool(u.get("prerelease", False))
    # v1.6.10：默认保留名单改了（删 data/logs/3rdparty、加 settings），并且改成
    # 关键词匹配。老配置里存着完整旧名单，不迁移的话这三个会跑到「其他关键词」
    # 输入框里、settings 反而不会出现。只替换旧默认值，用户自己填的关键词原样保留。
    try:
        cver = int(cfg.get("version") or 0)
    except Exception:
        cver = 0
    if cver < 4 and isinstance(cfg.get("preserve"), list):
        cur = [str(x).strip() for x in cfg["preserve"] if str(x).strip()]
        custom = [x for x in cur if x.lower() not in LEGACY_DEFAULT_PRESERVE]
        taken = {x.lower() for x in custom}
        cfg["preserve"] = [x for x in DEFAULT_PRESERVE
                           if x.lower() not in taken] + custom
    # v1.6.11：删掉 configs / saves 这两个被词根完全覆盖的旧默认项，只留 config / save。
    # 同样只替换默认值，用户自己填的关键词原样保留；不迁移的话它们会掉进「其他关键词」
    # 输入框里，看起来像还有两个默认项没删干净。
    if cver < 5 and isinstance(cfg.get("preserve"), list):
        cur = [str(x).strip() for x in cfg["preserve"] if str(x).strip()]
        custom = [x for x in cur if x.lower() not in V4_DEFAULT_PRESERVE]
        taken = {x.lower() for x in custom}
        cfg["preserve"] = [x for x in DEFAULT_PRESERVE
                           if x.lower() not in taken] + custom
    # v1.6.14：settings 改成词根 setting。老配置里的「settings」不迁移的话，
    # 卡片不会亮、程序目录里叫 setting 的文件夹也不会被保留。只换旧默认值本身，
    # 用户自己填的其他关键词原样保留；同时出现的 setting 去重。
    if cver < 6 and isinstance(cfg.get("preserve"), list):
        cur = [str(x).strip() for x in cfg["preserve"] if str(x).strip()]
        seen, fixed = set(), []
        for x in cur:
            v = "setting" if x.lower() == "settings" else x
            if v.lower() not in seen:
                seen.add(v.lower())
                fixed.append(v)
        cfg["preserve"] = fixed
    cfg["version"] = max(6, cver)
    if not isinstance(cfg.get("preserve"), list):
        cfg["preserve"] = list(DEFAULT_PRESERVE)
    seen, cleaned = set(), []
    for name in cfg["preserve"]:
        name = str(name).strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            cleaned.append(name)
    cfg["preserve"] = cleaned
    # 单个程序的独立保留列表
    pm = cfg.get("preserve_map")
    clean_pm = {}
    if isinstance(pm, dict):
        for k, v in pm.items():
            key = str(k or "").lower()
            if not key:
                continue
            if isinstance(v, dict):
                lst = [str(x) for x in (v.get("list") or []) if str(x).strip()]
                clean_pm[key] = {"custom": bool(v.get("custom", True)), "list": lst}
            elif isinstance(v, list):
                clean_pm[key] = {"custom": True, "list": [str(x) for x in v if str(x).strip()]}
    cfg["preserve_map"] = clean_pm
    pc = cfg.get("proxy")
    base_pc = default_config()["proxy"]
    if isinstance(pc, dict):
        base_pc.update({k: v for k, v in pc.items() if k in base_pc})
    cfg["proxy"] = base_pc
    if base_pc.get("mode") not in ("auto", "manual", "off"):
        base_pc["mode"] = "auto"
    base_pc["url"] = str(base_pc.get("url") or "").strip()
    # 自动探测端口表：界面可编辑，手改配置里混进字符串/超范围端口也不能让探测崩掉。
    # 空列表是合法值（等于自动模式下不探测任何端口）。
    raw_ports = cfg.get("proxy_ports")
    if not isinstance(raw_ports, list):
        raw_ports = list(DEFAULT_PROXY_PORTS)
    ports, seen_ports = [], set()
    for p in raw_ports:
        try:
            n = int(p)
        except (TypeError, ValueError):
            continue
        if 1 <= n <= 65535 and n not in seen_ports:
            seen_ports.add(n)
            ports.append(n)
    cfg["proxy_ports"] = ports
    if not isinstance(cfg.get("manual_versions"), dict):
        cfg["manual_versions"] = {}
    else:
        cfg["manual_versions"] = {str(k).lower(): str(v) for k, v in cfg["manual_versions"].items()
                                  if str(v).strip()}
    if not isinstance(cfg.get("background"), dict):
        cfg["background"] = default_config()["background"]
    else:
        bg = default_config()["background"]
        bg.update({k: v for k, v in cfg["background"].items() if k in bg})
        cfg["background"] = bg
    try:
        cfg["background"]["interval_min"] = max(5, min(1440, int(
            cfg["background"].get("interval_min") or 60)))
    except Exception:
        cfg["background"]["interval_min"] = 60
    if cfg["background"].get("auto_mode") not in ("off", "silent", "notify"):
        cfg["background"]["auto_mode"] = "off"
    if not isinstance(cfg["background"].get("notify_methods"), list):
        cfg["background"]["notify_methods"] = ["tray"]
    # v1.6.56：每日固定时刻检查（HH:MM，空=关闭）+ 当天只查一次的日期闸门
    cfg["background"]["daily_check_time"] = norm_hhmm(
        cfg["background"].get("daily_check_time"))
    ldc = cfg["background"].get("last_daily_check")
    cfg["background"]["last_daily_check"] = str(ldc).strip() if isinstance(ldc, str) else ""

    # 界面设置：补齐字段 + 二级排序的旧值迁移
    base_ui = default_config()["ui"]
    if not isinstance(cfg.get("ui"), dict):
        cfg["ui"] = base_ui
    else:
        merged = dict(base_ui)
        merged.update({k: v for k, v in cfg["ui"].items()
                       if k in base_ui or k in ("geometry", "settings_tab")})
        cfg["ui"] = merged
    # 旧版 ui.sort 是「单一排序」（update/git/release 其实是优先规则）
    s = cfg["ui"].get("sort")
    if s in ("update", "git", "release"):
        cfg["ui"]["prior"] = s
        cfg["ui"]["sort"] = "name"
    elif s not in ("name", "name_desc", "size_desc", "size_asc", "recent", "old",
                   "updated_desc", "updated_asc"):
        cfg["ui"]["sort"] = "name"
    if cfg["ui"].get("prior") not in ("update", "none", "git", "release"):
        cfg["ui"]["prior"] = "update"
    # 规范化检查目录路径（避免 D://Automate 这类写法导致显示与去重异常）
    # 排除项一并归一化：正斜杠、尾斜杠、绝对路径、重复项都在这里收敛，
    # 否则「写了 A/B 却匹配不上」会让用户以为排除功能没生效。
    clean_roots = []
    for r in cfg.get("roots") or []:
        if not isinstance(r, dict):
            continue
        base = str(r.get("path") or "").strip()
        if not base:
            continue
        try:
            base = os.path.normpath(base)
        except Exception:
            pass
        raw = r.get("exclude")
        entries, seen = [], set()
        for e in (raw if isinstance(raw, list) else []):
            v = normalize_exclude(e, base)
            # 隐藏目录（.git 等）本来就从不扫描，写进排除表只会让校验提示
            # 「没匹配到文件夹」。老配置里的这一项统一清掉，行为不变。
            if not v or v == ".git" or v.endswith("\\.git") or v in seen:
                continue
            seen.add(v)
            entries.append(str(e).strip())
        try:
            depth = int(r.get("depth") or 4)
        except Exception:
            depth = 4
        clean = {"path": base, "exclude": entries,
                 "depth": max(1, min(8, depth)),
                 "enabled": bool(r.get("enabled", True))}
        # 保留未来可能新增的字段，别让一次归一化把它们抹掉
        for k, v in r.items():
            if k not in clean:
                clean[k] = v
        clean_roots.append(clean)
    cfg["roots"] = clean_roots
    # 最后一道类型守卫：上面是逐分组迁移，手改坏 JSON 把对象写成标量
    # （如 "dingtalk": "oops"、"backup": 42）时，没覆盖到的键会让设置页 .get() 崩。
    # 只按默认值的类型纠正，合法用户值一律不动。
    base = default_config()
    for k, defv in base.items():
        if k == "version" or k not in cfg:
            continue
        cur = cfg[k]
        if isinstance(defv, dict) and not isinstance(cur, dict):
            cfg[k] = copy.deepcopy(defv)
        elif isinstance(defv, list) and not isinstance(cur, list):
            cfg[k] = copy.deepcopy(defv)
        elif isinstance(defv, bool) and not isinstance(cur, bool):
            cfg[k] = bool(cur) if isinstance(cur, (int, str)) else defv
        elif isinstance(defv, str) and not isinstance(cur, str):
            cfg[k] = defv
    return cfg


def mirror_list(cfg: dict) -> list:
    """返回当前生效的镜像列表（尊重总开关）。"""
    m = cfg.get("mirrors") or {}
    if isinstance(m, list):
        return [x for x in m if x]
    if not m.get("enabled", True):
        return []
    out = [x for x in (m.get("list") or []) if isinstance(x, str) and x.strip()]
    return out


def normalize_mirror(url: str) -> str:
    """把用户输入的代理地址整理成「https://主机/路径/」；不像网址就返回空串。

    下载时按「镜像 + 原始地址」拼接，所以允许带路径前缀（如 https://x.com/gh/）。
    """
    u = str(url or "").strip().replace(" ", "")
    if not u:
        return ""
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    m = re.match(r"^(https?)://([^/]+)(/.*)?$", u, re.I)
    if not m:
        return ""
    scheme, host, path = m.group(1).lower(), m.group(2), m.group(3) or "/"
    if "." not in host and ":" not in host:
        return ""
    if re.fullmatch(r"(www\.)?github\.com", host, re.I):
        return ""                       # 官方地址不是镜像，加了只会绕圈
    if not path.endswith("/"):
        path += "/"
    return f"{scheme}://{host}{path}"


def add_mirror(cfg: dict, url: str) -> str:
    """把一个代理地址加进候选列表；已存在就返回原样，非法输入返回空串。"""
    u = normalize_mirror(url)
    if not u:
        return ""
    m = cfg.setdefault("mirrors", {})
    lst = [x for x in (m.get("list") or []) if isinstance(x, str)]
    if u.rstrip("/") not in {x.rstrip("/") for x in lst}:
        lst.append(u)
    m["list"] = lst
    return u


def remove_mirror(cfg: dict, url: str) -> bool:
    """从候选列表删掉一个地址（内置的也可以删，下次升级不会自动补回）。"""
    m = cfg.setdefault("mirrors", {})
    lst = [x for x in (m.get("list") or []) if isinstance(x, str)]
    key = (normalize_mirror(url) or str(url or "").strip()).rstrip("/")
    left = [x for x in lst if x.rstrip("/") != key]
    if len(left) == len(lst):
        return False
    m["list"] = left
    # 删掉的地址不希望被「升级补充内置镜像」的逻辑加回来
    m["seeded"] = len(DEFAULT_MIRRORS)
    if str(m.get("chosen") or "").rstrip("/") == key:
        m["chosen"] = ""
        m["last_check"] = ""
    return True


def set_mirrors(cfg: dict, urls) -> list:
    """整体替换候选列表（设置页对话框保存时用），返回清洗后的列表。"""
    out, seen = [], set()
    for u in urls or []:
        n = normalize_mirror(u)
        if n and n.rstrip("/") not in seen:
            seen.add(n.rstrip("/"))
            out.append(n)
    m = cfg.setdefault("mirrors", {})
    m["list"] = out
    m["seeded"] = len(DEFAULT_MIRRORS)
    if (m.get("chosen") or "").rstrip("/") not in {x.rstrip("/") for x in out}:
        m["chosen"] = ""
        m["last_check"] = ""
    return out


def reset_mirrors(cfg: dict) -> list:
    """恢复成内置镜像列表。"""
    m = cfg.setdefault("mirrors", {})
    m["list"] = list(DEFAULT_MIRRORS)
    m["seeded"] = len(DEFAULT_MIRRORS)
    m["chosen"] = ""
    m["last_check"] = ""
    m["ranking"] = []
    m["ranking_sig"] = ""
    return m["list"]


# ---------------------------------------------------------------- 社区节点
def parse_nodes_ts(text: str) -> list[str]:
    """解析 ghproxy-next 的 PROXY_NODES，把 value 里的域名整理成镜像地址。

    文件格式形如 ``{ label: "contribute", value: "gh.dpik.top" }``。
    中文域名要转 punycode，否则 urllib 发请求时会抛 IDNA 编码错误。
    """
    m = re.search(r"PROXY_NODES[^=]*=\s*\[(.*?)\]", text or "", re.S)
    body = m.group(1) if m else (text or "")
    out, seen = [], set()
    for raw in re.findall(r"\bvalue\s*:\s*[\"']([^\"']+)[\"']", body):
        host = str(raw).strip()
        if not host or len(host) > 253:
            continue
        if re.match(r"^https?://", host, re.I):
            u = normalize_mirror(host)
        else:
            host = host.rstrip("/")
            if not re.match(r"^[A-Za-z0-9\u0080-\uffff.-]+$", host):
                continue
            try:
                host = ".".join(p.encode("idna").decode("ascii") if not p.isascii() else p
                                for p in host.split("."))
            except Exception:
                continue
            u = normalize_mirror("https://" + host + "/")
        if not u or u.rstrip("/") in seen:
            continue
        seen.add(u.rstrip("/"))
        out.append(u)
    return out


def all_mirror_candidates(cfg: dict) -> list[str]:
    """参与测速/下载的全部加速地址：手动列表 + 每天自动同步的社区节点。

    社区节点是远端文本原样抓来的，可能不带尾斜杠；下载/API 拼接处都做了
    rstrip+"/" 兜底，但 git insteadOf 这类「整串塞进参数」的拼接方式兜不住
    （曾经拼出 https://gh.monlor.comhttps://github.com/... 导致 git 型程序
    必然检查失败）。所以在源头统一规范化，任何消费方拿到的都保证带尾斜杠。
    """
    m = cfg.get("mirrors") or {}
    out, seen = [], set()
    raw_list = list(mirror_list(cfg))
    if isinstance(m, dict) and m.get("enabled", True) and m.get("auto_nodes", True):
        raw_list += [u for u in (m.get("nodes") or [])
                     if isinstance(u, str) and u]
    for u in raw_list:
        n = normalize_mirror(u) or u.rstrip("/")
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def mirror_ranking(cfg: dict) -> dict:
    """{地址: 毫秒}；-1 表示当天测速未响应。"""
    out = {}
    for row in ((cfg.get("mirrors") or {}).get("ranking") or []):
        if isinstance(row, (list, tuple)) and len(row) >= 2 and isinstance(row[1], str):
            try:
                out[row[1].rstrip("/")] = int(row[0])
            except Exception:
                continue
    return out


def sort_by_ranking(cfg: dict, urls) -> list:
    """按当天测速结果排序：快的在前，未响应的次之，没测过的最后。"""
    rank = mirror_ranking(cfg)

    def key(u):
        ms = rank.get(str(u).rstrip("/"))
        if ms is None:
            return (2, 0, str(u).lower())
        if ms < 0:
            return (1, 0, str(u).lower())
        return (0, ms, str(u).lower())

    return sorted([u for u in urls if u], key=key)


def candidate_signature(urls) -> str:
    """候选集合指纹：节点每天更新或用户改了列表后要重新测速。"""
    joined = "|".join(sorted(str(u).rstrip("/").lower() for u in urls))
    return hashlib.md5(joined.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------- 每日流程
def _today() -> str:
    return time.strftime("%Y-%m-%d")


def norm_hhmm(v) -> str:
    """把「9:5」「09：05」等输入规范成 HH:MM；非法返回空串。"""
    s = str(v or "").strip().replace("：", ":").replace("．", ":")
    m = re.match(r"^(\d{1,2}):(\d{1,2})$", s)
    if not m:
        return ""
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return ""
    return f"{h:02d}:{mi:02d}"


def pick_release(rels, allow_pre: bool = False):
    """从 /releases 列表挑选目标发布（忽略草稿；全是草稿返回 None）。

    allow_pre=False：优先正式版（旧行为：预发布不顶掉稳定版），一个正式版都没有
                     时才取最新的预发布；
    allow_pre=True ：正式版与预发布版一起参与，按发布时间取最新的一个。
    列表本身按时间倒序；时间相同或缺失时保持原有顺序。
    """
    cands = [r for r in (rels or []) if isinstance(r, dict) and not r.get("draft")]
    if not cands:
        return None
    if not allow_pre:
        return next((r for r in cands if not r.get("prerelease")), cands[0])

    def _ts(r):
        return str(r.get("published_at") or r.get("created_at") or "")

    best = cands[0]
    best_t = _ts(best)
    for r in cands[1:]:
        t = _ts(r)
        if t and (not best_t or t > best_t):
            best, best_t = r, t
    return best


def daily_due(bg: dict, now=None) -> bool:
    """每日定时检查此刻是否应当执行（v1.6.57）。

    「已到设定时刻且今天还没查过」即返回 True——不再要求恰好等于那一分钟，
    所以程序启动晚了、或那一刻忙别的错过了，之后都会自动补跑一次。
    now 可为 None（当前时间）/ struct_time / 时间戳。
    """
    bg = bg if isinstance(bg, dict) else {}
    want = norm_hhmm(bg.get("daily_check_time"))
    if not want:
        return False
    if now is None:
        st = time.localtime()
    elif isinstance(now, time.struct_time):
        st = now
    else:
        try:
            st = time.localtime(float(now))
        except (TypeError, ValueError, OverflowError, OSError):
            st = time.localtime()
    if str(bg.get("last_daily_check") or "").strip() == time.strftime("%Y-%m-%d", st):
        return False
    return time.strftime("%H:%M", st) >= want


def daily_state(cfg: dict) -> dict:
    """「每天一次」的准备阶段状态，跨天自动清空。

    记在 mirrors.daily 上：date / builtin（内置地址已测）/ nodes（节点已拉）/
    ranked（全量已测）/ scan（本轮更新已检查完）。
    注意：v1.6.10 起「每天只一次」只约束准备流程；联网查版本由后台定时器
    按间隔反复执行，scan 只用于启动时判断「今天是否已经跑过一轮」。
    """
    m = cfg.setdefault("mirrors", {})
    st = m.get("daily")
    if not isinstance(st, dict):
        st = {}
        m["daily"] = st
    if st.get("date") != _today():
        st.clear()
        st["date"] = _today()
    return st


# ==================================================================== 配置持久化
# v1.6.22 起分两层：
#   config.json      展开后的完整配置（给人看 / 给老版本读）
#   config.user.json 用户改动层，只存「和默认配置不一样」的地方
# 读取：默认 → config.json → config.user.json（用户层优先级最高）
# 写入：先写用户层再写展开层；中途崩了用户层还在，重启不会丢设置。
# 这样程序升级改了默认配置，也不会把用户改过的项目覆盖掉。
USER_OWNED_MAPS = ("install_mode_map", "preserve_map", "manual_versions",
                   "delete_policy_map")
_REMOVE_KEY = "__au_remove__"


# ------------------------------------------------- 绑定配置导出 / 导入（v1.6.56）
# 只带走「程序绑定关系」相关数据（programs / manual_versions /
# install_mode_map / preserve_map），不带根目录、代理、镜像等本机环境项，
# 便于把一台机器调好的绑定搬到另一台机器或做备份。
BINDING_KEYS = ("programs", "manual_versions", "install_mode_map", "preserve_map",
                "delete_policy_map")


def export_bindings(cfg: dict) -> dict:
    """抽取绑定配置为可移植字典（调用方负责写 JSON 文件）。"""
    data: dict = {}
    data["programs"] = [dict(p) for p in (cfg.get("programs") or [])
                        if isinstance(p, dict)]
    for key in USER_OWNED_MAPS:
        data[key] = dict(cfg.get(key) or {})
    return {
        "app": "AutomateUpdater",
        "schema": 1,
        "version": APP_VERSION,
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "data": data,
    }


def apply_bindings(cfg: dict, obj: dict) -> dict:
    """把导出的绑定字典合并进 cfg（原地修改），返回各类条目数摘要。

    合并语义：文件优先 —— programs 按 name(小写) 合并，已存在的条目用文件里
    的非空字段覆盖；三个映射键按程序名(小写)直接并入。
    """
    if not isinstance(obj, dict):
        raise ValueError("文件内容不是有效的 JSON 对象")
    if obj.get("app") != "AutomateUpdater":
        raise ValueError("这不是 AutomateUpdater 的绑定配置文件")
    try:
        schema = int(obj.get("schema") or 0)
    except (TypeError, ValueError):
        schema = 0
    if schema != 1:
        raise ValueError("绑定配置格式版本不受支持，请先升级程序")
    data = obj.get("data")
    if not isinstance(data, dict):
        raise ValueError("文件缺少 data 数据段")

    counts: dict = {}
    progs = data.get("programs")
    n_progs = 0
    if isinstance(progs, list):
        cur = {}
        for p in cfg.get("programs") or []:
            if isinstance(p, dict):
                key = str(p.get("name") or "").lower()
                if key:
                    cur[key] = p
        for p in progs:
            if not isinstance(p, dict):
                continue
            key = str(p.get("name") or "").lower()
            if not key:
                continue
            dst = cur.get(key)
            if dst is None:
                cur[key] = dict(p)
            else:
                dst.update({k: v for k, v in p.items() if v not in ("", None)})
            n_progs += 1
        cfg["programs"] = list(cur.values())
    counts["programs"] = n_progs

    for key in USER_OWNED_MAPS:
        sub = data.get(key)
        if isinstance(sub, dict):
            cur_map = cfg.setdefault(key, {})
            if not isinstance(cur_map, dict):
                cur_map = {}
                cfg[key] = cur_map
            cur_map.update({str(k).lower(): v for k, v in sub.items()})
            counts[key] = len(sub)
        else:
            counts[key] = 0
    return counts


def user_config_path() -> str:
    return os.path.join(config_dir(), "config.user.json")


def _is_remove(v) -> bool:
    return isinstance(v, dict) and len(v) == 1 and v.get(_REMOVE_KEY) is True


def _mark_remove() -> dict:
    return {_REMOVE_KEY: True}


def _dict_delta(base: dict, cur: dict) -> dict:
    """递归算出 cur 相对 base 的差异；被删除的键用墓碑标记。"""
    out: dict = {}
    for k, v in cur.items():
        if k in base and isinstance(v, dict) and isinstance(base[k], dict):
            sub = _dict_delta(base[k], v)
            if sub:
                out[k] = sub
        elif k not in base or v != base[k]:
            out[k] = copy.deepcopy(v)
    for k in base:
        if k not in cur:
            out[k] = _mark_remove()
    return out


def config_delta(defaults: dict, cfg: dict) -> dict:
    """算出只含用户改动的稀疏层（列表整体替换，字典递归）。"""
    out: dict = {}
    for k, v in cfg.items():
        if k in USER_OWNED_MAPS:            # 这些 map 完全归用户管，整体存
            if v != defaults.get(k):
                out[k] = copy.deepcopy(v)
            continue
        b = defaults.get(k, None)
        if isinstance(v, dict) and isinstance(b, dict):
            sub = _dict_delta(b, v)
            if sub:
                out[k] = sub
        elif k not in defaults or v != b:
            out[k] = copy.deepcopy(v)
    for k in defaults:
        if k not in cfg:
            out[k] = _mark_remove()
    return out


def _apply_dict(base: dict, delta: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in delta.items():
        if _is_remove(v):
            out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _apply_dict(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def apply_config_delta(base: dict, delta) -> dict:
    """把稀疏用户层叠加到 base 上（墓碑 = 删除键）。"""
    out = copy.deepcopy(base)
    for k, v in (delta or {}).items():
        if _is_remove(v):
            out.pop(k, None)
        elif k in USER_OWNED_MAPS:
            out[k] = copy.deepcopy(v)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _apply_dict(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _config_mtimes() -> dict:
    out = {}
    for p in (config_path(), user_config_path()):
        try:
            out[p] = os.stat(p).st_mtime_ns if os.path.exists(p) else 0
        except Exception:
            out[p] = 0
    return out


def _cfg_diag(msg: str) -> None:
    """配置诊断日志（config.save.log）：排查 github_token 等键在 load/save 链路丢失。

    只在异常分支触发，但坏配置会反复触发（每次保存都写一行），加个截断防无限增长。
    """
    try:
        log = os.path.join(config_dir(), "config.save.log")
        with open(log, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} "
                    f"DIAG {msg}\n")
        try:
            with open(log, encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) > 200:
                with open(log, "w", encoding="utf-8") as f:
                    f.writelines(lines[-200:])
        except Exception:
            pass
    except Exception:
        pass


def load_config() -> dict:
    global _CFG_LOADED_MTIME_NS, _CFG_LOADED_MTIMES
    base = default_config()
    cfg = copy.deepcopy(base)
    p = config_path()
    up = user_config_path()
    _CFG_LOADED_MTIMES = _config_mtimes()
    _CFG_LOADED_MTIME_NS = _CFG_LOADED_MTIMES.get(p, 0)

    if os.path.exists(up):
        # 用户层存在 → 它是唯一权威。展开层 config.json 只是给人看/给老版本读的快照，
        # 绝不能参与加载：它里面存着「当时的默认值」，会把升级后的新默认值盖回去。
        disk = _read_json(up)
        if isinstance(disk, dict):
            cfg = apply_config_delta(cfg, disk)
        else:
            try:
                shutil.copy2(up, up + ".corrupt")
            except Exception:
                pass
        # 诊断：只有「磁盘上有 token、读进来却没有」才是真正的丢失信号；
        # 匿名日常（两处都空）不记，避免把 300 行的审计日志挤满
        try:
            d = disk if isinstance(disk, dict) else {}
            d_tk = str(d.get("github_token") or "")
            c_tk = str(cfg.get("github_token") or "")
            if d_tk and not c_tk:
                _cfg_diag(f"LOST-ON-LOAD user层有 Token 但 cfg 为空 "
                          f"json={'ok' if isinstance(disk, dict) else 'FAIL'}")
        except Exception:
            pass
    elif os.path.exists(p):
        # 迁移老安装：只有展开层时，把它和当前默认值做差，等价于用户层
        disk = _read_json(p)
        if isinstance(disk, dict):
            merged = copy.deepcopy(base)
            for k, v in disk.items():
                if k in ("backup", "dingtalk", "ui", "mirrors", "update") and isinstance(v, dict):
                    if isinstance(merged.get(k), dict):
                        merged[k].update(v)
                    else:
                        merged[k] = v
                else:
                    merged[k] = v
            cfg = apply_config_delta(cfg, config_delta(base, merged))
        else:
            try:
                shutil.copy2(p, p + ".corrupt")
            except Exception:
                pass

    # 首次运行迁移旧版 CLI 配置
    if not os.path.exists(p) and not os.path.exists(up):
        legacy = r"D:/Automate/_updater/config.json"
        old = _read_json(legacy)
        if isinstance(old, dict):
            if isinstance(old.get("dingtalk"), dict):
                cfg["dingtalk"].update({"webhook": old["dingtalk"].get("webhook", ""),
                                        "secret": old["dingtalk"].get("secret", "")})
            if old.get("root"):
                cfg["roots"] = [{"path": old["root"].replace("/", "\\"),
                                 "exclude": ["My-maawork", "Cache", "_updater", "_backup"],
                                 "depth": int(old.get("git_scan_max_depth", 4)), "enabled": True}]
    return _normalize(cfg)


# 配置写盘会被 UI 线程（开关/换肤）和后台线程（每日流程、扫描记录）同时调用。
# 共用一个临时文件名时，两边会互相截断，甚至把半截 JSON 换成正式文件——
# 下次启动解析失败就静默回落到默认配置，用户的检查目录/镜像/钉钉配置全丢。
_CFG_LOCK = threading.RLock()
_RECORDS_LOCK = threading.RLock()
_CFG_LOADED_MTIME_NS = 0        # 兼容旧引用
_CFG_LOADED_MTIMES: dict = {}   # 两份文件读入时的 mtime
_CFG_LAST_WRITE_NS = 0
_CFG_LAST_WRITE_MTIMES: dict = {}


def _disk_as_full(path: str) -> dict:
    """把任意一层配置读成展开后的完整配置，便于保护性合并。"""
    d = _read_json(path)
    if not isinstance(d, dict):
        return {}
    if os.path.basename(path) == "config.user.json":
        return apply_config_delta(default_config(), d)
    return d


def _merge_protected_from_disk(cfg: dict) -> list[str]:
    """别的进程改过配置时，把磁盘上「多出来」的用户设置并回来（只加不删）。"""
    merged = []
    for path in (config_path(), user_config_path()):
        disk = _disk_as_full(path)
        for dr in disk.get("roots") or []:
            if not isinstance(dr, dict):
                continue
            dp = os.path.normcase(os.path.normpath(str(dr.get("path") or "")))
            for r in cfg.get("roots") or []:
                if not isinstance(r, dict) or not dp:
                    continue
                if os.path.normcase(os.path.normpath(str(r.get("path") or ""))) != dp:
                    continue
                have = {normalize_exclude(e, r.get("path", "")) for e in (r.get("exclude") or [])}
                add = [e for e in (dr.get("exclude") or [])
                       if normalize_exclude(e, r.get("path", "")) not in have]
                if add:
                    r.setdefault("exclude", []).extend(add)
                    merged.append(f"排除项 +{len(add)}")
                break
        for key in USER_OWNED_MAPS:
            dv = disk.get(key)
            if not isinstance(dv, dict):
                continue
            cv = cfg.setdefault(key, {})
            add = [k for k in dv if k not in cv]
            for k in add:
                cv[k] = dv[k]
            if add:
                merged.append(f"{key} +{len(add)}")
    return merged


def _backup_config_file(path: str, prefix: str, stamp: str, bdir: str,
                        keep_days: int = 7, max_keep: int = 400) -> None:
    """留一份配置备份，并按「时间 + 数量」双重上限清理。

    数量上限只是极端情况兜底（同一分钟被高频写入几十次时收敛），真正的主导
    规则是时间：保留 keep_days 天内所有备份，超期一律删。保存频率约每 30 分钟
    ~1 小时一份，7 天 ≈ 168~336 份，max_keep=400 不会提前截掉 7 天内的备份；
    若未来提高保存频率，数量兜底仍能防止目录无限膨胀。
    """
    try:
        if not os.path.exists(path):
            return
        os.makedirs(bdir, exist_ok=True)
        name = f"{prefix}-{stamp}-{os.getpid()}.json"
        if not any(f.startswith(prefix + "-" + stamp[:12]) for f in os.listdir(bdir)):
            shutil.copy2(path, os.path.join(bdir, name))
        now = time.time()
        cutoff = now - keep_days * 86400
        files = sorted(f for f in os.listdir(bdir) if f.startswith(prefix + "-"))
        kept = []
        for f in files:
            p = os.path.join(bdir, f)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
                    continue
            except OSError:
                pass
            kept.append(f)
        for old in kept[:-max_keep]:
            try:
                os.remove(os.path.join(bdir, old))
            except Exception:
                pass
    except Exception:
        pass


def save_config(cfg: dict) -> None:
    """写两层配置；每次写盘前留备份 + 审计日志（不记 webhook/密钥）。"""
    global _CFG_LAST_WRITE_NS, _CFG_LAST_WRITE_MTIMES
    with _CFG_LOCK:
        base = config_dir()
        os.makedirs(base, exist_ok=True)
        dst, user_dst = config_path(), user_config_path()
        # 别的进程在我们读盘之后改过文件：写回前把它的用户设置并回来
        try:
            cur = _config_mtimes()
            external = any(m and m != _CFG_LAST_WRITE_MTIMES.get(p, 0)
                           and m != _CFG_LOADED_MTIMES.get(p, 0)
                           for p, m in cur.items())
            if external:
                got = _merge_protected_from_disk(cfg)
                if got:
                    with open(os.path.join(base, "config.save.log"), "a", encoding="utf-8") as f:
                        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} "
                                f"pid={os.getpid()} MERGED {', '.join(got)}\n")
        except Exception:
            pass

        stamp = time.strftime("%Y%m%d-%H%M%S")
        bdir = os.path.join(base, "config_backups")
        _backup_config_file(dst, "config", stamp, bdir)
        _backup_config_file(user_dst, "userlayer", stamp, bdir)

        # 先写用户层（权威），再写展开层（兼容）；崩在中间也不会丢用户设置
        delta = config_delta(default_config(), cfg)
        # 诊断：只在「内存里有 token、delta 却要删掉它」这种异常时记一笔
        try:
            if str(cfg.get("github_token") or "") and _is_remove(delta.get("github_token")):
                _cfg_diag("LOST-ON-SAVE delta 里出现 github_token 墓碑")
        except Exception:
            pass
        for path, payload in ((user_dst, delta), (dst, cfg)):
            tmp = "%s.%d.tmp" % (path, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        _CFG_LAST_WRITE_MTIMES = _config_mtimes()
        try:
            _CFG_LAST_WRITE_NS = os.stat(dst).st_mtime_ns
        except Exception:
            _CFG_LAST_WRITE_NS = 0

        # 审计日志：只记关键项数量，不记 webhook / 密钥等任何内容
        try:
            roots = cfg.get("roots") or []
            excl = sum(len(r.get("exclude") or []) for r in roots if isinstance(r, dict))
            mm = cfg.get("install_mode_map") or {}
            line = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} "
                    f"roots={len(roots)} exclude={excl} modes={len(mm)}\n")
            log = os.path.join(base, "config.save.log")
            with open(log, "a", encoding="utf-8") as f:
                f.write(line)
            with open(log, encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) > 300:
                with open(log, "w", encoding="utf-8") as f:
                    f.writelines(lines[-300:])
        except Exception:
            pass


# ==================================================================== 网络

class UpdateTimeout(Exception):
    """单个程序更新超过设定时限。"""


def detect_proxy(ports) -> str | None:
    for p in ports or []:
        # 1080/1081 是常见的 SOCKS 端口，ProxyHandler 根本用不了，别误判成 HTTP 代理
        if int(p) in (1080, 1081):
            continue
        s = socket.socket()
        s.settimeout(0.2)
        try:
            if s.connect_ex(("127.0.0.1", int(p))) == 0:
                return f"http://127.0.0.1:{p}"
        except Exception:
            pass
        finally:
            s.close()
    return None


def mask_url(url: str | None) -> str:
    """隐藏 URL 里的凭证（user:pass@），只保留协议+主机+端口，供日志/界面显示。

    代理地址可能是 ``http://user:pass@host:port`` 形式，原样展示会把密码暴露在
    Toast、侧栏和 crash.log 里；这里统一脱敏成 ``http://***@host:port``。
    """
    if not url:
        return ""
    try:
        p = urllib.parse.urlsplit(url)
    except Exception:
        return url
    host = p.hostname or ""
    if p.port:
        host = f"{host}:{p.port}"
    cred = "***@" if (p.username or p.password) else ""
    return f"{p.scheme}://{cred}{host}" if p.scheme else f"{cred}{host}"


def http_get(url: str, proxy: str | None = None, timeout: int = 25, headers: dict | None = None,
             direct: bool = False):
    """发起 GET。direct=True 时强制忽略系统代理环境变量，走真实直连。

    urllib 的 build_opener() 默认会读 http_proxy/https_proxy 环境变量：
    携带 GitHub Token 的请求如果「官方直连」候选被系统级第三方代理接管，Token 就
    会经过他人服务器；因此带凭证的请求必须能强制关掉环境代理。
    """
    handlers = []
    if direct:
        handlers.append(urllib.request.ProxyHandler({}))
    elif proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AutomateUpdater"}
    if headers:
        hdr.update(headers)
    return opener.open(urllib.request.Request(url, headers=hdr), timeout=timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """连到指定 IP，但 TLS 的 SNI 与证书主机名仍用 URL 主机名。"""

    def __init__(self, host, *, pin_ip: str = "", **kwargs):
        super().__init__(host, **kwargs)
        self._pin_ip = pin_ip

    def connect(self):
        if not self._pin_ip:
            return super().connect()
        last = None
        for af, socktype, proto, _, sa in socket.getaddrinfo(
                self._pin_ip, self.port or 443, 0, socket.SOCK_STREAM):
            sock = socket.socket(af, socktype, proto)
            if self.timeout is not None:
                sock.settimeout(self.timeout)
            try:
                sock.connect(sa)
            except OSError as e:
                sock.close()
                last = e
                continue
            try:
                # server_hostname=self.host：SNI 仍是 api.github.com，证书按主机名校验，
                # 不是「信任这个 IP」——中间人证书依然会校验失败。
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
            except Exception:
                sock.close()
                raise
            return
        if last is not None:
            raise last
        raise OSError("无法连接官方备用地址")


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pin_ip: str):
        super().__init__()
        self._pin_ip = pin_ip

    def https_open(self, req):
        return self.do_open(
            lambda host, **kw: _PinnedHTTPSConnection(host, pin_ip=self._pin_ip, **kw),
            req, context=self._context)


def _pinned_https_get(url: str, ip: str, timeout: int = 10, headers: dict | None = None):
    """经指定官方 IP 直连（不带任何代理，也不读环境变量）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         _PinnedHTTPSHandler(ip))
    hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AutomateUpdater"}
    if headers:
        hdr.update(headers)
    return opener.open(urllib.request.Request(url, headers=hdr), timeout=timeout)


def is_official_api_url(url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(url)
        return (u.scheme or "").lower() == "https" and (u.hostname or "").lower() == "api.github.com"
    except Exception:
        return False


_OFFICIAL_IP_CACHE = {"ip": "", "at": 0.0}
_OFFICIAL_IP_LOCK = threading.Lock()
_OFFICIAL_IP_TTL = 600.0


def _cached_official_ip() -> str:
    with _OFFICIAL_IP_LOCK:
        ip = str(_OFFICIAL_IP_CACHE.get("ip") or "")
        at = float(_OFFICIAL_IP_CACHE.get("at") or 0.0)
    return ip if ip and time.monotonic() - at < _OFFICIAL_IP_TTL else ""


def _remember_official_ip(ip: str) -> None:
    with _OFFICIAL_IP_LOCK:
        _OFFICIAL_IP_CACHE["ip"] = ip
        _OFFICIAL_IP_CACHE["at"] = time.monotonic() if ip else 0.0


def http_get_official(url: str, proxy: str | None = None, timeout: int = 25,
                      headers: dict | None = None, direct: bool = False,
                      deadline: float = 0.0):
    """请求 GitHub 官方接口：正常请求失败时改用官方备用 IP 直连。

    背景：部分地区网络会阻断 api.github.com 默认解析到的 IP（如 20.205.243.168），
    但 github.com 与 GitHub 其它官方边缘 IP 仍可访问，浏览器能打开 GitHub 网页
    不代表 API 的默认 IP 可连。仅用于 api.github.com；返回的仍是标准
    HTTPResponse/HTTPError，401 等服务器真实响应原样抛出，不会当成网络错误吞掉。
    直连成功后记住该官方 IP 10 分钟，避免后续每个 API 请求都先等默认 IP 超时。
    deadline（time.time() 绝对时刻，0=不限）：整条「默认地址 + 备用 IP」链的总时限，
    避免网络极差时一次检测串行等 5 个超时把退出流程卡死。
    """
    def _remain(cap: int) -> int:
        cap = max(1, int(cap))
        if not deadline:
            return cap
        left = deadline - time.time()
        if left <= 0.2:
            return 0
        return max(1, min(cap, int(left)))

    official = is_official_api_url(url)
    last: Exception = OSError("请求超时")
    # 1) 已知可用官方 IP：优先复用，快速失败则作废并走常规顺序
    cached = _cached_official_ip() if (official and not proxy) else ""
    if cached:
        t = _remain(timeout)
        if t:
            try:
                return _pinned_https_get(url, cached, timeout=t, headers=headers)
            except urllib.error.HTTPError:
                _remember_official_ip(cached)       # 连接正常，续期
                raise
            except Exception:
                _remember_official_ip("")
    # 2) 常规路径（显式代理 / 直连 / 环境代理）
    #    默认解析 IP 被阻断时连接不会马上有结果：首次探测给较短预算（≤4s），
    #    失败后立刻改走官方备用 IP，而不是先干等满一整个 timeout。
    first_t = timeout
    if official and not proxy:
        first_t = min(timeout, 4)
    t = _remain(first_t)
    if t:
        try:
            r = http_get(url, proxy=proxy, timeout=t, headers=headers, direct=direct)
            if official:
                _remember_official_ip("")
            return r
        except urllib.error.HTTPError:
            raise                  # 服务器已响应（401/403/404…），不需要换 IP 重试
        except Exception as first_err:
            if not official:
                raise
            last = first_err
    if not official:
        raise last
    for ip in GITHUB_API_FALLBACK_IPS:
        t = _remain(timeout)
        if not t:
            break
        try:
            r = _pinned_https_get(url, ip, timeout=t, headers=headers)
            _remember_official_ip(ip)
            return r
        except urllib.error.HTTPError:
            _remember_official_ip(ip)
            raise
        except Exception as e:
            last = e
            continue
    raise last


def cfg_proxy(cfg: dict) -> str | None:
    """从配置解析代理地址（与 Engine.resolve_proxy 同规则），供检测线程共用。"""
    pc = (cfg or {}).get("proxy") or {}
    if not isinstance(pc, dict):
        pc = {}
    mode = pc.get("mode", "auto")
    if mode == "off":
        return None
    if mode == "manual":
        url = str(pc.get("url") or "").strip()
        if not url:
            return None
        return url if "://" in url else "http://" + url
    return detect_proxy((cfg or {}).get("proxy_ports", []))


def _system_proxy_url() -> str:
    """读取系统级代理（环境变量），用于判断带 Token 的请求是否会被第三方代理截走。"""
    try:
        p = urllib.request.getproxies()
        return str(p.get("https") or p.get("http") or "")
    except Exception:
        return ""


def check_github_token(token: str, proxy: str | None = None, timeout: int = 12) -> dict:
    """检测 GitHub Token 有效性，返回 ``{"state", "ok", "message", ...}``。

    安全约束与 http_json 一致：Token 只发给 api.github.com 本体，且只允许直连或
    本机代理；第三方代理、GitHub 镜像、加速节点一律不发，避免凭证经他人服务器
    中转。检测走 ``/rate_limit`` 接口，它本身不消耗 API 限额。

    state：valid / invalid / rate_limited / ignored / network / proxy_blocked / empty。
    """
    tok = (token or "").strip()
    if not tok:
        return {"state": "empty", "ok": False,
                "message": "尚未填写 Token（当前为匿名访问，每小时 60 次）"}
    if proxy and not is_local_proxy(proxy):
        return {"state": "proxy_blocked", "ok": False,
                "message": "当前使用第三方代理；出于安全考虑不会把 Token 经该代理发送，"
                           "请改用本机代理或关闭代理后再检测"}
    url = "https://api.github.com/rate_limit"
    hdr = {"Accept": "application/vnd.github+json",
           "X-GitHub-Api-Version": "2022-11-28",
           "Authorization": f"Bearer {tok}"}
    # 未显式指定代理时 urllib 会读系统代理；若那是第三方代理，强制直连，绝不让 Token 外发
    sys_proxy = "" if proxy else _system_proxy_url()
    direct = bool(sys_proxy) and not is_local_proxy(sys_proxy)
    # 总时限：默认地址 + 4 个官方备用 IP 串行时不能各自等满 timeout，
    # 否则网络全断时单次检测可超过 1 分钟，退出时等待线程会被拖死。
    budget = max(5, min(12, int(timeout)))
    deadline = time.time() + budget
    try:
        with http_get_official(url, proxy=proxy or None, timeout=max(3, int(timeout)),
                               headers=hdr, direct=direct, deadline=deadline) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = str((json.load(e).get("message") or ""))[:140]
        except Exception:
            body = short(str(e), 100)
        if e.code == 401:
            return {"state": "invalid", "ok": False,
                    "message": f"Token 无效或已过期（HTTP 401：{body}）"}
        if e.code in (403, 429):
            return {"state": "rate_limited", "ok": False,
                    "message": f"请求被限流或权限不足（HTTP {e.code}：{body}）"}
        return {"state": "network", "ok": False, "message": f"GitHub 返回 HTTP {e.code}：{body}"}
    except Exception as e:
        return {"state": "network", "ok": False,
                "message": f"无法连接 GitHub 官方接口：{type(e).__name__}: {short(str(e), 100)}"}

    res = ((data.get("resources") or {}).get("core") or {}) if isinstance(data, dict) else {}
    try:
        limit = int(res.get("limit") or 0)
    except (TypeError, ValueError):
        limit = 0
    try:
        remaining = int(res.get("remaining") or 0)
    except (TypeError, ValueError):
        remaining = 0
    try:
        reset_at = time.strftime("%H:%M:%S", time.localtime(float(res.get("reset") or 0)))
    except (TypeError, ValueError, OSError, OverflowError):
        reset_at = ""
    if limit >= 1000:
        extra = f"剩余 {remaining}/{limit} 次"
        if reset_at:
            extra += f"，{reset_at} 重置"
        return {"state": "valid", "ok": True, "limit": limit, "remaining": remaining,
                "message": f"Token 有效 · {extra}"}
    # 代理剥掉 Authorization 头时会退回匿名限额；这比直接报错更需要让用户知道
    return {"state": "ignored", "ok": False, "limit": limit, "remaining": remaining,
            "message": "Token 未被 GitHub 识别（限额仍为匿名档）；请确认 Token 是否正确、是否经过会剥离请求头的代理"}


def fetch_nodes_text(url: str, proxy: str | None = None, mirrors=None,
                     timeout: int = 6, max_wait: float = 24) -> str:
    """抓节点列表：本地代理 → 官方直连 → 已缓存的最快加速线路。

    **不要求用户开着 GitHub 加速**：raw.githubusercontent.com 连不上时，用已有的
    加速地址转发这个地址本身（``镜像/https://raw.githubusercontent.com/...``）。
    mirrors 由 Engine 按当天测速结果排序传入，包含上次抓到的社区节点，所以即使
    内置镜像被删光、本地代理没开，也能靠上次缓存的节点把新列表取回来。
    整条回退链有总时限，避免某个来源卡住把后台线程拖死。
    """
    ms = [str(m).rstrip("/") for m in (mirrors or []) if m]
    cands = []
    if proxy:
        cands.append((proxy, url))
    cands.append((None, url))
    for m in ms[:8]:
        cands.append((None, m + "/" + url))
    last = ""
    deadline = time.time() + max_wait
    for px, u in cands:
        if time.time() > deadline:
            break
        try:
            with http_get(u, proxy=px, timeout=timeout) as r:
                txt = r.read(512 * 1024).decode("utf-8", "replace")
            if "PROXY_NODES" in txt or re.search(r"\bvalue\s*:", txt):
                return txt
            last = "返回内容不是节点列表"
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
    raise RuntimeError(last or "所有来源都不可用")


def sync_nodes(cfg: dict, proxy: str | None = None, mirrors=None,
               force: bool = False, fetcher=None) -> tuple:
    """每天同步一次社区加速节点，返回 (节点列表, 错误文本, 本次是否发起抓取)。

    抓取失败时保留上次的节点，不让一次网络抖动把加速线路清空。
    fetcher 供测试注入，签名 (url, proxy, mirrors) -> str。
    """
    m = cfg.setdefault("mirrors", {})
    nodes = [x for x in (m.get("nodes") or []) if isinstance(x, str) and x]
    if not m.get("auto_nodes", True) and not force:
        return nodes, "", False
    today = time.strftime("%Y-%m-%d")
    # 成功或失败，一天都只试一次；否则网络不通时每次扫描都要白等一轮回退
    if not force and (str(m.get("nodes_fetched") or "")[:10] == today
                      or str(m.get("nodes_attempt") or "")[:10] == today):
        return nodes, "", False
    url = str(m.get("nodes_url") or NODES_URL).strip() or NODES_URL
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    m["nodes_attempt"] = now
    try:
        text = fetcher(url, proxy, mirrors) if fetcher else fetch_nodes_text(url, proxy, mirrors)
        found = parse_nodes_ts(text)
        if not found:
            raise RuntimeError("节点列表为空或格式已变")
        m["nodes"] = found
        m["nodes_fetched"] = now
        m["nodes_error"] = ""
        return found, "", True
    except Exception as e:
        m["nodes_error"] = f"{now} {type(e).__name__}: {short(str(e), 120)}"
        return nodes, m["nodes_error"], True


def _probe(session_url: str, timeout: int = 5) -> float | None:
    t0 = time.time()
    try:
        with http_get(session_url, timeout=timeout) as r:
            # 读 64KB 才是「测速」；只读 128 字节测的其实是首字节延迟
            r.read(65536)
        return time.time() - t0
    except Exception:
        return None


def probe_mirrors(mirrors, wait: float | None = None, workers: int = 0,
                  per_timeout: int = 5) -> list:
    """并行测速所有镜像，返回 [(毫秒, 镜像)]，按速度升序；失败的镜像被丢弃。

    workers / wait 会随候选数量自适应：社区节点有几十个，固定 10 并发 + 12 秒
    窗口会让大半节点根本没机会被测到。
    """
    mirrors = [m for m in (mirrors or []) if m]
    if not mirrors:
        return []
    n = len(mirrors)
    w = max(1, int(workers) if workers else min(24, n))
    if wait is None:
        wait = min(45, 8 + n * (per_timeout / w) * 1.2)
    tail = "https://raw.githubusercontent.com/git/git/master/README.md"
    out = []
    with ThreadPoolExecutor(max_workers=w) as ex:
        futs = {ex.submit(_probe, m.rstrip("/") + "/" + tail, per_timeout): m
                for m in mirrors}
        try:
            for fut in as_completed(futs, timeout=wait):
                try:
                    dt = fut.result()
                except Exception:
                    continue
                if dt is not None:
                    out.append((int(dt * 1000), futs[fut]))
        except Exception:
            pass
    out.sort(key=lambda x: (x[0], str(x[1])))
    return out




_LOCAL_PROXY_HOSTS = {"localhost", "127.0.0.1", "::1"}


def is_local_proxy(proxy: str | None) -> bool:
    """Token 只允许交给本机代理：第三方代理上的 HTTPS 可能是 MITM。"""
    p = str(proxy or "").strip()
    if not p:
        return True
    try:
        raw = p if "://" in p else "http://" + p
        host = (urllib.parse.urlsplit(raw).hostname or "").strip().lower()
    except Exception:
        return False
    return host in _LOCAL_PROXY_HOSTS


def http_json(url: str, proxy: str | None, mirrors=None, retries: int = 1,
              deadline: float = 0, err_out: list | None = None, token: str = "",
              validate=None):
    """请求 JSON：代理 → 最快镜像 → 直连 → 其余镜像，带总时限。

    以前是「直连 + 12 个镜像 × 20s × 2 次重试」串行回退，最坏要 8 分钟，
    而且完全没有用上测速结果。现在 mirrors 已由 Engine.mirrors() 把 chosen
    排到首位，并对整条回退链加一个总 deadline。

    token（GitHub PAT）只在请求官方 URL 本体、且没有第三方代理经手时附带。
    第三方镜像 / 加速节点、非本机代理一律不发，避免凭证经他人服务器中转被收集。

    validate(data) -> bool：可选的结构校验。有些加速镜像会把错误页/限流 JSON
    以 HTTP 200 返回（如 ``{"message": "Not Found"}``），只看状态码会把它当成
    有效结果，下游再把它当作「空列表」误报成「仓库不存在」。校验不通过就继续
    换下一条候选线路。
    """
    ms = [m for m in (mirrors or []) if m]
    preferred = ms[0] if ms else None
    token = (token or "").strip()
    # (proxy, url, 是否官方源, 是否允许携带 Token)
    cands = []
    if proxy:
        cands.append((proxy, url, False, is_local_proxy(proxy)))
    if preferred:
        cands.append((None, preferred.rstrip("/") + "/" + url, False, False))
    cands.append((None, url, True, True))    # 官方直连
    for m in (ms[1:] if preferred else []):
        cands.append((None, m.rstrip("/") + "/" + url, False, False))
    # 带 Token 的官方直连若被系统级第三方代理接管，等于凭证经他人服务器中转。
    # 这类候选强制 direct（忽略环境变量），宁可这条失败走镜像，也不外发 Token。
    token_direct = False
    if token and not proxy:
        sp = _system_proxy_url()
        token_direct = bool(sp) and not is_local_proxy(sp)
    bad_shape = False
    for px, u, official, token_ok in cands:
        if deadline and time.time() > deadline:
            return None
        for _ in range(max(1, retries)):
            hdr = {"Accept": "application/vnd.github+json"}
            carries_token = bool(token and token_ok and u == url)
            if carries_token:
                hdr["Authorization"] = f"Bearer {token}"
            try:
                # 官方直连候选走 http_get_official：默认 DNS IP 被阻断时改连官方备用 IP
                if official:
                    r = http_get_official(u, proxy=px, timeout=10, headers=hdr,
                                          direct=bool(carries_token and not px and token_direct),
                                          deadline=deadline)
                else:
                    r = http_get(u, proxy=px, timeout=10, headers=hdr,
                                 direct=bool(carries_token and not px and token_direct))
                with r as resp:
                    data = json.load(resp)
                if validate is not None and not validate(data):
                    bad_shape = True
                    continue
                return data
            except urllib.error.HTTPError as e:
                # 官方源 404 = 「资源不存在/没有任何正式版」，记入 err_out 让调用方区分
                if e.code == 404 and official:
                    if err_out is not None:
                        err_out.append("HTTP 404")
                    return None
                # 镜像/代理 404：可能真是 latest 404（全是预发布版），也可能只是该镜像
                # 不支持此路径。记 MIRROR404 继续试下一条，让调用方回退 /releases 列表；
                # 不能直接当成「仓库不存在」。
                if e.code == 404 and not official:
                    if err_out is not None:
                        err_out.append("MIRROR404")
                    break                  # 换下一条候选，不必重试同一条 404 线路
                # 401/403/429 透出给调用方：401 = Token 无效；403/429 = 匿名限流或 Token 失效。
                # 只统计官方源/代理（真实 GitHub 响应），镜像自身拒绝访问不应被误报成限流。
                if (official or px is not None) and e.code in (401, 403, 429) and err_out is not None:
                    err_out.append(f"HTTP {e.code}")
            except Exception:
                pass
    if bad_shape and err_out is not None:
        err_out.append("响应格式异常")
    return None


class _BadSource(Exception):
    """这条线路返回的不是目标文件（错误页 / 大小对不上），直接换下一个。"""


def _parse_content_range(value: str) -> tuple[int, int]:
    """解析 ``bytes 100-999/1000`` → (起点, 总长)；无法解析返回 (-1, -1)。"""
    m = re.match(r"\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", value or "")
    if not m:
        return -1, -1
    total = int(m.group(3)) if m.group(3) != "*" else -1
    return int(m.group(1)), total


def download(url: str, dest: str, proxy, mirrors, progress_cb=None, cancel=None,
             deadline: float = 0, expect_size: int = 0, sha256: str = "",
             stall_sec: int = 0, on_source=None) -> bool:
    """下载到 dest，支持断点续传、sha256 校验与「断流自救」。

    写入 dest.<urlhash>.part：连接中断时保留已传字节，下一次（或下一条线路）
    带 Range 头从断点继续；服务器不支持 Range（返回 200）时从头重下。

    换源规则：连续 ``stall_sec``（默认 STALL_TIMEOUT=20）秒一个字节都收不到，就
    认为这条连接死了，关掉后**先在同一条线路上续传重试**（最多 DOWNLOAD_ATTEMPTS
    次）。只有一条线路连续续不上、或返回的内容根本不是这个文件时才换下一个候选，
    因此不会再出现「下到一半突然换线路、进度归零」。

    mirrors 已按测速结果排序，所以这里是「最快线路优先」，官方直连只作兜底。
    失败原因写在 ``download.last_error`` 上，供界面显示。

    内容可信性：expect_size 只能证明「大小完整」，不能证明「内容可信」。有 sha256
    时下载后必须校验哈希；校验失败会删除 .part 并换源（防止镜像返回同尺寸的假包）。
    """
    # 续传缓存必须绑定 URL：同资产名跨版本/跨源会复用同一 .part，换源后内容可能 A/B 拼接。
    # 用 URL 哈希做缓存键，源变了就从头下，避免拼接出错误文件。
    url_key = hashlib.sha256((url or "").encode("utf-8")).hexdigest()[:16]
    part = dest + "." + url_key + ".part"
    # 只允许 https 的镜像（明文 http 的镜像/代理会暴露内容，且无法信任）
    # 顺序：本地代理 → 测速胜出的加速地址 → 官方直连兜底。
    cands = []
    if proxy:
        cands.append((proxy, url))
    for m in mirrors or []:
        if str(m).lower().startswith("https://"):
            cands.append((None, m.rstrip("/") + "/" + url))
    cands.append((None, url))

    idle = int(stall_sec) if stall_sec and stall_sec > 0 else STALL_TIMEOUT
    last_err = "网络/镜像均不可用"
    content_err = ""      # 「内容不对」类原因（错误页/大小不符/校验失败），优先级高于连接错误
    download.last_error = ""

    for px, u in cands:
        attempt = 0
        while attempt < DOWNLOAD_ATTEMPTS:
            attempt += 1
            if deadline and time.time() > deadline:
                download.last_error = "下载超时"
                return False
            progressed = False
            try:
                have = os.path.getsize(part) if os.path.exists(part) else 0
                if have and expect_size and have > expect_size:
                    os.remove(part)          # 残留文件比目标还大，肯定不对
                    have = 0
                # 已下满：直接校验收尾，别再发 Range 触发 416
                if have and expect_size and have == expect_size:
                    if _verify_digest(part, sha256):
                        shutil.move(part, dest)
                        download.last_error = ""
                        return True
                    os.remove(part)
                    have = 0
                headers = {"Accept-Encoding": "identity"}
                if have:
                    headers["Range"] = f"bytes={have}-"
                total = done = 0
                with http_get(u, proxy=px, timeout=idle, headers=headers) as r:
                    code = int(getattr(r, "status", 0) or 200)
                    if code == 416:
                        # .part 与服务器上的文件对不上（换了内容/已完成），从头来
                        if os.path.exists(part):
                            os.remove(part)
                        last_err = "断点位置失效，重新下载"
                        continue
                    if code not in (200, 206):
                        raise _BadSource(f"HTTP {code}")
                    cl = int(r.headers.get("Content-Length") or 0)
                    if code == 206:
                        start, ctotal = _parse_content_range(
                            r.headers.get("Content-Range") or "")
                        if start >= 0 and start != have:
                            if os.path.exists(part):
                                os.remove(part)
                            last_err = "断点位置不符，重新下载"
                            continue
                        if expect_size and ctotal > 0 and ctotal != expect_size:
                            raise _BadSource(f"文件大小不符（{ctotal} 字节）")
                        total = ctotal if ctotal > 0 else have + cl
                    else:
                        have = 0             # 服务器无视 Range：从头写
                        # 错误页/引导页通常只有几百字节，一眼就能看出来，别写进 .part
                        if expect_size and cl and cl != expect_size:
                            raise _BadSource(f"返回的不是安装包（{cl} 字节）")
                        total = cl
                    done = have
                    # 连接成功、确认是有效响应后才上报线路：失败候选不会在界面上闪
                    if on_source:
                        try:
                            host = urllib.parse.urlsplit(u).hostname or u[:40]
                            on_source("本地代理" if px else str(host))
                        except Exception:
                            pass
                    mode = "ab" if have > 0 else "wb"
                    with open(part, mode) as f:
                        reader = getattr(r, "read1", None) or r.read
                        while True:
                            if cancel is not None and cancel.is_set():
                                return False          # 保留 .part，下次继续
                            if deadline and time.time() > deadline:
                                raise UpdateTimeout("下载超时")
                            chunk = reader(DOWNLOAD_CHUNK)
                            if not chunk:
                                break
                            f.write(chunk)
                            done += len(chunk)
                            progressed = True
                            if progress_cb and total:
                                progress_cb(min(1.0, done / total))
                # 连接正常结束，但字节数不够：说明对面提前收尾，续传接着下
                if total and done < total:
                    last_err = f"连接中断（{done}/{total}）"
                    if progressed:
                        continue
                    break
                got = os.path.getsize(part) if os.path.exists(part) else 0
                if expect_size and got != expect_size:
                    last_err = f"文件大小不符（{got}/{expect_size}）"
                    if got > expect_size:
                        os.remove(part)
                        break                    # 内容不对，换源从头下
                    if progressed:
                        continue                 # 小了：可能只是断流，续传
                    break
                if not _verify_digest(part, sha256):
                    os.remove(part)
                    last_err = "文件校验失败（内容与官方 sha256 不一致，可能被镜像替换）"
                    content_err = last_err
                    break
                shutil.move(part, dest)
                download.last_error = ""
                return True
            except UpdateTimeout:
                download.last_error = "下载超时"
                return False
            except _BadSource as e:
                last_err = str(e)
                content_err = last_err
                break                            # 这个源给的不是目标文件
            except OSError as e:
                # 磁盘写满：续传/换源都救不了（目标盘没空间），直接报人话失败，
                # 不再空跑 DOWNLOAD_ATTEMPTS × len(cands) 轮
                if e.errno == errno.ENOSPC or getattr(e, "winerror", None) == 112:
                    download.last_error = "磁盘空间不足，清理后重试"
                    return False
                last_err = f"{type(e).__name__}: {e}"[:120]
                if progressed:
                    continue                     # 已经下了一部分：同源续传
                break                            # 换下一个候选
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"[:120]
                if progressed:
                    continue                     # 已经下了一部分：同源续传
                break                            # 连都连不上：换下一个候选
    download.last_error = content_err or last_err
    return False


def _norm_digest(sha256: str) -> str:
    """把各种写法的摘要统一成 64 位小写 hex；认不出来返回空串（表示不校验）。

    GitHub API 的 ``assets[].digest`` 是 **带算法前缀** 的 ``sha256:<hex>``，
    直接拿它和 ``hexdigest()`` 比会永远不相等。以前就是这么写的，导致每次下载到
    100% 都判「校验失败」，然后删掉 .part 换源重下 —— 界面上表现为「下到 60 多
    进度突然重置」。这里统一剥掉前缀，只认 64 位十六进制。
    """
    s = (sha256 or "").strip().lower()
    if s.startswith("sha256:"):
        s = s[7:].strip()
    elif s.startswith("sha256="):
        s = s[7:].strip()
    if len(s) == 64 and all(c in "0123456789abcdef" for c in s):
        return s
    return ""


def _verify_digest(path: str, sha256: str) -> bool:
    """校验文件 sha256；摘要缺失或格式不认识时视为通过（大小校验由调用方负责）。"""
    want = _norm_digest(sha256)
    if not want:
        return True
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(256 * 1024), b""):
                h.update(chunk)
        return h.hexdigest().lower() == want
    except Exception:
        return False


# ==================================================================== 版本工具

def _ver_parts(s: str):
    """解析版本为 (数字元组, 预发布标识或 None)。解析失败返回 (None, None)。

    兼容三种常见写法：
      * `M9A-v1.2.3` / `release-1.2.3` —— 自定义仓库的 tag 常带前缀，以前整条解析失败
        → ver_gt 恒 False → 该程序永远显示「已最新」，再也不提示更新；
      * `1.2.3+build.7` —— 语义化版本的构建元数据，不参与比较，直接截掉；
      * `1.2.3-beta.10` —— 预发布段按数字/字母分别比较（见 _pre_key）。
    """
    s = (s or "").strip().lstrip("vV")
    s = s.split("+", 1)[0]
    # 主版本取「最右侧的完整带点数字组」：前面只允许真正的版本分隔符
    # （字符串开头 / - / _ / . / v），字母（如 M9A 前缀里的 M）不算分隔符——
    # 否则 `M9A-v1.2.3` 会把前缀数字 9 误当主版本，比较时永远误报更新。
    # 主版本后只允许预发布段或直接结束；预发布段自身可含数字（beta.10 / rc.1）。
    m = re.search(r"(?:^|[-_.vV])(\d+(?:\.\d+)*)(?:[-_.]?([A-Za-z][A-Za-z0-9_.-]*))?$", s)
    if not m:
        return None, None
    try:
        nums = tuple(int(x) for x in m.group(1).split("."))
    except Exception:
        return None, None
    pre = m.group(2) or None
    return nums, pre


def ver_gt(a: str, b: str) -> bool:
    """比较 a 是否比 b 新。完整 SemVer 语义，解析失败返回 False（不把未知格式当最新）。"""
    na, pa = _ver_parts(a)
    nb, pb = _ver_parts(b)
    if na is None and nb is None:
        return False
    if na is None:        # a 不可解析（如 nightly）→ 不算更新
        return False
    if nb is None:        # 本地不可解析，远端可解析 → 视为有更新
        return True
    # 数字段逐段比较（不截断）
    n = max(len(na), len(nb))
    ta = na + (0,) * (n - len(na))
    tb = nb + (0,) * (n - len(nb))
    if ta != tb:
        return ta > tb
    # 数字段相同：预发布版本低于正式版；同为预发布时按字典序比较
    if pa is None and pb is None:
        return False
    if pa is None and pb is not None:
        return True          # a 是正式版，b 是预发布 → a 更新
    if pa is not None and pb is None:
        return False
    return _pre_key(pa) > _pre_key(pb)


def _pre_key(pre: str):
    """预发布标识排序键：数字段按数值、字母段按字典序，数字段排在字母段之前。

    直接比字符串会把 beta.10 判成比 beta.2 旧（"1" < "2"），于是 rc.10 永远不提示。
    """
    out = []
    for part in re.split(r"[._-]", pre or ""):
        if part.isdigit():
            out.append((0, int(part), ""))
        else:
            out.append((1, 0, part.lower()))
    return out




def short(s: str, n: int = 160) -> str:
    s = (s or "").replace("\r", "").strip()
    s = re.sub(r"\s*\n\s*", " ", s)
    return s if len(s) <= n else s[: n - 1] + "…"


# ==================================================================== 数据模型

def dir_size(path: str, max_files: int = 30000, excl=None) -> int:
    """统计程序目录体积（跳过 .git；排除了的文件夹也不统计）。"""
    total = 0
    n = 0
    try:
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__")]
            if excl is not None:
                dirnames[:] = excl.prune(dirpath, dirnames)
            for fn in filenames:
                try:
                    total += os.path.getsize(os.path.join(dirpath, fn))
                except Exception:
                    pass
                n += 1
                if n >= max_files:
                    return total
    except Exception:
        pass
    return total




@dataclass
class Item:
    key: str
    name: str
    kind: str                     # git | release
    path: str
    repo: str = ""
    status: str = "unknown"       # update | latest | error | skip | skipped | unbound | choose | running
    local: str = ""
    remote: str = ""
    detail: str = ""
    notes: str = ""                # 更新日志正文（release notes 或 commit 列表）
    notes_url: str = ""
    published: str = ""
    local_size: int = 0            # 本地目录体积（排序用）
    local_manual: bool = False           # 版本号是否由用户手动标记
    skipped_ver: str = ""          # 用户选择「跳过此版本」时记下的远端版本号
    asset: str = ""
    asset_size: int = 0
    asset_digest: str = ""          # GitHub 提供的 sha256（若有），用于下载后校验内容可信性
    asset_regex: str = ""           # 用户/内置的「下载文件筛选」正则
    asset_pick: str = ""            # 用户从弹窗里选中的文件名（优先级高于自动规则）
    asset_options: list = field(default_factory=list)   # 多候选时给弹窗用的清单
    download_url: str = ""
    checksum_url: str = ""         # release 配套校验文件（*.md5 / checksums.txt），下载后核实
    anchor: str = ""
    subdir: str = ""             # 版本文件/锚点所在子目录（如 launcher/app 分离程序的 "app"）；探测、更新都在该子目录内进行
    preserve: list = field(default_factory=list)
    version_spec: dict = field(default_factory=dict)
    state: str = "idle"            # idle | queued | running | done | failed
    scanned: bool = False          # 是否已完成本次检查
    scanning: bool = False         # 本次检查正在进行（列表显示「检查中」而不是「待检查」）
    updated_at: str = ""           # 上次通过本程序更新成功的时间（排序用）
    mode: str = ""                 # 实际生效的安装策略（单程序覆盖 > 全局默认）
    mode_over: bool = False        # 该策略是不是单独为这个程序设的
    progress: float = 0.0
    message: str = ""
    error: str = ""
    archived: str = ""            # 备份路径

    def to_dict(self) -> dict:
        return self.__dict__.copy()


# ==================================================================== 扫描

# 状态归类：界面标题、托盘提示、完成提示、摘要必须用同一套口径，
# 否则会出现「首页说 3 个需要处理、托盘说全部已最新」这种自相矛盾。
PROBLEM_STATUS = ("error", "skip", "unbound", "choose")


def item_counts(items) -> tuple[int, int]:
    """返回 (可更新数, 需要处理数)。

    - 可更新：status == update，或状态未知但已经扫过（拿不到远端版本）
    - 需要处理：检查失败 / 本地有改动 / 未绑定仓库 / 待选择安装包
    两者互不包含：「待选择」不是可更新（还没决定装哪个），但必须算需要处理。
    """
    upd = 0
    prob = 0
    for it in items or ():
        st = getattr(it, "status", "")
        if st == "update" or (st == "unknown" and getattr(it, "scanned", False)):
            upd += 1
        if st in PROBLEM_STATUS:
            prob += 1
    return upd, prob


class Engine:
    """扫描 / 更新引擎。所有耗时操作都可取消，并通过回调上报进度。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.proxy = self.resolve_proxy()
        self.mirror = None
        self._mirror_lock = threading.Lock()
        # 扫描是多线程的，自愈过期版本标记时会从 worker 线程写 config，
        # 和主线程「手动标记版本 / 保存设置」串行化，避免并发写覆盖。
        self._cfg_lock = threading.Lock()
        self.cancel = threading.Event()
        self._target_locks: dict[str, threading.Lock] = {}
        self._target_locks_guard = threading.Lock()
        self.records = self._load_records()

    def _user_map(self, key: str) -> dict:
        """取用户数据字典（install_mode_map / preserve_map / manual_versions）。

        配置经 _normalize 加载时已清洗成 dict，但文件被手改/损坏可能变成其他真值，
        `or {}` 兜不住非 dict（字符串/数字），直接 .get() 会崩。这里统一判类型，
        与 resolve_proxy 的 isinstance 防御风格一致。
        """
        v = self.cfg.get(key)
        return v if isinstance(v, dict) else {}

    def _user_map_or_set(self, key: str) -> dict:
        """取用户数据字典；非 dict 时置空 dict 直接修复（写入侧）。"""
        v = self.cfg.get(key)
        if not isinstance(v, dict):
            v = self.cfg[key] = {}
        return v

    def _lock_for(self, path: str) -> threading.Lock:
        """按规范化目标路径取锁，更新与撤销对同一目录互斥，防止并发删除/复制出混合版本。"""
        key = os.path.normcase(os.path.realpath(path))
        with self._target_locks_guard:
            return self._target_locks.setdefault(key, threading.Lock())

    def _record_key(self, it) -> str:
        """记录键：显示名 + 路径哈希，避免不同根目录下的同名程序互相污染 records。"""
        ph = hashlib.sha256(os.path.normcase(os.path.realpath(it.path)).encode("utf-8")).hexdigest()[:10]
        return f"{it.name}@{ph}"

    # ---------- 代理 ----------
    def resolve_proxy(self) -> str | None:
        """按设置返回代理地址：自动探测 / 手动填写 / 不使用。"""
        pc = self.cfg.get("proxy") or {}
        if not isinstance(pc, dict):
            pc = {}
        mode = pc.get("mode", "auto")
        if mode == "off":
            return None
        if mode == "manual":
            url = (pc.get("url") or "").strip()
            if not url:
                return None
            if "://" not in url:
                url = "http://" + url
            return url
        return detect_proxy(self.cfg.get("proxy_ports", []))

    def refresh_proxy(self) -> str | None:
        """设置页改了代理配置后重新计算。"""
        self.proxy = self.resolve_proxy()
        return self.proxy

    # ---------- 手动标记的本地版本 ----------
    def manual_version(self, name: str) -> str:
        mv = self._user_map("manual_versions")
        return str(mv.get((name or "").lower(), "") or "")

    def set_manual_version(self, name: str, ver: str) -> None:
        key = (name or "").lower()
        if not key:
            return
        with self._cfg_lock:
            mv = self._user_map_or_set("manual_versions")
            if str(ver or "").strip():
                mv[key] = str(ver).strip()
            else:
                mv.pop(key, None)
            try:
                save_config(self.cfg)
            except Exception:
                pass

    # ---------- 跳过此版本 ----------
    def skipped_version(self, it) -> str:
        """该程序当前被跳过的版本号；没有则返回空串。

        存在 records["skipped"]（按记录键存远端版本号），不写进 config：
        跳过只是对某一次发布的临时选择，换了新版本就自动失效。
        """
        sk = self.records.get("skipped")
        if not isinstance(sk, dict):
            return ""
        return str(sk.get(self._record_key(it), "") or "")

    def skip_version(self, it, version: str = "") -> str:
        """记录「跳过此版本」：该版本发布期间不再提示更新，返回被跳过的版本号。"""
        ver = str(version or it.remote or "").strip()
        if not ver:
            return ""
        sk = self.records.get("skipped")
        if not isinstance(sk, dict):
            sk = self.records["skipped"] = {}
        sk[self._record_key(it)] = ver
        it.skipped_ver = ver
        it.status = "skipped"
        it.message = ""
        it.detail = f"已跳过此版本（{ver}），发布新版本后会再次提示"
        try:
            self.save_records(update_last_scan=False)
        except Exception:
            pass
        return ver

    def unskip_version(self, it) -> str:
        """取消「跳过此版本」，并按本地/远端版本重新判定状态；返回被取消的版本号。"""
        rk = self._record_key(it)
        sk = self.records.get("skipped")
        removed = ""
        if isinstance(sk, dict):
            removed = str(sk.pop(rk, "") or "")
            if removed:
                try:
                    self.save_records(update_last_scan=False)
                except Exception:
                    pass
        it.skipped_ver = ""
        if it.status == "skipped":
            self._status_from_versions(it)
        return removed

    def _status_from_versions(self, it) -> None:
        """不联网、只按 local / remote / 已探测到的安装包候选重新判定状态。

        与 _scan_release 末尾的分支口径保持一致（多安装包待选、版本未知、
        可更新、已最新），供「取消跳过」与快照纠错复用。
        """
        remote = str(it.remote or "").strip()
        local = str(it.local or "").strip()
        if not remote:
            it.status = "unknown"
            it.detail = "已取消跳过此版本，点「重新检查」获取最新版本"
            return
        pattern = it.asset_regex or (it.version_spec or {}).get("asset_regex", "")
        need_choose = (bool(it.asset_options) and not pattern and not it.asset_pick
                       and (not local or ver_gt(remote, local)))
        if need_choose:
            it.status = "choose"
            it.detail = f"{remote} 有多个安装包，右键选择要下载的文件"
            return
        if not local:
            it.status = "unknown"
            it.detail = f"本地版本未知，最新 {remote}（可直接更新）"
            return
        if ver_gt(remote, local):
            it.status = "update"
            it.detail = f"{local} → {remote}"
        elif ver_gt(local, remote):
            it.status = "latest"
            it.detail = f"{local} 已比最新发布 {remote} 新（远端未提供此版本的更新）"
        else:
            it.status = "latest"
            it.detail = f"{local}（最新 {remote}）"

    # ---------- 记录 ----------
    @property
    def records_path(self) -> str:
        return os.path.join(config_dir(), "records.json")

    def _load_records(self) -> dict:
        out = {"versions": {}, "update_times": {}, "last_scan": "", "skipped": {}}
        path = self.records_path
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                out.update(data)
        except Exception:
            # 解析失败可能是上次非原子写留下半截文件；保留副本便于排查，不再静默当空
            try:
                if os.path.exists(path):
                    shutil.copyfile(path, path + ".corrupt")
            except Exception:
                pass
        # 旧文件可能缺键，后面都是直接 self.records["versions"][name] 索引
        for k, v in (("versions", {}), ("update_times", {}), ("last_scan", ""),
                     ("skipped", {})):
            if not isinstance(out.get(k), type(v)):
                out[k] = v
        return out

    def save_records(self, update_last_scan: bool = True) -> None:
        # 原子写：先写临时文件再替换，避免崩溃/磁盘满留下空文件或混合 JSON。
        # 更新线程写版本、界面线程写快照，固定 .tmp 名会互相截断 → 加锁 + pid 命名。
        # 目标路径只解析一次并贯穿到 os.replace：临时文件与目标必须同目录同磁盘，
        # 否则 replace 抛 WinError 17（跨盘移动）。
        with _RECORDS_LOCK:
            target = self.records_path
            if update_last_scan:
                self.records["last_scan"] = time.strftime("%Y-%m-%d %H:%M:%S")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            tmp = "%s.%d.tmp" % (target, os.getpid())
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.records, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, target)
            except Exception:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                raise

    # ---------- 每日流程 ----------
    def daily_pending(self) -> bool:
        """今天的准备流程（内置测速 → 拉节点 → 全量测速）是否还没跑完。"""
        st = daily_state(self.cfg)
        return not all(st.get(k) for k in ("builtin", "nodes", "ranked"))

    def scan_pending(self) -> bool:
        """今天是否还没检查过更新：启动/定时自动检查都用它做闸门。"""
        return str(daily_state(self.cfg).get("scan") or "")[:10] != _today()

    def mark_scan_done(self) -> None:
        st = daily_state(self.cfg)
        st["scan"] = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            save_config(self.cfg)
        except Exception:
            pass

    def daily_bootstrap(self, progress=None) -> dict:
        """每天一次：① 测内置加速地址 ② 拉取项目加速地址 ③ 全量测速。

        顺序不能颠倒：② 拉节点要用 ① 里跑通的加速地址去转发 GitHub 原始链接，
        ③ 才能把刚抓到的节点一起测排名。整个流程按日期记在 mirrors.daily 上，
        当天跑过就直接跳过，所以开多少次程序都只执行一遍。

        v1.6.10：① 和 ③ 受「每天自动测速一次」控制，② 受「社区加速节点」控制。
        哪个开关关了就只跳过对应那一步，其余步骤照常，最后的检查更新始终执行；
        被跳过的步骤也记「今天已处理」，改动开关时由设置页清标记让它立刻生效。
        """
        def rep(msg):
            if progress:
                try:
                    progress(msg)
                except Exception:
                    pass

        with self._mirror_lock:
            st = daily_state(self.cfg)
            mcfg = self.cfg.setdefault("mirrors", {})
            # 两个网络页开关各管各的步骤：关掉「每天自动测速一次」跳过 ①③，
            # 关掉「社区加速节点」跳过 ②；只跳过被关的那一步，其余照常，
            # 最后检查更新始终执行。被跳过的步骤也记「今天已处理」。
            probe_on = bool(mcfg.get("daily_check", True))
            nodes_on = bool(mcfg.get("auto_nodes", True))

            def mark(key: str) -> None:
                st[key] = time.strftime("%Y-%m-%d %H:%M:%S")
                try:
                    save_config(self.cfg)
                except Exception:
                    pass

            if not st.get("builtin"):
                if probe_on:
                    rep("测速内置加速地址…")
                    builtin = mirror_list(self.cfg)
                    ranked = probe_mirrors(builtin, per_timeout=4)
                    ms_map = {u.rstrip("/"): ms for ms, u in ranked}
                    merged, seen = [], set()
                    for u in builtin:
                        key = u.rstrip("/")
                        seen.add(key)
                        merged.append([int(ms_map.get(key, -1)), u])
                    # 社区节点这一轮还没测，先把旧排名里剩下的保留下来（下次全量会覆盖）
                    for row in (mcfg.get("ranking") or []):
                        if isinstance(row, (list, tuple)) and len(row) >= 2:
                            key = str(row[1]).rstrip("/")
                            if key and key not in seen:
                                seen.add(key)
                                try:
                                    merged.append([int(row[0]), row[1]])
                                except Exception:
                                    continue
                    mcfg["ranking"] = merged
                    mcfg["ranking_sig"] = candidate_signature(all_mirror_candidates(self.cfg))
                    best = sorted([r for r in merged if r[0] >= 0], key=lambda r: r[0])
                    mcfg["chosen"] = best[0][1] if best else ""
                    self.mirror = mcfg["chosen"] or None
                else:
                    rep("内置加速地址测速已关闭，跳过")
                mark("builtin")
            if not st.get("nodes"):
                if nodes_on:
                    rep("拉取项目加速地址…")
                    try:
                        self.sync_nodes(force=False)
                    except Exception:
                        pass
                else:
                    rep("社区节点同步已关闭，跳过")
                mark("nodes")
            if not st.get("ranked"):
                if probe_on:
                    rep("测速全部加速地址…")
                    ranked = []
                    try:
                        ranked, _ = self._probe_daily(force=True)
                        self.mirror = ranked[0][1] if ranked else ""
                    except Exception:
                        pass
                    # 一个能用的线路都没有（比如此时断网）就先不算完成，
                    # 下次手动检查/重启还会再试一遍，而不是整天都用空排名
                    if ranked or not all_mirror_candidates(self.cfg):
                        mark("ranked")
                else:
                    rep("全部加速地址测速已关闭，跳过")
                    mark("ranked")
            return dict(st)

    # ---------- 上次检查快照 ----------
    SNAP_FIELDS = ("status", "local", "remote", "detail", "published", "local_manual",
                   "local_size", "asset", "asset_size", "asset_digest", "download_url",
                   "anchor", "updated_at", "notes", "notes_url", "asset_options",
                   "skipped_ver")

    def save_snapshot(self, items) -> None:
        """把本次检查结果存下来：当天不再重复联网时，界面仍显示上次的结论。"""
        snap = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "items": {}}
        for it in items:
            snap["items"][it.key] = {k: getattr(it, k, None) for k in self.SNAP_FIELDS}
        self.records["snapshot"] = snap
        try:
            self.save_records(update_last_scan=False)
        except Exception:
            pass

    def apply_snapshot(self, items) -> int:
        """把上次检查结果套回新收集的列表（不联网），返回命中数量。

        更新成功后 ``records.versions`` 才是最权威的「已安装版本」，但快照可能还没
        刷新（更新流程不重扫；且当天扫描闸门已满足时启动不会重扫）。若发现记录版本
        比快照里的本地版本新，说明快照过期——以记录为准纠正状态，并把刚装好的新版
        从「待更新」改回「已最新」，纠正过的项会立刻回写快照，避免重启后又误报。
        """
        rows = (self.records.get("snapshot") or {}).get("items") or {}
        hit = 0
        changed = False
        for it in items:
            row = rows.get(it.key)
            if not isinstance(row, dict):
                continue
            for k in self.SNAP_FIELDS:
                if k in row:
                    setattr(it, k, row[k])
            rec = str(self.records["versions"].get(self._record_key(it), "") or "").strip()
            snap_local = str(row.get("local") or "").strip()
            if rec and snap_local and ver_gt(rec, snap_local):
                it.local = rec
                it.local_manual = False
                rem = str(row.get("remote") or "").strip()
                # 记录版本 ≥ 快照里记录的最新版：确实已更新，改成最新；
                # 记录版本反而比快照 remote 还新（更不可能有待更新）
                if not rem or not ver_gt(rem, rec):
                    it.status = "latest"
                    it.detail = f"{rec}（最新 {rem or rec}）"
                changed = True
            # 快照说「已跳过此版本」，但跳过记录已被取消或指向别的版本：
            # 不能继续显示「已跳过」，按版本重新判定，避免离线启动误报。
            if it.status == "skipped":
                sk = self.skipped_version(it)
                if not sk or sk != str(it.remote or "").strip():
                    it.skipped_ver = sk if sk == str(it.remote or "").strip() else ""
                    self._status_from_versions(it)
                    changed = True
            it.scanned = True
            hit += 1
        if changed:
            try:
                self.save_snapshot(items)
            except Exception:
                pass
        return hit

    # ---------- 镜像 ----------
    def mirrors(self) -> list:
        """全部候选（手动列表 + 社区节点），按当天测速结果排序。"""
        return sort_by_ranking(self.cfg, all_mirror_candidates(self.cfg))

    def top_mirrors(self, n: int = 6) -> list:
        """API 查询只试最快的几个，避免几十个节点把总时限耗光。"""
        return self.mirrors()[:n]

    def sync_nodes(self, force: bool = False) -> tuple:
        """每天同步一次社区加速节点；同步成功后让排名失效以便重测。

        抓取节点本身也走 GitHub，所以把「按测速排序的最快线路」（含上次抓到的
        社区节点）传进去做转发，用户不开本地加速也能更新列表。
        """
        nodes, err, did = sync_nodes(self.cfg, self.proxy,
                                     self.top_mirrors(8), force=force)
        if did and not err:
            self.cfg.setdefault("mirrors", {})["ranking_sig"] = ""
        return nodes, err, did

    def _probe_daily(self, force: bool = False) -> tuple:
        """返回 (成功的 [(毫秒, 地址)], 完整排名含未响应项)。每天测一次。"""
        mcfg = self.cfg.setdefault("mirrors", {})
        # 节点每天抓一次；抓到新节点会让下面的指纹变化，从而触发重新测速
        self.sync_nodes(force=False)
        cands = all_mirror_candidates(self.cfg)
        sig = candidate_signature(cands)
        today = time.strftime("%Y-%m-%d")
        fresh = str(mcfg.get("last_check") or "")[:10] == today
        reuse = (not force and mcfg.get("ranking")
                 and ((fresh and sig == mcfg.get("ranking_sig"))
                      or not mcfg.get("daily_check", True)))
        if reuse:
            rank = mirror_ranking(self.cfg)
            ranked = sorted([(ms, u) for u, ms in rank.items() if ms >= 0],
                            key=lambda x: (x[0], x[1]))
            return ranked, list(mcfg["ranking"])
        ranked = probe_mirrors(cands, per_timeout=4)
        ok = {u.rstrip("/") for _, u in ranked}
        full = [[int(ms), u] for ms, u in ranked]
        full += [[-1, u] for u in cands if u.rstrip("/") not in ok]
        mcfg["ranking"] = full
        mcfg["ranking_sig"] = sig
        mcfg["last_check"] = time.strftime("%Y-%m-%d %H:%M:%S")
        mcfg["chosen"] = ranked[0][1] if ranked else ""
        try:
            save_config(self.cfg)
        except Exception:
            pass
        return ranked, full

    def ensure_mirror(self, force: bool = False) -> str | None:
        """下载/扫描前调用：确保当天已有测速结果，返回最快线路。"""
        with self._mirror_lock:
            mcfg = self.cfg.setdefault("mirrors", {})
            fresh = str(mcfg.get("last_check") or "")[:10] == time.strftime("%Y-%m-%d")
            sig = candidate_signature(all_mirror_candidates(self.cfg))
            if (not force and self.mirror is not None and fresh
                    and sig == mcfg.get("ranking_sig")):
                return self.mirror or None
            ranked, _ = self._probe_daily(force=force)
            self.mirror = ranked[0][1] if ranked else ""
            return self.mirror or None

    def measure_mirrors(self) -> list:
        """设置页「立即测速」：强制重测全部候选，返回 [(毫秒, 镜像)]。"""
        with self._mirror_lock:
            ranked, _ = self._probe_daily(force=True)
            self.mirror = ranked[0][1] if ranked else ""
            return ranked

    # ---------- 程序映射 ----------
    def program_map(self) -> dict:
        """文件夹名(小写) → 程序定义。预置 + 用户在设置里自定义/绑定的。"""
        m = {}
        for p in BUILTIN_PROGRAMS:
            m[p["match"].lower()] = dict(p)
        for p in self.cfg.get("programs", []):
            key = (p.get("match") or p.get("name") or "").lower()
            if not key:
                continue
            base = dict(m.get(key, {}))
            base.update(p)
            base.setdefault("preserve", [])
            m[key] = base
        return m

    # ---------- 收集待扫描对象 ----------
    def collect(self, progress=None) -> list[Item]:
        items: list[Item] = []
        prog = self.program_map()
        for root in self.cfg.get("roots", []):
            if not root.get("enabled", True):
                continue
            base = root.get("path", "")
            if not base or not os.path.isdir(base):
                continue
            excl = Excludes(base, root.get("exclude", []))
            depth = int(root.get("depth", 4))
            # 1) git 仓库
            for repo in find_git_repos(base, excl, depth):
                rel = os.path.relpath(repo, base)
                items.append(Item(key="git:" + repo, name=os.path.basename(repo), kind="git",
                                  path=repo, detail=f"{os.path.basename(base)}\\{rel}"))
            # 2) Release 候选（根目录下一层的程序文件夹）
            for cand in find_program_dirs(base, excl):
                if os.path.isdir(os.path.join(cand, ".git")):
                    continue
                name = os.path.basename(cand)
                spec = prog.get(name.lower())
                if not spec:
                    spec = self.sniff_program(cand)
                it = Item(key="release:" + cand, name=name, kind="release", path=cand,
                          repo=(spec or {}).get("repo") or "",
                          anchor=(spec or {}).get("anchor") or guess_anchor(cand),
                          subdir=(spec or {}).get("subdir")
                                 or ((spec or {}).get("version") or {}).get("subdir")
                                 or "",
                          preserve=self.preserve_for(name, spec or {}),
                          version_spec=(spec or {}).get("version") or guess_version_spec(cand),
                          asset_regex=(spec or {}).get("asset_regex") or "",
                          asset_pick=(spec or {}).get("asset_pick") or "")
                it.repo = (spec or {}).get("repo") or ""
                if not it.repo:
                    it.repo = sniff_repo(cand)
                if not it.repo:
                    it.status = "unbound"
                    it.detail = "未识别到 GitHub 仓库，可在「程序」里手动绑定"
                # launcher/app 自动识别：用户自定义/内置 spec 没写 subdir、但根目录的
                # anchor 在常见子目录里存在时（如 BetterPetitPlanet 的 app\Main.exe），
                # 自动把探测目录指向子目录——这样用户旧配置也无脑吃到修复，
                # 扫描读到的是主程序版本而非 launcher 的旧版本号。
                if not it.subdir and it.anchor:
                    sub = _auto_subdir(cand, it.anchor)
                    if sub:
                        it.subdir = sub
                        vs = it.version_spec or {}
                        if vs.get("type") == "exe" and not vs.get("subdir"):
                            vs["subdir"] = sub
                            it.version_spec = vs
                it.mode = self.install_mode_for(name)
                it.mode_over = bool(self._user_map("install_mode_map").get(name.lower()))
                items.append(it)
        return items

    def _excl_for(self, path: str):
        """某路径所属检查目录的排除规则（扫描时每项都要用，按目录缓存）。"""
        root = self.owner_root(path) or {}
        base = root.get("path") or ""
        if not base:
            return None
        sig = (os.path.normcase(os.path.abspath(base)),
               tuple(str(e) for e in (root.get("exclude") or [])))
        cache = getattr(self, "_excl_cache", None)
        if cache is None:
            cache = self._excl_cache = {}
        hit = cache.get(sig[0])
        if hit and hit[0] == sig[1]:
            return hit[1]
        ex = Excludes(base, root.get("exclude") or [])
        if len(cache) > 32:
            cache.clear()
        cache[sig[0]] = (sig[1], ex)
        return ex

    def preserve_for(self, name: str, spec: dict) -> list:
        """某程序更新时要保留的文件夹名：单程序自定义优先，否则用全局列表。"""
        custom = self._user_map("preserve_map").get((name or "").lower())
        if custom and custom.get("custom"):
            base = list(custom.get("list") or [])
        else:
            base = list(self.cfg.get("preserve", DEFAULT_PRESERVE))
        for extra in (spec.get("preserve") or []):
            if extra not in base:
                base.append(extra)
        return base

    def set_preserve_map(self, name: str, names: list | None) -> None:
        """写入单程序的保留列表；names 为 None 表示改回跟随全局。"""
        pm = self._user_map_or_set("preserve_map")
        key = (name or "").lower()
        if not key:
            return
        if names is None:
            pm.pop(key, None)
        else:
            pm[key] = {"custom": True, "list": [str(x) for x in names if str(x).strip()]}
        try:
            save_config(self.cfg)
        except Exception:
            pass

    @staticmethod
    def clear_download_cache(it) -> int:
        """清掉某程序的下载缓存（整包和所有 .part 断点），供手动强制重下使用。"""
        cache_dir = os.path.join(config_dir(), "dlcache")
        if not os.path.isdir(cache_dir):
            return 0
        prefix = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{it.name}_")
        removed = 0
        try:
            for fn in os.listdir(cache_dir):
                if not fn.startswith(prefix):
                    continue
                p = os.path.join(cache_dir, fn)
                if os.path.isfile(p):
                    os.remove(p)
                    removed += 1
        except Exception:
            pass
        return removed

    def install_mode_for(self, name: str) -> str:
        """某程序更新时实际使用的策略：单程序覆盖优先，否则用全局默认。"""
        override = self._user_map("install_mode_map").get((name or "").lower())
        if override in INSTALL_MODES:
            return override
        g = (self.cfg.get("update") or {}).get("install_mode", DEFAULT_INSTALL_MODE)
        return g if g in INSTALL_MODES else DEFAULT_INSTALL_MODE

    def set_install_mode(self, name: str, mode: str) -> None:
        """写入单程序的更新策略；mode 为空或非法表示改回跟随全局。"""
        key = (name or "").lower()
        if not key:
            return
        mm = self._user_map_or_set("install_mode_map")
        if mode in INSTALL_MODES:
            mm[key] = mode
        else:
            mm.pop(key, None)
        try:
            save_config(self.cfg)
        except Exception:
            pass

    def delete_policy_for(self, name: str) -> str:
        """某程序更新时旧文件的删除方式：单程序覆盖优先，否则用全局默认。"""
        override = self._user_map("delete_policy_map").get((name or "").lower())
        if override in DELETE_POLICIES:
            return override
        g = (self.cfg.get("update") or {}).get("delete_policy", DEFAULT_DELETE_POLICY)
        return g if g in DELETE_POLICIES else DEFAULT_DELETE_POLICY

    def set_delete_policy(self, name: str, policy: str) -> None:
        """写入单程序的删除方式；policy 为空或非法表示改回跟随全局。"""
        key = (name or "").lower()
        if not key:
            return
        dm = self._user_map_or_set("delete_policy_map")
        if policy in DELETE_POLICIES:
            dm[key] = policy
        else:
            dm.pop(key, None)
        try:
            save_config(self.cfg)
        except Exception:
            pass

    # ---------- 排除文件夹 ----------
    def owner_root(self, path: str) -> dict | None:
        """找出某个路径属于哪个检查根目录（最长前缀匹配）。"""
        best, best_len = None, -1
        target = os.path.normpath(path).lower()
        for root in self.cfg.get("roots", []):
            rp = os.path.normpath(root.get("path", "") or "").lower()
            if rp and (target == rp or target.startswith(rp.rstrip("\\") + "\\")) and len(rp) > best_len:
                best, best_len = root, len(rp)
        return best

    def exclude_entry(self, path: str) -> str:
        """把路径转成排除项：根目录下的直接子文件夹用名字，更深的用相对路径。"""
        root = self.owner_root(path)
        base = (root or {}).get("path", "")
        if base:
            try:
                rel = os.path.relpath(path, base)
                if rel and not rel.startswith(".."):
                    return rel.replace("/", "\\")
            except Exception:
                pass
        return os.path.basename(path.rstrip("\\/"))

    def exclude_path(self, path: str) -> tuple[bool, str]:
        """把一个文件夹加入所属根目录的排除列表并保存配置。"""
        root = self.owner_root(path)
        if not root:
            return False, "该文件夹不在任何检查目录内"
        base = root.get("path", "")
        entry = self.exclude_entry(path)
        low = normalize_exclude(entry, base)
        excl = root.setdefault("exclude", [])
        olds = [normalize_exclude(e, base) for e in excl]
        if low in olds:
            return False, f"「{entry}」已经在排除列表里了"
        # 已经被上级排除项覆盖：再单独排一次子文件夹没有意义
        if Excludes(base, excl).hit(path):
            return False, f"「{entry}」已被上级排除项覆盖（排除本来就含全部子文件夹）"
        excl.append(entry)
        try:
            save_config(self.cfg)
        except Exception:
            pass
        return True, entry

    def include_path(self, path: str) -> bool:
        """把文件夹从排除列表移除。"""
        root = self.owner_root(path)
        if not root:
            return False
        base = root.get("path", "")
        low = normalize_exclude(self.exclude_entry(path), base)
        before = len(root.get("exclude", []))
        root["exclude"] = [e for e in root.get("exclude", [])
                           if normalize_exclude(e, base) != low]
        if len(root["exclude"]) != before:
            try:
                save_config(self.cfg)
            except Exception:
                pass
            return True
        return False

    def sniff_program(self, path: str) -> dict:
        repo = sniff_repo(path)
        if not repo:
            return {}
        anchor, vspec = _guess_with_subdir(path)
        return {"name": os.path.basename(path), "match": os.path.basename(path), "repo": repo,
                "anchor": anchor, "version": vspec}

    # ---------- 扫描单个对象 ----------
    def scan_item(self, it: Item) -> Item:
        rk = self._record_key(it)
        it.updated_at = (self.records.get("update_times") or {}).get(rk, "")
        if not it.local_size:
            it.local_size = dir_size(it.path, excl=self._excl_for(it.path))
        try:
            res = self._scan_git(it) if it.kind == "git" else self._scan_release(it)
        except Exception as e:
            it.status = "error"
            it.error = f"{type(e).__name__}: {e}"
            it.detail = short(str(e), 120)
            res = it
        res.scanned = True
        return res

    def _scan_git(self, it: Item) -> Item:
        repo = it.path
        ok, how, err = self._git_fetch(repo)
        if not ok:
            it.status = "error"
            it.error = err
            it.detail = "网络/代理不可用：" + short(err, 90)
            return it
        branch = (git(repo, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout or "").strip() or "HEAD"
        up = git(repo, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"])
        if up.returncode == 0:
            uref = "@{u}"
        else:
            uref = f"origin/{branch}"
            if git(repo, ["rev-parse", "--verify", uref]).returncode != 0:
                it.status = "error"
                it.detail = f"分支 {branch} 没有可用的上游"
                return it
        # 关键命令必须检查返回码：rev-list 失败时 stdout 为空，int("" or 0)=0 会误判成 latest
        rl = git_checked(repo, ["rev-list", "--count", f"HEAD..{uref}"])
        if rl is None:
            it.status = "error"
            it.detail = "统计落后提交失败"
            return it
        behind = int((rl.stdout or "").strip() or 0)
        ra = git_checked(repo, ["rev-list", "--count", f"{uref}..HEAD"])
        ahead = int((ra.stdout or "").strip() or 0) if ra is not None else 0
        it.local = (git(repo, ["rev-parse", "--short", "HEAD"]).stdout or "").strip()
        it.remote = (git(repo, ["rev-parse", "--short", uref]).stdout or "").strip()
        it.detail = f"{branch} · {how}" + (f" · 本地领先 {ahead}" if ahead else "")
        it.repo = origin_slug(repo)
        # 不论有没有更新都记下远端最新一次提交的日期，供「最近发布 / 最早发布」排序。
        # 以前只在「有更新」时赋值，已是最新的一大半 Git 程序没有日期，按发布时间排全乱。
        it.published = (git(repo, ["log", "-1", "--format=%ad", "--date=short", uref]).stdout or "").strip()
        if behind == 0:
            it.status = "latest"
            return it
        st = git_checked(repo, ["status", "--porcelain"])
        dirty = (st.stdout or "").strip() if st is not None else ""
        it.status = "update"
        it.detail = f"落后 {behind} 个提交 · {branch}"
        it.message = f"落后 {behind} 个提交"
        it.notes = self._git_changelog(repo, uref, limit=20)
        if dirty:
            it.status = "skip"
            it.detail = f"落后 {behind} 个提交，但本地有未提交改动"
        return it

    def _git_changelog(self, repo: str, uref: str, limit: int = 20) -> str:
        r = git(repo, ["log", f"-{limit}", "--date=short",
                       "--pretty=format:%ad  %s", f"HEAD..{uref}"])
        lines = [l.strip() for l in (r.stdout or "").splitlines() if l.strip()]
        return "\n".join(lines)

    def _scan_release(self, it: Item) -> Item:
        if it.status == "unbound" or not it.repo:
            it.status = "unbound"
            return it
        prox = self.proxy
        errs: list = []
        premark = ""
        token = str(self.cfg.get("github_token") or "").strip()
        allow_pre = bool((self.cfg.get("update") or {}).get("prerelease", False))
        latest = None
        if allow_pre:
            # 预发布版本通道（v1.6.57）：直接查发布列表，把 pre-release 也当作候选，
            # 正式版与预发布版一起按发布时间取最新
            rels_errs: list = []
            rels = http_json(f"https://api.github.com/repos/{it.repo}/releases?per_page=30",
                             prox, self.top_mirrors(6), deadline=time.time() + 45,
                             err_out=rels_errs, token=token,
                             validate=lambda d: isinstance(d, list))
            if rels is None:
                it.status = "error"
                if "HTTP 404" in rels_errs:
                    if token:
                        it.detail = (f"查询 {it.repo} 失败：仓库不存在，或当前 Token "
                                     "无权访问该私有仓库（GitHub 返回 404）")
                    else:
                        it.detail = (f"查询 {it.repo} 失败：仓库不存在"
                                     "（私有仓库需填写有权限的 Token）")
                elif "MIRROR404" in rels_errs:
                    it.detail = (f"查询 {it.repo} 失败：加速镜像返回 404，且无法直连"
                                 " GitHub 官方接口（可能仓库不存在，或当前网络访问不了"
                                 " api.github.com；可在设置里点「检测有效性」确认）")
                elif "响应格式异常" in rels_errs:
                    it.detail = "发布列表格式异常（镜像返回了非预期内容）"
                else:
                    it.detail = f"查询 {it.repo} 失败（网络不可达或全部线路超时）"
                return it
            if not isinstance(rels, list):
                rels = []
            rels = [r for r in rels if isinstance(r, dict)]
            if not rels:
                it.status = "error"
                it.detail = (f"{it.repo} 没有任何 Release 发布"
                             "（可能只提供 Git 源码/标签，或尚未发版）")
                return it
            latest = pick_release(rels, allow_pre=True)
            if latest is None:
                it.status = "error"
                it.detail = "该仓库只有草稿，未纳入检查"
                return it
            if latest.get("prerelease"):
                premark = "　· 预发布版"
        else:
            latest = http_json(f"https://api.github.com/repos/{it.repo}/releases/latest", prox,
                               self.top_mirrors(6), deadline=time.time() + 45, err_out=errs,
                               token=token,
                               validate=lambda d: isinstance(d, dict)
                               and bool(str(d.get("tag_name") or "").strip()))
        if not allow_pre and not latest:
            # latest 404 不一定是「官方直连」才拿得到：直连 api.github.com 不通时，
            # 镜像返回的 404（MIRROR404）同样要触发 /releases 列表回退，否则
            # 全是预发布版的仓库（MaaPetit 类）会被误判成「网络不可达」。
            if "HTTP 404" in errs or "MIRROR404" in errs:
                # latest 接口对「全是预发布版」的仓库返回 404（MaaPetit 这类 bot 发布流），
                # 回退到发布列表：正式版优先，没有正式版就取最新预发布，不再误报网络问题
                rels_errs: list = []
                rels = http_json(f"https://api.github.com/repos/{it.repo}/releases?per_page=20",
                                 prox, self.top_mirrors(6), deadline=time.time() + 45,
                                 err_out=rels_errs, token=token,
                                 validate=lambda d: isinstance(d, list))
                if rels is None:
                    it.status = "error"
                    if "HTTP 404" in rels_errs:
                        # GitHub 对「仓库不存在」与「无权访问的私有仓库」都返回 404：
                        # 不能武断写成仓库不存在，把两种情况都讲清楚；Token 状态可用
                        # 设置页「检测有效性」单独确认。
                        if token:
                            it.detail = (f"查询 {it.repo} 失败：仓库不存在，或当前 Token "
                                         "无权访问该私有仓库（GitHub 返回 404）")
                        else:
                            it.detail = (f"查询 {it.repo} 失败：仓库不存在"
                                         "（私有仓库需填写有权限的 Token）")
                    elif "MIRROR404" in rels_errs:
                        it.detail = (f"查询 {it.repo} 失败：加速镜像返回 404，且无法直连"
                                     " GitHub 官方接口（可能仓库不存在，或当前网络访问不了"
                                     " api.github.com；可在设置里点「检测有效性」确认）")
                    elif "响应格式异常" in rels_errs:
                        it.detail = "发布列表格式异常（镜像返回了非预期内容）"
                    else:
                        it.detail = f"查询 {it.repo} 失败（网络不可达或全部线路超时）"
                    return it
                if not isinstance(rels, list):
                    rels = []
                if not rels:
                    # 能正常返回空数组说明仓库可访问，只是没有任何 Release；
                    # 不要再笼统报成「仓库不存在」让用户以为自己填错仓库。
                    it.status = "error"
                    it.detail = (f"{it.repo} 没有任何 Release 发布"
                                 "（可能只提供 Git 源码/标签，或尚未发版）")
                    return it
                # 镜像偶发混入 null / 非对象元素：先滤掉，再挑正式版，
                # 否则 r.get() 会抛 AttributeError 打断整轮检查。
                rels = [r for r in rels if isinstance(r, dict)]
                if not rels:
                    it.status = "error"
                    it.detail = "发布信息格式异常（镜像返回了非预期内容）"
                    return it
                # 列表按时间倒序：先找正式版（预发布不顶掉稳定版）；一个正式版都没有
                # 才取最新的预发布——用户绑定了这个仓库就是要跟它的更新
                latest = pick_release(rels, allow_pre=False)
                if latest is None:
                    it.status = "error"
                    it.detail = "该仓库只有草稿，未纳入检查"
                    return it
                if latest.get("prerelease"):
                    premark = "　· 预发布版"
            elif errs:
                if "HTTP 401" in errs:
                    why = ("Token 无效或已过期（HTTP 401），可在设置里点「检测有效性」"
                           "确认并更换 Token")
                elif any(x in errs for x in ("HTTP 403", "HTTP 429")):
                    if token:
                        why = "HTTP 403/429 = GitHub API 限流或 Token 已失效，可在设置里换一个新 Token"
                    else:
                        why = "HTTP 403/429 = GitHub API 匿名限流（每 IP 每小时 60 次）；" \
                              "可在设置里填 GitHub Token 提到 5000 次/小时"
                elif "MIRROR404" in errs:
                    why = "加速镜像返回 404，且无法直连 GitHub 官方接口（可能仓库不存在，或当前网络访问不了 api.github.com）"
                elif "响应格式异常" in errs:
                    why = "镜像返回的不是 GitHub 发布数据（响应格式异常），" \
                          "可稍后重试或在设置里换镜像/关闭镜像"
                else:
                    why = "网络不可达或全部线路超时"
                it.status = "error"
                it.detail = f"查询 {it.repo} 失败（{why}）"
                return it
            else:
                it.status = "error"
                it.detail = f"查询 {it.repo} 失败（网络不可达或全部线路超时）"
                return it
        if not isinstance(latest, dict):
            # 镜像/代理偶尔返回非对象 JSON（错误页 / HTML）：按网络故障处理，
            # 让重试与换源接手，而不是把 TypeError 抛给界面。
            it.status = "error"
            it.error = "BadReleaseJSON"
            it.detail = "发布信息格式异常（镜像返回了非预期内容）"
            return it
        # JSON 来自镜像/代理时字段可能是 null 或数字：全部经字符串兜底，
        # 避免 tag[:10] / body.strip() / int(size) 在坏数据上抛异常打断整轮检查。
        tag = str(latest.get("tag_name") or "")
        assets = latest.get("assets") or []
        if not isinstance(assets, list):
            assets = []
        pattern = it.asset_regex or (it.version_spec or {}).get("asset_regex", "")
        picked = it.asset_pick or ""
        asset = pick_asset(assets, pattern, picked)
        cands = asset_candidates(assets)
        it.asset_options = [{"name": asset_name(a),
                             "size": asset_size(a),
                             "url": str(a.get("browser_download_url") or "")}
                            for a in cands] if len(cands) > 1 else []
        # 没指定筛选也没选过、而同一个 release 里有多份安装包 → 让用户自己挑，
        # 否则「取体积最大」很容易把 -debug/-full 之类下错
        need_choose = bool(it.asset_options) and not pattern and not picked
        it.remote = tag
        it.published = str(latest.get("published_at") or "")[:10]
        it.notes_url = str(latest.get("html_url") or "")
        it.notes = str(latest.get("body") or "").strip()
        if asset:
            it.asset = asset_name(asset)
            it.asset_size = asset_size(asset)
            it.asset_digest = str(asset.get("digest") or "").strip() or ""
            it.download_url = str(asset.get("browser_download_url") or "")
            # v1.6.64：记下 release 里配套的校验文件，下载完成后自动核实 md5/sha256
            it.checksum_url = ""
            for a in assets:
                if isinstance(a, dict) and _CHECKSUM_FILE_RE.search(asset_name(a)):
                    it.checksum_url = str(a.get("browser_download_url") or "")
                    break
        # 版本判定的唯一权威是「实读」：标记与记录都只是声明，声明与事实不符就让位。
        # 仅对有独立事实源的探测（json/regex/exe 读文件）适用；record 型的「实读」
        # 就是 records 自身（循环来源），沿用旧的「记录比标记新才判过期」规则——
        # 例外：record 型程序若在子目录（launcher/app 分离的 app\ 主程序附近）存在
        # 可实读的版本文件，则视为该程序具备独立事实源，按普通规则处理（B2：外部更新
        # 后标记不再残留，因为能以实际版本判定）。
        rk = self._record_key(it)
        recorded = str(self.records["versions"].get(rk, "") or "").strip()
        mv = self.manual_version(it.name)
        if (it.version_spec or {}).get("type") == "record" and not it.subdir:
            # B2：仅在子目录里找可实读的版本（如 app\ 下的 exe/json）；找到则升级为实读。
            for cand in _subdir_candidates(it.path):
                found = _detect_file_version(os.path.join(it.path, cand))
                if found:
                    fname, vspec = found
                    vspec["subdir"] = cand
                    it.version_spec = vspec
                    it.subdir = cand
                    break
        it.local = read_local_version(it.path, it.version_spec, it.name, self.records,
                                      record_key=rk)
        if (it.version_spec or {}).get("type") == "record":
            if mv and recorded and ver_gt(recorded, mv):
                self.set_manual_version(it.name, "")
                mv = ""
        elif it.local:
            if mv and mv != it.local:
                self.set_manual_version(it.name, "")
                mv = ""
            if recorded != it.local:
                # 条目缺失（外部更新从未写过）或与实读不符（旧条目过期）：一律以实读
                # 回写。records 有条目后 apply_snapshot 的快照纠错链才能生效，
                # 重启后不会又按旧快照误报「待更新」。
                self.records["versions"][rk] = it.local
                self.save_records(update_last_scan=False)
        it.local_manual = False
        if not it.local:
            if mv:
                it.local, it.local_manual = mv, True
        if not it.local:
            it.local = recorded
        mark = "　· 手动标记" if it.local_manual else ""
        mark += premark
        if not tag:
            it.status = "error"
            it.detail = "该仓库没有发布版本"
            return it
        if not asset:
            it.status = "error"
            if pattern:
                it.detail = f"最新版 {tag} 没有文件匹配筛选正则「{pattern}」"
            else:
                it.detail = f"最新版 {tag} 没有可下载的压缩包"
            return it
        # 「跳过此版本」：远端最新版正是用户跳过的版本且本地还没装上时，标成 skipped
        # （不算「需要处理」、不进「全部更新」），发布更新的版本后自动失效并清掉记录。
        sk = self.skipped_version(it)
        if sk and sk == tag and (not it.local or ver_gt(tag, it.local)):
            it.skipped_ver = sk
            it.status = "skipped"
            it.detail = f"已跳过此版本（{tag}）{mark}，发布新版本后会再次提示"
            return it
        it.skipped_ver = ""
        if sk and tag and sk != tag and ver_gt(tag, sk):
            if isinstance(self.records.get("skipped"), dict):
                self.records["skipped"].pop(rk, None)
            try:
                self.save_records(update_last_scan=False)
            except Exception:
                pass
        if need_choose:
            # 只在「确实有东西要装」时才要求选择：已是最新的程序不该被这个拦住
            names = "、".join(a["name"] for a in it.asset_options[:3])
            more = f" 等 {len(it.asset_options)} 个" if len(it.asset_options) > 3 else ""
            if not it.local or ver_gt(tag, it.local):
                it.status = "choose"
                it.detail = f"{tag} 有多个安装包（{names}{more}）{premark}，右键选择要下载的文件"
                return it
        if not it.local:
            it.status = "unknown"
            it.detail = f"本地版本未知，最新 {tag}（可直接更新）{premark}"
            return it
        if ver_gt(tag, it.local):
            it.status = "update"
            it.detail = f"{it.local} → {tag}{mark}"
        elif ver_gt(it.local, tag):
            # 本地比远端最新发布还新（预发布/自编译/外部装了新版）：
            # 绝不能写成「X（最新 Y）」——用户会误读成当前版本就是 Y。
            it.status = "latest"
            it.detail = (f"{it.local} 已比最新发布 {tag} 新"
                         f"（远端未提供此版本的更新）{mark}")
        else:
            it.status = "latest"
            it.detail = f"{it.local}（最新 {tag}）{mark}"
        return it

    def _git_fetch(self, repo: str, deadline: float = 0):
        base_cfg = ["-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=60"]
        # Windows 上 git 若被配置为 OpenSSL 后端且缺 CA 证书，直连 github.com 会恒定报
        # "unable to get local issuer certificate"，导致所有 Git 程序扫描失败。
        # 改用 schannel（Windows 系统证书链）：只作用于本次 fetch 的临时 -c 参数，
        # 不修改用户 git config，也不影响其它程序。
        if os.name == "nt":
            base_cfg += ["-c", "http.sslBackend=schannel"]
        attempts = []
        if self.proxy:
            attempts.append(("代理", base_cfg + ["-c", f"http.proxy={self.proxy}",
                                                 "-c", f"https.proxy={self.proxy}"]))
        attempts.append(("直连", base_cfg))
        # 镜像不只试最快一条：单节点偶发 404/502 曾让 Git 程序频繁报「网络/代理不可用」。
        # 按当天测速排名依次尝试前 6 条，失败自动切下一条（与 API 查询 top_mirrors(6) 同策略）。
        self.ensure_mirror()
        if is_https_github(repo):
            for m in self.top_mirrors(6):
                # insteadOf 的 base 必须带尾斜杠；即使上面源头规范化了，这里也兜底——
                # 防止以后有人从别的路径（旧配置缓存、测速缓存）拿到未规范化的值。
                # 注意：本类镜像要求路径保留 https://github.com/（即把 https://github.com/
                # 替换为 <mirror>/https://github.com/），已实测与 gh.monlor.com 等节点匹配。
                base = m.rstrip("/") + "/"
                attempts.append((f"镜像 {base}", base_cfg +
                                 ["-c", f"url.{base}https://github.com/.insteadOf=https://github.com/"]))
        last = ""
        for label, cfg in attempts:
            if self.cancel.is_set():
                return False, label, "已取消"
            if self.expired(deadline):
                return False, label, "更新超时"
            try:
                r = git(repo, ["fetch", "--prune", "--quiet"],
                        timeout=int(max(15, self.remaining(deadline, 180))), cfg=cfg)
                if r.returncode == 0:
                    return True, label, ""
                last = ((r.stderr or r.stdout) or "").strip()[:140]
            except Exception as e:
                last = f"{type(e).__name__}: {e}"
        return False, "全部失败", last or "未知错误"

    # ---------- 检查调度：排队 + 错峰 + 失败重试 ----------
    def _scan_with_retry(self, it: Item, on_retry=None) -> Item:
        """检查失败时按递增间隔重试（默认 2s / 4s）；点「停止」立即中断。"""
        res = it
        for attempt in range(len(SCAN_RETRY_DELAYS) + 1):
            if self.cancel.is_set():
                return res
            res = self.scan_item(it)
            # 只有判定为失败的项才重试；already update / latest / choose 等不反复查
            if res.status != "error" or self.cancel.is_set():
                return res
            if attempt >= len(SCAN_RETRY_DELAYS):
                return res
            if on_retry:
                on_retry(it, attempt + 1, len(SCAN_RETRY_DELAYS))
            res.error = ""          # 重试期间界面不再展示上一次的错误
            if self.cancel.wait(SCAN_RETRY_DELAYS[attempt]):
                return res
        return res

    def scan_all(self, items: list[Item], on_item=None, on_progress=None,
                 workers: int = 0, on_retry=None, stagger=None) -> list[Item]:
        """并发上限内排队检查，启动错峰，失败自动重试。

        workers=0 表示读设置里的 ``update.scan_workers``（默认 3）；
        stagger 仅供测试关掉错峰，正式检查用 SCAN_SUBMIT_STAGGER。
        """
        # cancel 由 GUI 在启动 worker 前清理；这里再 clear 会吞掉刚点下的「停止」
        try:
            limit = max(SCAN_WORKERS_MIN, min(SCAN_WORKERS_MAX,
                        int(workers or (self.cfg.get("update") or {}).get("scan_workers")
                            or SCAN_WORKERS_DEFAULT)))
        except Exception:
            limit = SCAN_WORKERS_DEFAULT
        gap = SCAN_SUBMIT_STAGGER if stagger is None else max(0.0, float(stagger))
        # 排队中的行也要先显示「检查中」，不能等轮到它才亮
        for it in items:
            it.scanning = True
        done = 0
        total = len(items)
        results: list[Item] = []
        try:
            with ThreadPoolExecutor(max_workers=limit) as ex:
                futs = {}
                for idx, it in enumerate(items):
                    if self.cancel.is_set():
                        break
                    futs[ex.submit(self._scan_with_retry, it, on_retry)] = it
                    # 错峰提交：避免一瞬间把 N 个请求全打到同一条线路上
                    if idx < len(items) - 1 and gap and self.cancel.wait(gap):
                        break
                for fut in as_completed(futs):
                    it = futs[fut]
                    try:
                        res = fut.result()
                    except Exception as e:
                        it.status = "error"
                        it.error = str(e)
                        res = it
                    res.scanning = False
                    it.scanning = False
                    results.append(res)
                    done += 1
                    if on_item:
                        on_item(res)
                    if on_progress:
                        on_progress(done, total, res)
                    if self.cancel.is_set():
                        break
        finally:
            # 取消 / 异常时没上报的行也必须复位，否则卡片会永远停在「检查中」
            for it in items:
                it.scanning = False
            self.save_records()
        return results

    # ---------- 更新 ----------
    def timeout_sec(self) -> int:
        try:
            return max(1, int(self.cfg.get("update", {}).get("timeout_min") or 10)) * 60
        except Exception:
            return 600

    def expired(self, deadline: float = 0) -> bool:
        return bool(deadline) and time.time() > deadline

    def remaining(self, deadline: float = 0, cap: float = 1e9) -> float:
        if not deadline:
            return cap
        return max(0.0, min(cap, deadline - time.time()))

    # ---------- 文件占用：自动暂停 + 重试 ----------
    LOCK_RETRY_INTERVAL = 3.0      # 每次重试间隔（秒）

    def lock_wait_sec(self) -> float:
        """文件被占用时最多等待多少秒；0 表示用户关闭了自动等待。"""
        u = self.cfg.get("update", {}) or {}
        if not u.get("retry_on_locked", True):
            return 0.0
        try:
            return max(30.0, min(3600.0, float(u.get("retry_wait_min", 5) or 5) * 60))
        except Exception:
            return 300.0

    def _wait_tick(self, deadline: float, wait_end: float) -> str:
        """等一个重试间隔；0.5 秒粒度检查 cancel，用户点「停止」能立刻响应。"""
        until = time.time() + self.LOCK_RETRY_INTERVAL
        while True:
            if self.cancel.is_set():
                return "cancel"
            now = time.time()
            if self.expired(deadline) or now >= wait_end:
                return "timeout"
            left = until - now
            if left <= 0:
                return "ok"
            if self.cancel.wait(min(0.5, left)):
                return "cancel"

    def _wait_for_process_close(self, exe_name: str, pr, deadline: float,
                                wait_end: float) -> str:
        """主 exe 还在运行就先等它退出，别白下载一整包再卡在替换阶段。"""
        while is_process_running(exe_name):
            if self.cancel.is_set():
                return "已取消"
            left = max(0, int(min(wait_end, deadline or wait_end) - time.time()))
            if left <= 0:
                return (f"等待超时：{exe_name} 仍在运行或已到更新时限，"
                        f"已中止（关闭程序后点「重试」即可）")
            pr(0.02, f"{exe_name} 正在运行，等待关闭后自动继续（剩余 {left} 秒）")
            st = self._wait_tick(deadline, wait_end)
            if st == "cancel":
                return "已取消"
            if st == "timeout":
                return (f"等待超时：{exe_name} 仍在运行或已到更新时限，"
                        f"已中止（关闭程序后点「重试」即可）")
        return ""

    def _install_with_retry(self, it: Item, src_root: str, pr,
                            deadline: float, wait_end: float) -> str:
        """执行替换；遇到文件占用则暂停、等待、重试，直到释放 / 取消 / 超时。"""
        # 单程序策略优先，否则用全局默认；读的是 cfg 实时值，改完设置无需重扫即生效
        mode = self.install_mode_for(it.name)
        attempt = 0
        while True:
            attempt += 1
            if self.cancel.is_set():
                raise RuntimeError("已取消")
            if self.expired(deadline):
                raise RuntimeError(f"更新超时（超过 {self.timeout_sec() // 60} 分钟），已中止")
            pr(0.8, "替换文件" if attempt == 1 else f"重试替换文件（第 {attempt} 次）")
            try:
                # 单程序删除方式优先，否则全局默认；读实时值，改完设置无需重扫即生效
                dpol = self.delete_policy_for(it.name)
                pol_tag = "，旧文件已移入回收站" if dpol == "recycle" else ""
                if mode == "overwrite":
                    copied = copy_over(src_root, it.path, [])
                    return f"已覆盖安装 {it.remote}（写入 {copied} 项）"
                if mode == "wipe":
                    removed, copied = clean_replace(src_root, it.path, [], dpol)
                    return (f"已清空并安装 {it.remote}"
                            f"（清理旧文件 {removed} 项{pol_tag}，写入 {copied} 项）")
                if mode == "incremental":
                    copied = incremental_over(src_root, it.path, it.preserve)
                    return f"已增量更新到 {it.remote}（写入 {copied} 项）"
                removed, copied = clean_replace(src_root, it.path, it.preserve, dpol)
                return (f"已更新到 {it.remote}"
                        f"（清理旧文件 {removed} 项{pol_tag}，写入 {copied} 项）")
            except Exception as e:
                if not is_locked_error(e) or not wait_end:
                    raise
                # 目标目录只读 / ACL 拒绝是永久错误，等满 5 分钟也不会变好；
                # 直接说清楚，别让用户对着「文件被占用」白等。
                if is_permission_error(e) and not target_writable(it.path):
                    raise RuntimeError(
                        f"目标目录不可写（权限不足或只读），无法安装：{it.path}") from e
                why = short(str(e), 48)
                left = max(0, int(min(wait_end, deadline or wait_end) - time.time()))
                pr(0.8, f"文件被占用，{self.LOCK_RETRY_INTERVAL:g} 秒后重试"
                        f"（剩余 {left} 秒）· {why}")
                st = self._wait_tick(deadline, wait_end)
                if st == "cancel":
                    raise RuntimeError("已取消") from e
                if st == "timeout":
                    raise RuntimeError(
                        f"文件一直被占用，已等待 {int(self.lock_wait_sec() // 60)} 分钟后中止："
                        f"{why}") from e

    def _verify_installed(self, it: Item) -> str:
        """安装后校验：通过返回空串，失败返回原因（调用方据此自动回滚）。

        检查两项必然成立的事实：
        1. 主程序锚点文件必须存在（it.subdir 场景在子目录里找）；
        2. 更新前能以 json/regex/exe 实读出版本号时，更新后必须仍能读出
           （空串说明版本文件被删坏/覆盖不全，属于残缺安装）。
        不比较版本号大小：部分项目的发布 tag 与程序内版本号写法不同，
        强求相等会把正常更新误判成失败。
        """
        if it.anchor:
            anchor_path = (os.path.join(it.path, it.subdir, it.anchor) if it.subdir
                           else os.path.join(it.path, it.anchor))
            if not os.path.isfile(anchor_path):
                return f"未找到主程序「{it.anchor}」"
        spec_type = (it.version_spec or {}).get("type")
        if spec_type and spec_type != "record" and it.local and not it.local_manual:
            try:
                got = read_local_version(it.path, it.version_spec, it.name, self.records,
                                         record_key=self._record_key(it))
            except Exception:
                got = ""
            if not str(got or "").strip():
                return "版本文件无法读取（可能被覆盖不全）"
        return ""

    def update_item(self, it: Item, on_progress=None) -> Item:
        limit = self.timeout_sec()
        deadline = time.time() + limit
        with self._lock_for(it.path):
            return self._update_item_locked(it, deadline, on_progress)

    def _update_item_locked(self, it: Item, deadline: float = 0, on_progress=None) -> Item:
        try:
            it.state = "running"
            if it.kind == "git":
                return self._update_git(it, deadline, on_progress)
            return self._update_release(it, deadline, on_progress)
        except Exception as e:
            it.state = "failed"
            it.error = f"{type(e).__name__}: {e}"
            it.detail = short(str(e), 120)
            return it

    def _stamp_update(self, it: Item) -> None:
        """记录「上次更新时间」，供排序使用。"""
        rk = self._record_key(it)
        self.records.setdefault("update_times", {})[rk] = time.strftime("%Y-%m-%d %H:%M:%S")
        it.updated_at = self.records["update_times"][rk]

    def _update_git(self, it: Item, deadline: float = 0, on_progress=None) -> Item:
        repo = it.path
        ok, how, err = self._git_fetch(repo, deadline)
        if not ok:
            it.state, it.status = "failed", "error"
            it.detail = "拉取失败：" + short(err, 90)
            return it
        branch = git(repo, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
        uref = "@{u}"
        if (git(repo, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]).returncode != 0):
            uref = f"origin/{branch}"
        st = git_checked(repo, ["status", "--porcelain"])
        if st is not None and (st.stdout or "").strip():
            it.state, it.status = "failed", "skip"
            it.detail = "本地有未提交改动，已跳过"
            return it
        r = git(repo, ["merge", "--ff-only", uref], timeout=int(max(30, self.remaining(deadline, 180))))
        if r.returncode == 0:
            it.state, it.status = "done", "latest"
            it.local = (git(repo, ["rev-parse", "--short", "HEAD"]).stdout or "").strip()
            it.detail = f"已更新到 {it.local}"
            it.remote = it.local
            self._stamp_update(it)
            return it
        it.state, it.status = "failed", "error"
        it.detail = short((r.stderr or r.stdout), 120)
        return it

    def _update_release(self, it: Item, deadline: float = 0, on_progress=None) -> Item:
        if not it.download_url:
            it.state, it.status = "failed", "error"
            it.detail = "缺少下载地址"
            return it
        exe_name = os.path.basename(it.anchor or "")
        wait_sec = self.lock_wait_sec()
        wait_end = time.time() + wait_sec if wait_sec else 0

        def pr(p, msg=""):
            it.progress = p
            if msg:
                it.message = msg
            if on_progress:
                on_progress(it, p, msg)

        mins = self.timeout_sec() // 60
        if exe_name.lower().endswith(".exe") and is_process_running(exe_name):
            if wait_end:
                err = self._wait_for_process_close(exe_name, pr, deadline, wait_end)
                if err:
                    # 用 error 而不是 skip：行按钮会变成「重试」，用户关掉程序后可直接再点
                    it.state, it.status = "failed", "error"
                    it.detail = err
                    return it
            else:
                it.state, it.status = "failed", "skip"
                it.detail = f"{exe_name} 正在运行，请先关闭程序"
                return it

        tmp = tempfile.mkdtemp(prefix="autoupd_")
        try:
            # 下载放进持久缓存：中断后下次从断点继续，而不是从头再来
            cache_dir = os.path.join(config_dir(), "dlcache")
            try:
                os.makedirs(cache_dir, exist_ok=True)
            except Exception:
                cache_dir = tmp
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{it.name}_{it.asset or 'package.zip'}")
            archive = os.path.join(cache_dir, safe)
            # 下载前测速：当天没测过（或候选变过）就在这里补测，之后按速度顺序尝试。
            # 不按速度换源：断流才会续传/换线路，判定逻辑全在 download() 里。
            mcfg = self.cfg.get("mirrors") or {}
            if mcfg.get("probe_before", True):
                try:
                    self.ensure_mirror()
                except Exception:
                    pass
            pr(0.02, "下载中（支持断点续传）")
            ok = download(it.download_url, archive, self.proxy, self.top_mirrors(12),
                          # 不覆盖 message：保留 on_source 写入的「下载中 · 当前线路」
                          progress_cb=lambda p: pr(0.02 + p * 0.63),
                          cancel=self.cancel, deadline=deadline,
                          expect_size=int(it.asset_size or 0),
                          sha256=it.asset_digest,
                          stall_sec=STALL_TIMEOUT,
                          on_source=lambda host: pr(0.02, f"下载中 · {host}"))
            if self.cancel.is_set():
                it.state, it.status = "failed", "error"
                it.detail = "已取消"
                return it
            if not ok:
                it.state, it.status = "failed", "error"
                if self.expired(deadline):
                    it.detail = f"更新超时（超过 {mins} 分钟），已中止"
                else:
                    why = getattr(download, "last_error", "") or "网络/镜像均不可用"
                    it.detail = f"下载失败：{why}"
                return it
            if self.expired(deadline):
                it.state, it.status = "failed", "error"
                it.detail = f"更新超时（超过 {mins} 分钟），已中止"
                return it

            # v1.6.64：下载完成自动核实 release 配套的 md5 / sha256 校验文件。
            # GitHub digest（sha256）已在 download() 内校验过；这里覆盖只发
            # *.md5 / checksums.txt 的项目。哈希不一致按失败处理并清掉缓存包，
            # 避免把坏包解压覆盖到程序目录。
            cok, cmsg = verify_checksum_file(it.checksum_url, archive, self.proxy)
            if not cok:
                try:
                    os.remove(archive)
                except OSError:
                    pass
                it.state, it.status = "failed", "error"
                it.detail = "下载内容校验失败：%s" % cmsg
                return it
            if cmsg:
                pr(0.65, cmsg)

            pr(0.65, "解压中")
            ex = os.path.join(tmp, "extract")
            if not extract_archive(archive, ex):
                it.state, it.status = "failed", "error"
                it.detail = "解压失败（7z 需要 py7zr 或已安装 7-Zip）"
                return it
            # subdir 场景：先剥壳到包根（不能用 anchor 定位——那会钻进子目录，把 app\
            # 的内容误当整个包覆盖到程序根）；锚点验证兼容两种结构：子目录里有 → 按
            # subdir 程序处理（整体覆盖保持 launcher 结构）；只在根目录有 → 判定实际
            # 包是普通单层结构，取消 subdir；两处都没有 → 中止，绝不清空原程序。
            if it.subdir and it.anchor:
                src_root = locate_root(ex, "")
                if os.path.exists(os.path.join(src_root, it.subdir, it.anchor)):
                    pass
                elif os.path.exists(os.path.join(src_root, it.anchor)):
                    it.subdir = ""
                else:
                    it.state, it.status = "failed", "error"
                    it.detail = f"解压包内未找到预期锚点「{it.anchor}」，已中止（资产可能选错）"
                    return it
            else:
                src_root = locate_root(ex, it.anchor)
                # 锚点必验：找不到预期的锚点（exe/interface.json）就中止，绝不清空原程序再装错误内容
                if it.anchor and not os.path.exists(os.path.join(src_root, it.anchor)):
                    it.state, it.status = "failed", "error"
                    it.detail = f"解压包内未找到预期锚点「{it.anchor}」，已中止（资产可能选错）"
                    return it

            pr(0.72, "备份中")
            if self.cfg.get("backup", {}).get("enabled", True):
                # 备份失败必须终止：磁盘满/权限不足时若继续替换，旧文件删了、新文件
                # 没装上、备份也没有，完全不可恢复。绝不吞异常继续。
                try:
                    it.archived = backup_dir(it.path, it.name,
                                             int(self.cfg.get("backup", {}).get("keep", 2)))
                    # 备份里记下旧版本号，供「撤销上次更新」还原
                    with open(os.path.join(it.archived, "_updater_undo.json"), "w",
                              encoding="utf-8") as f:
                        json.dump({"version": it.local, "time": time.strftime("%Y-%m-%d %H:%M:%S")},
                                  f, ensure_ascii=False)
                except Exception as e:
                    it.state, it.status = "failed", "error"
                    # 只显示相对的备份路径，完整堆栈已由 backup_dir 写进 logs/error.log
                    msg = str(e)
                    base = os.path.dirname(it.path.rstrip(os.sep))
                    if base:
                        msg = msg.replace(base + os.sep, "")
                    it.detail = (f"备份失败，已中止更新：{short(msg, 110)}"
                                 "（完整信息见 logs\\error.log）")
                    return it

            def rollback(prefix: str) -> Item:
                """回滚到更新前备份，并返回失败态的 Item。"""
                rolled = ""
                if it.archived and os.path.isdir(it.archived):
                    # 占用可能还没释放，回滚也重试几次；不检查 cancel（回滚必须尽量完成）
                    for _try in range(3):
                        try:
                            clean_replace(it.archived, it.path, it.preserve,
                                          self.delete_policy_for(it.name))
                            rolled = "，已自动回滚到更新前备份"
                            break
                        except Exception as lock_err:
                            # 别把异常变量叫 re：同名会让整个 _update_release 里的
                            # re.sub(...) 被判为「局部变量未赋值」而抛 UnboundLocalError
                            if not is_locked_error(lock_err) or _try == 2:
                                rolled = "，回滚也失败，请手动点「撤销上次更新」"
                                break
                            time.sleep(1.0)
                else:
                    rolled = "（未开启备份，无法自动回滚）"
                # 绝对不能标 latest / 写 records，否则用户目录残了却再也不会提示更新
                it.state, it.status = "failed", "error"
                it.detail = f"{prefix}{rolled}"
                return it

            try:
                it.detail = self._install_with_retry(it, src_root, pr, deadline, wait_end)
            except Exception as e:
                return rollback(f"更新失败：{short(str(e), 90)}")
            # 安装后校验：替换过程“成功”不代表真装对了（杀毒/磁盘满/包本身残缺都可能
            # 留下半截目录）。主程序锚点缺失或版本文件突然读不出来时，同样自动回滚。
            verify_err = self._verify_installed(it)
            if verify_err:
                return rollback(f"安装后校验失败：{verify_err}")
            it.state, it.status = "done", "latest"
            it.local = it.remote or it.local
            it.local_manual = False
            it.skipped_ver = ""
            if "　· 手动标记" in (it.detail or ""):
                it.detail = it.detail.replace("　· 手动标记", "")
            # 更新成功后手动标记已过期，交给 records.versions 接管；
            # 不清的话下次启动扫描会用旧标记把新版本判成「待更新」。
            self.set_manual_version(it.name, "")
            rk = self._record_key(it)
            self.records["versions"][rk] = it.remote
            # 手动更新被跳过的版本后，跳过记录已无意义，一并清掉
            sk = self.records.get("skipped")
            if isinstance(sk, dict):
                sk.pop(rk, None)
            self._stamp_update(it)
            # 成功立即原子写盘：只改内存的话，record 类型程序下次启动会把已装新版
            # 误判为「待更新」。写盘失败单独报告，不能静默丢失，也不能把已装好的文件
            # 误标成安装失败。
            try:
                self.save_records()
            except Exception:
                it.detail += "（注意：记录保存失败）"
            # 更新成功：只清理当前这次下载的缓存文件，别把其它程序的断点/并发下载一起删掉
            try:
                if os.path.exists(archive):
                    os.remove(archive)
            except Exception:
                pass
            pr(1.0, "完成")
            return it
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def find_undo_backup(self, it: Item) -> str:
        """查找该程序最近一次可用的备份目录（按 manifest 核对归属）；没有返回空串。

        查找顺序与 backup_dir 的落盘位置一致：it.archived（本次会话刚备份）→
        程序目录同级 Cache/_backup → 配置目录 backups（Cache 不可写时的回退位置）。
        同名/同前缀程序的备份靠 _updater_manifest.json 的 target 字段排除。
        """
        target_norm = os.path.normcase(os.path.realpath(it.path))

        def _mt(p: str) -> float:
            try:
                return os.path.getmtime(p)
            except OSError:
                return 0.0          # 备份刚好被清理软件删了：排最后，不炸

        cands = []
        if it.archived and os.path.isdir(it.archived):
            cands.append(it.archived)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", it.name)
        cache = os.path.join(os.path.dirname(it.path.rstrip(os.sep)), "Cache", "_backup")
        extra = os.path.join(config_dir(), "backups")
        dirs = [cache] if os.path.normcase(cache) == os.path.normcase(extra) else [cache, extra]
        for d in dirs:
            try:
                found = glob.glob(os.path.join(d, safe + "_*"))
            except Exception:
                found = []
            cands += sorted(found, key=_mt, reverse=True)
        for c in cands:
            if not os.path.isdir(c):
                continue
            mf = os.path.join(c, "_updater_manifest.json")
            if os.path.exists(mf):
                try:
                    with open(mf, encoding="utf-8") as f:
                        owner = (json.load(f).get("target") or "")
                    if owner and os.path.normcase(owner) != target_norm:
                        continue
                except Exception:
                    continue
            return c
        return ""

    def undo_candidates(self, items) -> list:
        """可一键回滚的程序：非 Git、当前不在更新中、且存在可用备份。"""
        out = []
        for it in items or []:
            try:
                if getattr(it, "kind", "") == "git":
                    continue
                if getattr(it, "state", "") == "running":
                    continue
                if self.find_undo_backup(it):
                    out.append(it)
            except Exception:
                continue
        return out

    def undo_many(self, items, on_item=None, on_progress=None) -> list:
        """一键回滚上一版：逐个把有备份的程序还原到更新前状态，返回结果列表。

        单个程序失败不影响其它程序；每个程序完成后通过 on_item 回调（GUI 逐行刷新）。
        """
        results = []
        for it in items or []:
            try:
                res = self.undo_update(it, on_progress=on_progress)
            except Exception as e:
                it.state, it.status = "failed", "error"
                it.detail = f"撤销异常：{type(e).__name__}: {e}"
                res = it
            results.append(res)
            if on_item:
                try:
                    on_item(res)
                except Exception:
                    pass
        return results

    def undo_update(self, it: Item, on_progress=None) -> Item:
        """撤销上次更新：把最近一次备份还原回程序目录。"""
        with self._lock_for(it.path):
            return self._undo_update_locked(it, on_progress)

    def _undo_update_locked(self, it: Item, on_progress=None) -> Item:
        def pr(p, msg=""):
            it.progress = p
            if msg:
                it.message = msg
            if on_progress:
                on_progress(it, p, msg)

        it.state = "running"
        pr(0.1, "查找备份")
        bk = self.find_undo_backup(it)
        if not bk:
            it.state, it.status = "failed", "error"
            it.detail = "没有可用的备份，无法撤销（备份关闭或从未更新过）"
            return it
        ver = ""
        try:
            with open(os.path.join(bk, "_updater_undo.json"), encoding="utf-8") as f:
                ver = (json.load(f).get("version") or "").strip()
        except Exception:
            pass
        pr(0.5, "还原备份")
        try:
            removed, copied = clean_replace(bk, it.path, it.preserve,
                                            self.delete_policy_for(it.name))
        except Exception as e:
            it.state, it.status = "failed", "error"
            it.detail = f"还原失败：{short(str(e), 90)}"
            return it
        # 还原后重新读本地版本：元数据缺失时绝不能把已还原的旧版标成「最新」
        rk = self._record_key(it)
        spec_type = (it.version_spec or {}).get("type")
        if ver:
            # 备份元数据里记的是备份时的旧版本号（更新前快照），撤销还原的正是它，
            # 因此 ver 就是当前真实版本，直接采信；不必实读，避免读到残留/损坏的探测文件。
            new_local = ver
        elif spec_type == "record":
            # 版本只能从 records.versions 读，而那里记的是「更新后的版本」，撤销后已失效；
            # 拿它当当前版本会把还原出来的旧版误标成最新，只能按未知处理，等重新检查。
            new_local = ""
        else:
            new_local = read_local_version(it.path, it.version_spec, it.name, self.records,
                                           record_key=rk)
        if ver:
            self.records["versions"][rk] = ver
            self.save_records(update_last_scan=False)
        elif new_local:
            # 备份没有元数据，但从还原后的文件读出了真实版本：同步纠正记录。
            # 否则 records 里留着「更新后的版本」，下次 apply_snapshot 会把它
            # 当成更权威的值，把刚撤销的旧版又回弹成「已最新」。
            if self.records.get("versions", {}).get(rk) != new_local:
                self.records["versions"][rk] = new_local
                self.save_records(update_last_scan=False)
        else:
            # 既没有备份元数据、也读不出本地版本：旧记录若还是更新后的版本号就是
            # 过期信息，继续留着会让下次 apply_snapshot 把它纠正回「已最新」。
            if self.records.get("versions", {}).pop(rk, None) is not None:
                self.save_records(update_last_scan=False)
        # 界面显示的本地版本必须与真实状态一致：有确定版本就显示确定值，
        # 版本未知（撤销后无法确认）就清空 it.local，绝不清着旧版本号
        # 却标「待确认」——那会显示成「16.0.0 + 待确认」的自相矛盾。
        it.local = new_local
        it.state = "idle"          # 撤销完成归 idle，让行按钮恢复「更新」；不要用 done（会被显示成「已最新」禁用）
        if it.remote and new_local:
            it.status = "update" if ver_gt(it.remote, new_local) else "latest"
        else:
            # 版本未知时不能无条件标「已最新」：那会让用户永远收不到后续更新提示。
            # 用还原前的 it.local 再判一次只能得到「比它旧」的错误方向，干脆标成
            # 待确认，并在提示里让用户重新检查（扫描会重新读出版本并归位）。
            it.status = "unknown"
        tail = f"（清理 {removed} 项，还原 {copied} 项）"
        if new_local:
            it.detail = f"已撤销更新，恢复到 {new_local}{tail}"
        else:
            it.detail = f"已撤销更新，但无法确认当前版本，请重新检查{tail}"
        pr(1.0, "完成")
        return it

    # ---------- 通知 ----------
    def send_dingtalk(self, text: str, title: str = APP_NAME) -> bool:
        """直接推送钉钉（不再检查 enabled，供「通知方式」里勾选钉钉时使用）。"""
        return send_dingtalk_raw(self.cfg.get("dingtalk", {}), text, title)



def send_dingtalk_raw(ding_cfg: dict, text: str, title: str = APP_NAME) -> bool:
    """按 webhook + 加签密钥推送一条 markdown 消息。返回是否真正发送成功（errcode==0）。"""
    webhook = (ding_cfg.get("webhook") or "").strip()
    secret = (ding_cfg.get("secret") or "").strip()
    if not webhook:
        return False
    # 只允许 https：http 会明文发送 access_token 与消息内容
    if not webhook.lower().startswith("https://"):
        return False
    url = webhook
    if secret:
        ts = str(round(time.time() * 1000))
        sign = urllib.parse.quote_plus(base64.b64encode(hmac.new(
            secret.encode(), f"{ts}\n{secret}".encode(), hashlib.sha256).digest()))
        # 用 urlparse 正确合并 query，先移除旧 timestamp/sign 再追加，避免重复参数或 fragment 错位
        parts = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        q = [(k, v) for k, v in q if k not in ("timestamp", "sign")]
        q += [("timestamp", ts), ("sign", sign)]
        url = urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(q), ""))
    payload = json.dumps({"msgtype": "markdown",
                          "markdown": {"title": title, "text": text}}).encode()
    try:
        req = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=12) as r:
            body = r.read(64 * 1024)
        # 业务失败（如加签错 310000）也当失败，别把 HTTP 200 当成功。
        # 响应解析不出来（网关错误页 / 空响应 / 非 JSON）一律当失败：
        # 以前这里 return True，会把「根本没送到钉钉」误报成成功，
        # 测试按钮显示「发送成功」、定时通知也以为推到位了，用户被蒙在鼓里。
        try:
            data = json.loads(body.decode("utf-8"))
            if not isinstance(data, dict):
                return False
            # 不能用 `or -1`：errcode=0（成功）会被 `0 or -1` 变成 -1 误判失败。
            # 显式判 None 区分「键缺失」和「值为 0」。
            errcode = data.get("errcode")
            if errcode is None:
                return False
            return int(errcode) == 0
        except Exception:
            return False
    except Exception:
        return False


# ==================================================================== 目录/文件工具

# 排除规则：一个检查根目录一份，一律按**指定位置**（相对根目录的路径）匹配。
#   Cache                 → 只排除根目录下那个 Cache（不再误伤别的同名目录）
#   BetterGI\Repos         → 排除该目录及其全部子目录
#   D:\Automate\Cache      → 落在根目录内就折算成相对路径
# 正斜杠/反斜杠、首尾多余分隔符与空格都做归一化。要排除深层同名目录就写完整
# 相对路径（如 MAA\Cache），不再靠「同名」到处匹配。
_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def normalize_exclude(entry: str, root: str = "") -> str:
    """把排除项整理成小写相对路径；不在 root 之下的绝对路径返回空串。"""
    s = str(entry or "").strip().strip('"').strip("'").replace("/", "\\")
    s = re.sub(r"\\{2,}", r"\\", s).strip("\\")
    if not s or s in (".", ".."):
        return ""
    low = s.lower()
    if _DRIVE_RE.match(low) or low.startswith("\\\\"):
        if not root:
            return ""
        try:
            rel = os.path.relpath(os.path.normpath(s), os.path.normpath(root))
        except Exception:
            return ""
        low = rel.replace("/", "\\").lower()
        if low.startswith(".."):
            return ""                 # 不在这个根目录下，跟它没关系
    while low.startswith(".\\"):
        low = low[2:]
    return low.strip("\\")


class Excludes:
    """一个根目录的排除规则：只按**指定位置**（相对路径）匹配，不按同名到处匹配。

    条目一律折叠成相对根目录的路径（写 `Cache` 就是根目录下的 `Cache`），
    `hit()` 检查自身或任一祖先是否在名单里——所以排除一个文件夹仍然含它的
    全部子文件夹，但不会误伤别处的同名目录。
    祖先匹配很关键：os.walk 会剪枝，但 dir_size / 版本探测 / 以后新增的枚举
    入口不一定从根目录开始走，必须按路径判定。
    """

    __slots__ = ("root", "paths")

    def __init__(self, root: str = "", entries=None):
        self.root = os.path.abspath(root) if root else ""
        self.paths: set[str] = set()
        for e in entries or ():
            v = normalize_exclude(e, self.root)
            if v:
                self.paths.add(v)

    def __bool__(self) -> bool:
        return bool(self.paths)

    def __len__(self) -> int:
        return len(self.paths)

    def hit(self, path: str, name: str = "") -> bool:
        if not self.paths or not self.root:
            return False
        try:
            rel = os.path.relpath(os.path.abspath(path), self.root)
        except Exception:
            return False
        rel = rel.replace("/", "\\").lower()
        if rel.startswith(".."):
            return False                       # 不在这个根目录下，跟它无关
        parts = [p for p in rel.split("\\") if p and p != "."]
        for i in range(1, len(parts) + 1):
            if "\\".join(parts[:i]) in self.paths:
                return True
        return False

    def prune(self, dirpath: str, dirnames: list) -> list:
        """os.walk 用的剪枝：隐藏目录与排除目录都不下钻。"""
        return [d for d in dirnames
                if not d.startswith(".") and not self.hit(os.path.join(dirpath, d), d)]


def _as_excludes(root: str, exclude) -> Excludes:
    return exclude if isinstance(exclude, Excludes) else Excludes(root, exclude)


def _excluded(root: str, path: str, name: str, excl) -> bool:
    """兼容旧调用：判断某个目录是否在排除名单内（含祖先被排除的情况）。"""
    return _as_excludes(root, excl).hit(path, name)


def find_git_repos(root: str, exclude, max_depth: int) -> list[str]:
    ex = _as_excludes(root, exclude)
    out = []
    base = os.path.abspath(root).rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, _ in os.walk(root):
        depth = dirpath.rstrip(os.sep).count(os.sep) - base
        dirnames[:] = ex.prune(dirpath, dirnames)
        if os.path.isdir(os.path.join(dirpath, ".git")):
            out.append(dirpath)
            dirnames[:] = []          # 仓库内部不再下钻
            continue
        if depth >= max_depth:
            dirnames[:] = []
    return out


def find_program_dirs(root: str, exclude) -> list[str]:
    """只认根目录下一层的「独立程序」文件夹。

    判定：顶层有 .exe / interface.json / 启动脚本，且本身不是 git 仓库。
    这样不会钻进 MAA\\python、March7th\\3rdparty 这类内部目录。
    """
    ex = _as_excludes(root, exclude)
    out = []
    try:
        entries = sorted(os.listdir(root))
    except Exception:
        return out
    for name in entries:
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        if name.startswith(".") or ex.hit(path, name):
            continue
        if os.path.isdir(os.path.join(path, ".git")):
            continue
        if looks_like_app(path):
            out.append(path)
    return out


def excluded_hits(root: str, entries) -> tuple[list[str], list[str]]:
    """校验排除项：返回 (确实存在这个文件夹的项, 找不到对应文件夹的项)。

    匹配语义是「只按指定位置」，所以这里只要对 `root\\条目` 做一次 stat 即可，
    不再遍历整棵目录树（更快，也和扫描时的判定完全一致）。
    """
    hit, miss = [], []
    for raw in entries or []:
        v = normalize_exclude(raw, root)
        if not v:
            continue
        target = os.path.join(root, *v.split("\\"))
        (hit if os.path.isdir(target) else miss).append(str(raw))
    return hit, miss


def looks_like_app(path: str) -> bool:
    try:
        names = [n.lower() for n in os.listdir(path)]
    except Exception:
        return False
    if any(n.endswith(".exe") for n in names):
        return True
    if "interface.json" in names:
        return True
    if any(n.endswith((".cmd", ".bat", ".lnk")) for n in names):
        return True
    return False


def guess_anchor(path: str) -> str:
    if os.path.exists(os.path.join(path, "interface.json")):
        return "interface.json"
    exes = sorted(glob.glob(os.path.join(path, "*.exe")),
                  key=lambda p: os.path.getsize(p), reverse=True)
    exes = [e for e in exes if not re.search(r"(update|uninst|setup)", os.path.basename(e), re.I)]
    return os.path.basename(exes[0]) if exes else ""


def _subdir_candidates(path: str) -> list:
    """launcher/app 分离结构常用的子目录名（按优先级）。仅当这些目录确实存在时返回。"""
    out = []
    for cand in ("app", "bin", "launcher", "src"):
        p = os.path.join(path, cand)
        if os.path.isdir(p):
            out.append(cand)
    return out


def _detect_file_version(subdir_path: str) -> tuple[str, dict] | None:
    """在子目录里找可实读的版本文件：返回 (文件名, version_spec) 或 None。

    B2 用：record 型程序（无独立版本源）可能在子目录里其实有版本文件
    （如 launcher/app 分离的 app\\Main.exe），找到后该程序就有了「独立事实源」，
    可以按普通程序规则做标记清除与记录回写，不再残留外部更新后的旧标记。
    找不到 → None（保持 record 型旧规则）。
    """
    if not os.path.isdir(subdir_path):
        return None
    if os.path.exists(os.path.join(subdir_path, "interface.json")):
        return "interface.json", {"type": "json", "file": "interface.json", "key": "version"}
    for fn, rx in (("version.txt", r"[0-9]+(?:\.[0-9]+)+"),
                   ("version.json", None),
                   ("updateInfo.txt", r"version\s*=\s*['\"]?([0-9.]+)")):
        if os.path.exists(os.path.join(subdir_path, fn)):
            if fn.endswith(".json"):
                return fn, {"type": "json", "file": fn, "key": "version"}
            return fn, {"type": "regex", "file": fn, "regex": rx}
    exes = sorted(glob.glob(os.path.join(subdir_path, "*.exe")),
                  key=lambda p: os.path.getsize(p), reverse=True)
    exes = [e for e in exes if not re.search(r"(update|uninst|setup)", os.path.basename(e), re.I)]
    if exes:
        return os.path.basename(exes[0]), {"type": "exe", "file": os.path.basename(exes[0])}
    return None


def _auto_subdir(path: str, anchor: str) -> str:
    """探测子目录：根目录的 anchor 找不到，而某个常见子目录里有同名 anchor → 用该子目录。

    覆盖 launcher/app（如 BetterPetitPlanet：根 launcher 0.7.1 + app\\主程序 0.7.2）两类结构：
    根目录发现明显的 launcher（自身带 updater）时，主动去 app 等子目录找同名的“主程序”。
    返回子目录名或 ""。调用方应保证 anchor 非空。
    """
    if not anchor:
        return ""
    for cand in _subdir_candidates(path):
        if os.path.exists(os.path.join(path, cand, anchor)):
            return cand
    return ""


def _guess_with_subdir(path: str) -> tuple[str, dict]:
    """返回 (anchor, version_spec)。自动识别 launcher/app 分离（如 BetterPetitPlanet）。

    规则：根目录有 exe 锚点时，若：
      1) 根目录存在"自带更新器迹象"（update/updater 字样 exe），且
      2) 某个常见子目录（app/bin）里存在同名 exe
    则认为这是 launcher/app 分离 → 锚点与版本都指向子目录主程序。
    否则按原逻辑返回根目录探测结果。
    """
    a_guess = guess_anchor(path)
    if not a_guess:
        return "", guess_version_spec(path)
    root_exe = os.path.basename(a_guess).lower()
    if not root_exe.endswith(".exe"):
        return a_guess, guess_version_spec(path)
    # 明显 launcher 迹象：根目录存在 update/updater 字样 exe
    try:
        names = os.listdir(path)
    except OSError:
        names = []
    has_updater = any(re.search(r"(update|updater)", n, re.I) for n in names)
    if not has_updater:
        return a_guess, guess_version_spec(path)
    # 在常见子目录里找同名的"主程序"
    for cand in _subdir_candidates(path):
        p = os.path.join(path, cand, a_guess)
        if os.path.exists(p):
            v = {"type": "exe", "file": a_guess, "subdir": cand}
            return a_guess, v
    return a_guess, guess_version_spec(path)


def guess_version_spec(path: str) -> dict:
    if os.path.exists(os.path.join(path, "interface.json")):
        return {"type": "json", "file": "interface.json", "key": "version"}
    for fn, rx in (("version.txt", r"[0-9]+(?:\.[0-9]+)+"),
                   ("version.json", None),
                   ("updateInfo.txt", r"version\s*=\s*['\"]?([0-9.]+)")):
        if os.path.exists(os.path.join(path, fn)):
            if fn.endswith(".json"):
                return {"type": "json", "file": fn, "key": "version"}
            return {"type": "regex", "file": fn, "regex": rx}
    anchor = guess_anchor(path)
    if anchor.lower().endswith(".exe"):
        return {"type": "exe", "file": anchor}
    return {"type": "record"}




def read_local_version(target: str, spec: dict, name: str, records: dict, record_key: str = "") -> str:
    spec = spec or {}
    t = spec.get("type")
    # subdir 支持：版本文件在子目录（如 launcher/app 分离程序的 app\ 主程序）。
    # 说明：subdir 已是「探测目录」，实际读取的 target 就是 target/subdir。
    sub = str(spec.get("subdir") or "").strip().strip("/\\")
    tgt = os.path.join(target, sub) if sub else target
    try:
        if t == "json":
            with open(os.path.join(tgt, spec["file"]), encoding="utf-8-sig") as f:
                data = json.load(f)
            return str(data.get(spec.get("key", "version")) or "")
        if t == "regex":
            with open(os.path.join(tgt, spec["file"]), encoding="utf-8", errors="ignore") as f:
                m = re.search(spec["regex"], f.read())
            if not m:
                return ""
            return (m.group(1) if m.groups() else m.group(0)).strip()
        if t == "exe":
            p = os.path.join(tgt, spec.get("file", ""))
            if not os.path.exists(p):
                return ""
            # 路径经环境变量传给 PowerShell，绝不用双引号拼进 -Command：
            # 路径里含 $(...) 会被当成子表达式执行（命令注入）
            env = dict(os.environ)
            env["_AU_EXE"] = p
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-Item -LiteralPath $env:_AU_EXE).VersionInfo.FileVersion"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=20, env=env, **SILENT)
            v = (r.stdout or "").strip()
            return v if re.search(r"\d", v) else ""
        if t == "record":
            key = record_key or name
            return str(records.get("versions", {}).get(key, "") or "")
    except Exception:
        return ""
    return ""


_ARC_RE = re.compile(r"\.(zip|7z)$", re.I)
_SKIP_ASSET_RE = re.compile(r"(source|sha256|checksum|symbol)", re.I)
_WIN_ASSET_RE = re.compile(r"(win|x64|x86_64|windows)", re.I)
_ARM_RE = re.compile(r"(arm64|aarch64)", re.I)
_X64_RE = re.compile(r"(x64|x86_64|amd64|win64)", re.I)
# v1.6.64：多 release 资产判断——补丁/增量包降权（不排除，正则筛不到时仍可作为候选）
_PATCH_ASSET_RE = re.compile(r"(patch|delta|incremental|hotfix|diff|upgrade|update)", re.I)
# 全量包关键词：full / complete / bundle / setup / installer / portable 优先
_FULL_ASSET_RE = re.compile(r"(full|complete|bundle|setup|installer|portable)", re.I)
# 配套校验文件（下载完成后自动核实 md5/sha1/sha256/sha512）
_CHECKSUM_FILE_RE = re.compile(r"(checksums?|md5|sha1|sha256|sha512|sha256sums?)([-_.]?sums?)?\.(txt|json)$", re.I)
_HASH_LINE_RE = re.compile(
    r"^([0-9a-fA-F]{32}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}|[0-9a-fA-F]{128})"
    r"[\s*]+\*?(.+?)\s*$")


def _host_is_x64() -> bool:
    try:
        return platform.machine().lower() in ("amd64", "x86_64")
    except Exception:
        return True


def asset_name(a) -> str:
    """release asset 名字：镜像/代理偶发返回 name=null 或数字，一律当空名丢弃。"""
    if not isinstance(a, dict):
        return ""
    v = a.get("name", "")
    return v if isinstance(v, str) else ""


def asset_size(a) -> int:
    """release asset 体积：坏字段（字符串/list/None）当 0，不让 int() 抛异常打断检查。"""
    if not isinstance(a, dict):
        return 0
    try:
        return max(0, int(a.get("size") or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def asset_candidates(assets) -> list:
    """自动规则下的候选安装包：只认 zip/7z，排除源码/校验/符号包。

    返回按「Windows 包优先 + 体积降序」排好的列表，**第一个就是自动规则会选中的
    那个**。多个候选（例如同一个 release 同时有 -full / -slim / -debug）时由界面
    弹窗让用户挑，避免「取体积最大」猜错。
    """
    # 先滤掉非 dict 项：镜像偶尔返回 [null] / 字符串元素，裸 .get() 会抛 AttributeError。
    clean = [a for a in (assets or []) if isinstance(a, dict)]
    arcs = [a for a in clean
            if _ARC_RE.search(asset_name(a))
            and not _SKIP_ASSET_RE.search(asset_name(a))]
    if not arcs:
        return []
    win = [a for a in arcs if _WIN_ASSET_RE.search(asset_name(a))]
    pool = win or arcs
    # 先按架构收窄：同一 release 同时发 -win-arm64 / -win-x64 / -win-x86 时，
    # 只按体积会挑到 arm64 包（往往最大），装完 exe 直接起不来。
    if _host_is_x64():
        no_arm = [a for a in pool if not _ARM_RE.search(asset_name(a))]
        if no_arm:
            pool = no_arm
        named64 = [a for a in pool if _X64_RE.search(asset_name(a))]
        if named64:
            pool = named64
    # v1.6.64：补丁/增量包沉底，全量包（full / setup / portable 等）优先，
    # 其余仍按体积降序——多 release 资产时不再被超大 patch / slim 包抢走。
    def _rank(a):
        n = asset_name(a)
        patch = 1 if _PATCH_ASSET_RE.search(n) else 0
        full = 1 if _FULL_ASSET_RE.search(n) else 0
        return (patch, -full, -asset_size(a))
    return sorted(pool, key=_rank)


def file_hash(path: str, algo: str) -> str:
    """分块计算文件哈希（md5 / sha1 / sha256 / sha512）。"""
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_checksum_file(url: str, archive: str, proxy: str | None = None) -> tuple:
    """下载 release 配套的校验文件（*.md5 / *.sha256 / checksums.txt 等）并核实。

    返回 ``(ok, msg)``：
    * 没有校验文件 → ``(True, "")``，维持原有大小/sha256(digest) 校验口径；
    * 校验文件取不到（网络抖动） → ``(True, "校验文件获取失败，已跳过")``；
    * 哈希不匹配 → ``(False, 原因)``，调用方按失败处理并删除缓存包。
    支持标准 ``<hash>  <文件名>`` / ``<hash> *<文件名>`` 逐行格式与单行裸哈希。
    """
    if not url:
        return True, ""
    try:
        with http_get(url, proxy=proxy, timeout=20) as r:
            text = r.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
    except Exception:
        return True, "校验文件获取失败，已跳过核实"
    want = os.path.basename(archive).lower()
    algo, expect, hit = "", "", ""
    bare = []                       # 裸哈希行（无文件名）：整份校验文件只有一条时视为匹配
    for ln in text.splitlines():
        s = ln.strip()
        m = _HASH_LINE_RE.match(s)
        if m:
            h, fname = m.group(1).lower(), m.group(2).strip().strip("*").replace("\\", "/")
        elif re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}|[0-9a-fA-F]{128}",
                          s.replace("*", "")):
            h, fname = s.replace("*", "").lower(), ""
        else:
            continue
        base = os.path.basename(fname).lower() if fname else ""
        if not fname:
            bare.append(h)
            continue
        algo_len = len(h)
        cur = {32: "md5", 40: "sha1", 64: "sha256", 128: "sha512"}.get(algo_len, "")
        if base == want or fname.lower() == want:
            algo, expect, hit = cur, h, base
            break
    if not algo and len(bare) == 1:
        algo = {32: "md5", 40: "sha1", 64: "sha256", 128: "sha512"}.get(len(bare[0]), "")
        expect, hit = bare[0], want
    if not algo:
        return True, "校验文件里没有该文件的哈希，已跳过核实"
    try:
        got = file_hash(archive, algo)
    except Exception as e:
        return False, "计算 %s 失败：%s" % (algo.upper(), e)
    if got.lower() != expect:
        return False, ("%s 校验不一致：本地 %s… 与官方 %s… 不符（包可能损坏或被替换）"
                       % (algo.upper(), got[:12], expect[:12]))
    return True, "已核实 %s：%s…" % (algo.upper(), got[:12])


def _picked_pattern(name: str) -> str:
    """把用户选中的文件名变成「跨版本可复用」的正则：版本数字段换成通配。

    ``xxx-v1.5.1-win-x64.zip`` → ``xxx-v\\d+(?:\\.\\d+)+-win-x64\\.zip$``，
    这样下一版变成 ``v1.5.2`` 时同一个选择依然生效。
    """
    if not name:
        return ""
    marker = "\x00"
    part = re.sub(r"\d+(?:\.\d+)+", marker, name)
    pieces = [re.escape(p) for p in part.split(marker)]
    return r"\d+(?:\.\d+)+".join(pieces) + "$"


def pick_asset(assets, pattern: str = "", picked: str = ""):
    """挑出要下载的文件。优先级：**用户正则 > 用户选中的文件 > 自动规则**。

    * ``pattern``：用户填的「下载文件筛选」正则，严格匹配；零匹配/非法正则返回
      None，绝不悄悄退回通用规则（那可能选到别的包）。
    * ``picked``：弹窗里选中的文件名。新版本里名字变了（版本号）时，用
      ``_picked_pattern`` 生成的模糊正则再试一次，选中记录不会因升级失效。
    * 两者都没给：Windows 包中体积最大的那个。
    """
    clean = [a for a in (assets or []) if isinstance(a, dict)]
    if not clean:
        return None
    if pattern:
        try:
            rx = re.compile(pattern, re.I)
        except re.error:
            return None
        hit = [a for a in clean if rx.search(asset_name(a))]
        if not hit:
            return None
        return max(hit, key=asset_size)
    if picked:
        hit = [a for a in clean if asset_name(a) == picked]
        if not hit:
            rx = _picked_pattern(picked)
            try:
                hit = [a for a in clean if rx and re.search(rx, asset_name(a), re.I)]
            except re.error:
                hit = []
        if hit:
            return max(hit, key=asset_size)
    cs = asset_candidates(assets)
    return cs[0] if cs else None


def _safe_join(dest: str, member: str) -> str | None:
    """把归档成员名解析到 dest 内的绝对路径；越界（.. / 绝对 / 盘符 / 链接）返回 None。"""
    name = (member or "").replace("\\", "/")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        return None
    target = os.path.abspath(os.path.join(dest, *parts))
    dest_abs = os.path.abspath(dest)
    if target != dest_abs and not target.startswith(dest_abs + os.sep):
        return None
    return target


def extract_archive(archive: str, dest: str) -> bool:
    """安全解压 zip / 7z。zip 用内置并做路径穿越防护；7z 依次尝试 py7zr、bsdtar、7-Zip。

    每个后端都用一个全新的空目录，成功后只接受该次产物；避免某个后端部分解压失败后，
    残留文件混入下一个后端继续处理的目录。
    """
    low = archive.lower()
    if low.endswith(".zip"):
        return _extract_zip(archive, dest)
    # 7z 用外部工具，先解到独立临时目录再校验成员，再移入 dest
    tmp = tempfile.mkdtemp(prefix="autoupd_x_")
    try:
        ok = False
        try:
            import py7zr
            with py7zr.SevenZipFile(archive, mode="r") as z:
                z.extractall(tmp)
            ok = any(os.scandir(tmp))
        except Exception:
            ok = False
        if not ok:
            for cmd in (["C:\\Windows\\System32\\tar.exe", "-xf", archive, "-C", tmp],
                        ["C:\\Program Files\\7-Zip\\7z.exe", "x", archive, f"-o{tmp}", "-y"],
                        ["C:\\Program Files (x86)\\7-Zip\\7z.exe", "x", archive, f"-o{tmp}", "-y"]):
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                       errors="replace", timeout=1800, **SILENT)
                    if r.returncode == 0 and any(os.scandir(tmp)):
                        ok = True
                        break
                except Exception:
                    continue
        if not ok:
            return False
        # 校验解压产物没有越界/链接后，再搬进 dest
        for dirpath, dirnames, filenames in os.walk(tmp):
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            for fn in filenames:
                p = os.path.join(dirpath, fn)
                if os.path.islink(p):
                    return False
            for d in dirnames:
                if os.path.islink(os.path.join(dirpath, d)):
                    return False
        os.makedirs(dest, exist_ok=True)
        for entry in os.listdir(tmp):
            shutil.move(os.path.join(tmp, entry), os.path.join(dest, entry))
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _extract_zip(archive: str, dest: str) -> bool:
    """内置 zip 解压，逐成员做路径穿越防护。"""
    try:
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                # 目录项跳过；链接/设备项拒绝
                if info.is_dir():
                    continue
                fmode = (info.external_attr >> 16) & 0o170000
                if fmode == 0o120000:   # symlink
                    return False
                target = _safe_join(dest, info.filename)
                if target is None:
                    return False
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with z.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out, 256 * 1024)
                # 还原压缩包里记录的时间：解压出来的 mtime 恒为"现在"，
                # 会让「仅增量覆盖」判定每个文件都比本地新 → 退化成全量覆盖。
                try:
                    ts = time.mktime(tuple(info.date_time) + (0, 0, -1))
                    os.utime(target, (ts, ts))
                except Exception:
                    pass
            return True
    except Exception:
        return False


def locate_root(extract_dir: str, anchor: str) -> str:
    """剥掉压缩包多余层级：优先最浅的含锚点目录，否则逐层唯一子目录下钻。"""
    if anchor:
        matches = [d for d, _, _ in os.walk(extract_dir) if os.path.exists(os.path.join(d, anchor))]
        if matches:
            return sorted(matches, key=lambda p: (p.count(os.sep), len(p)))[0]
    cur = extract_dir
    for _ in range(10):
        entries = [e for e in os.listdir(cur) if e not in ("__MACOSX", ".DS_Store")]
        if len(entries) == 1 and os.path.isdir(os.path.join(cur, entries[0])):
            cur = os.path.join(cur, entries[0])
        else:
            break
    return cur


class FileLockedError(RuntimeError):
    """目标文件正被其它进程占用。调用方可以等待释放后重试，而不是直接判失败。"""


def is_locked_error(exc: BaseException) -> bool:
    """识别 Windows 文件占用（WinError 5/32/33）及其被包装成 RuntimeError 的情况。"""
    if isinstance(exc, FileLockedError):
        return True
    if isinstance(exc, PermissionError):
        return True
    if getattr(exc, "winerror", None) in (5, 32, 33):
        return True
    s = str(exc).lower()
    return any(k in s for k in (
        "另一个程序正在使用", "正由另一进程使用", "被另一进程占用",
        "being used by another process", "process cannot access the file",
        "permission denied", "拒绝访问", "access is denied",
        "winerror 32", "winerror 33", "winerror 5", "errno 13",
    ))


def is_permission_error(exc: BaseException) -> bool:
    """区分「文件正被占用」（等一会儿就好）与「根本没有写权限」（等多久都没用）。"""
    if isinstance(exc, FileLockedError):
        return False
    if getattr(exc, "winerror", None) == 5:
        return True
    s = str(exc).lower()
    return any(k in s for k in ("permission denied", "access is denied",
                                "errno 13", "拒绝访问", "权限不足"))


def target_writable(path: str) -> bool:
    """用一次真实写入探测目标目录是否可写（os.access 在 Windows 上不可靠）。"""
    d = str(path or "")
    if not d or not os.path.isdir(d):
        return False
    probe = os.path.join(d, ".au-write-%s-%s.tmp" % (os.getpid(), os.urandom(4).hex()))
    try:
        with open(probe, "wb") as f:
            f.write(b"")
        os.remove(probe)
        return True
    except Exception:
        try:
            if os.path.exists(probe):
                os.remove(probe)
        except Exception:
            pass
        return False


def preserve_keywords(preserve) -> list[str]:
    """保留名单 → 去重后的小写关键词。"""
    out = []
    for p in (preserve or []):
        if p is None:
            continue
        k = str(p).strip().lower()
        if k and k not in out:
            out.append(k)
    return out


def should_preserve(name: str, is_dir: bool, preserve) -> bool:
    """v1.6.10：只对文件夹生效，名字里包含任一关键词就保留（不区分大小写）。

    刻意只在目标目录第一层判断：深层目录随父目录一起按安装方式处理，
    不递归整棵树找关键词，避免模糊匹配把一大堆旧版文件留下来。
    """
    if not is_dir:
        return False
    low = str(name).lower()
    return any(k in low for k in preserve_keywords(preserve))


def copy_over(src_root: str, dst: str, preserve) -> int:
    """写入失败必须抛错：旧版这里静默吞异常，调用方却照样报「更新成功」。"""
    keywords = preserve_keywords(preserve)
    failures = []
    locked = False
    n = 0
    for name in os.listdir(src_root):
        # _updater_undo.json 是备份目录里的内部元数据，不能随撤销拷回程序目录
        if name in ("__MACOSX", ".DS_Store", "_updater_undo.json",
                    "_updater_manifest.json"):
            continue
        s, d = os.path.join(src_root, name), os.path.join(dst, name)
        if should_preserve(name, os.path.isdir(s), keywords):
            continue
        try:
            if os.path.isdir(s):
                shutil.copytree(s, d, dirs_exist_ok=True)
            else:
                shutil.copy2(s, d)
            n += 1
        except Exception as e:
            failures.append(f"{name}: {e}")
            locked = locked or is_locked_error(e)
    if failures:
        msg = "写入失败 " + "；".join(failures[:3])
        raise (FileLockedError(msg) if locked else RuntimeError(msg))
    return n


def recycle_path(path: str) -> None:
    """把文件/文件夹移入系统回收站（Windows Shell API，v1.6.59）。

    FO_DELETE + FOF_ALLOWUNDO：整个目录树原样进回收站，可从回收站还原。
    成功无返回；失败抛异常——占用 / 权限类失败映射成 PermissionError（带
    winerror），让上层现有的「等待重试」逻辑照常接管；其余失败抛 RuntimeError
    并带 Shell 错误码。绝不静默回退成彻底删除：宁可报错让用户决定。
    """
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", ctypes.c_wchar_p),
            ("pTo", ctypes.c_wchar_p),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", wintypes.HANDLE),
            ("lpszProgressTitle", ctypes.c_wchar_p),
        ]

    FO_DELETE = 3
    FOF_SILENT = 0x4
    FOF_NOCONFIRMATION = 0x10
    FOF_ALLOWUNDO = 0x40
    FOF_NOERRORUI = 0x400
    FOF_WANTNUKEWARNING = 0x4000   # 回收站放不下时宁可报错，也不悄悄改成物理删除

    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    # pFrom 需要双 NUL 结尾：c_wchar_p 赋值时 Python str 里带一个 "\0"，
    # ctypes 再补一个结束符，正好凑成双 NUL
    op.pFrom = str(path) + "\0"
    op.pTo = None
    op.fFlags = (FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO
                 | FOF_NOERRORUI | FOF_WANTNUKEWARNING)
    op.fAnyOperationsAborted = False
    op.hNameMappings = None
    op.lpszProgressTitle = None
    rv = int(ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op)))
    if rv == 0 and not op.fAnyOperationsAborted:
        return
    name = os.path.basename(path.rstrip("\\"))
    if rv in (5, 32, 33):
        err = PermissionError(13, f"移入回收站失败（{name}）：文件被占用或拒绝访问（Shell 码 {rv}）")
        err.winerror = rv
        raise err
    if op.fAnyOperationsAborted:
        raise RuntimeError(f"移入回收站失败（{name}）：操作被中止（Shell 码 {rv}）")
    raise RuntimeError(
        f"移入回收站失败（{name}）：Shell 错误码 {rv}"
        f"（可能是文件超出回收站容量、路径过长或所在盘不支持回收站）")


def clean_replace(src_root: str, dst: str, preserve,
                  policy: str = DEFAULT_DELETE_POLICY) -> tuple[int, int]:
    """净化覆盖：保留名单之外的全部删除，再写入新版内容。绝不改动目标目录名。

    rmtree 的 onerror 以前被 _force_remove 静默吞掉：文件被占用时删不掉却照样报成功，
    留下新旧混合的目录。现在把失败收集起来并抛出 FileLockedError，交给上层等待重试。
    policy="recycle"（v1.6.59）时旧文件逐项移入系统回收站而不是直接删除；
    回收站删除失败同样收集后抛错，绝不静默改回彻底删除。
    """
    keywords = preserve_keywords(preserve)
    removed = 0
    failed: list[str] = []
    locked = False

    def on_rm_error(func, path, exc):
        nonlocal locked
        err = exc[1] if isinstance(exc, tuple) and len(exc) > 1 else exc
        try:
            os.chmod(path, stat.S_IWRITE)
            func(path)
        except Exception as e:
            err = e
            failed.append(f"{os.path.basename(path)}: {e}")
            locked = locked or is_locked_error(err)

    for name in list(os.listdir(dst)):
        p = os.path.join(dst, name)
        if should_preserve(name, os.path.isdir(p), keywords):
            continue
        before = len(failed)
        try:
            if policy == "recycle":
                recycle_path(p)
            elif os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, onerror=on_rm_error)
            else:
                os.remove(p)
            if len(failed) == before:
                removed += 1
        except Exception as e:
            failed.append(f"{name}: {e}")
            locked = locked or is_locked_error(e)
    try:
        copied = copy_over(src_root, dst, keywords)
    except RuntimeError as e:
        if is_locked_error(e):
            raise FileLockedError(str(e)) from e
        raise
    if failed:
        msg = "旧文件清理失败 " + "；".join(failed[:3])
        raise (FileLockedError(msg) if locked else RuntimeError(msg))
    return removed, copied


def incremental_over(src_root: str, dst: str, preserve) -> int:
    """仅增量覆盖：只写入本地没有、或比本地更新的文件，**从不删除任何文件**。

    保留名单里的顶层文件夹整个跳过；`__MACOSX` / `.DS_Store` / `_updater_undo.json`
    也跳过。返回写入的文件数。失败按「占用 / 普通错误」分别抛 FileLockedError 或
    RuntimeError，交给上层等待重试，绝不静默吞掉。
    """
    keywords = preserve_keywords(preserve)
    skip = ("__MACOSX", ".DS_Store", "_updater_undo.json", "_updater_manifest.json")
    written = 0
    failures: list[str] = []
    locked = False
    for dirpath, dirnames, filenames in os.walk(src_root):
        rel_dir = os.path.relpath(dirpath, src_root)
        parts = [] if rel_dir == "." else rel_dir.split(os.sep)
        if parts and should_preserve(parts[0], True, keywords):
            dirnames[:] = []          # 保留目录整棵跳过
            continue
        for fn in filenames:
            if fn in skip:
                continue
            s = os.path.join(dirpath, fn)
            rel = os.path.relpath(s, src_root)
            d = os.path.join(dst, rel)
            try:
                if os.path.exists(d):
                    try:
                        if os.path.getmtime(s) <= os.path.getmtime(d) + 1e-6:
                            continue          # 新版不比本地新，跳过
                    except Exception:
                        pass                  # 拿不到时间就照常写入，宁可覆盖也不漏装
                os.makedirs(os.path.dirname(d) or dst, exist_ok=True)
                shutil.copy2(s, d)
                written += 1
            except Exception as e:
                failures.append(f"{rel}: {e}")
                locked = locked or is_locked_error(e)
    if failures:
        msg = "写入失败 " + "；".join(failures[:3])
        raise (FileLockedError(msg) if locked else RuntimeError(msg))
    return written


def log_error(kind: str, exc: BaseException, extra: str = "") -> str:
    """把异常完整写进 config/logs/error.log，界面只显示一行摘要。

    备份失败这类错误以前被 short() 截到 90 字，路径都被切掉，根本看不出是哪个
    文件/哪一步失败。完整堆栈落盘，用户把日志发来就能定位。
    """
    try:
        d = os.path.join(config_dir(), "logs")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "error.log")
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {kind} {extra}\n")
            f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
        try:
            if os.path.getsize(p) > 1024 * 1024:
                with open(p, "rb") as f:
                    tail = f.read()[-400 * 1024:]
                with open(p, "wb") as f:
                    f.write(tail)
        except OSError:
            pass
        return p
    except Exception:
        return ""


def _unique_backup_path(cache: str, safe: str) -> str:
    for _ in range(20):
        cand = os.path.join(
            cache, f"{safe}_{time.strftime('%Y%m%d_%H%M%S')}_{os.urandom(4).hex()}")
        if not os.path.exists(cand):
            return cand
    raise RuntimeError("无法创建唯一备份目录")


def _backup_manifest(path: str) -> dict:
    try:
        with open(os.path.join(path, "_updater_manifest.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def backup_dir(target: str, app_name: str, keep: int) -> str:
    """备份程序目录，返回备份路径。

    目录名用「清洗后的程序名 + 8 位随机 + 时间」保证唯一，避免中文名/空格名
    （如 `Foo Bar` 与 `Foo_Bar`）清洗后前缀碰撞，撤销时把另一个程序的备份还原进来。
    备份内写入 _updater_manifest.json 记录目标绝对路径，撤销前必须核对。
    同秒并发时 dirs_exist_ok=True 会把两份备份合并，这里改成独占目录：已存在就重试新名字。
    """
    target = os.path.normpath(str(target or ""))
    cache = os.path.join(os.path.dirname(target.rstrip(os.sep)), "Cache", "_backup")
    try:
        os.makedirs(cache, exist_ok=True)
    except Exception:
        cache = os.path.join(config_dir(), "backups")
        os.makedirs(cache, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(app_name or ""))
    target_norm = os.path.normcase(os.path.realpath(target))
    # 复制整棵树偶尔会撞上「文件正被程序/杀毒软件改写」这类瞬时错误：
    # 失败一次就换个目录重来一遍，别让用户直接吃一个中止。
    last: Exception | None = None
    out = ""
    for attempt in range(2):
        out = _unique_backup_path(cache, safe)
        try:
            shutil.copytree(target, out, dirs_exist_ok=False)
            # copytree 结尾会对每个目录 copystat(源目录)，于是新备份顶层的 mtime
            # 变成**程序目录的旧时间**（可能比历史备份还旧）。后面「只保留最新 N 份」
            # 按 mtime 排序时会把刚建的这份当成最旧的直接删掉 —— 备份刚建好就没了，
            # 接着写清单就是 No such file or directory。这里显式改回当前时间。
            try:
                os.utime(out, None)
            except OSError:
                pass
            if not os.path.isdir(out):
                raise RuntimeError(
                    "备份目录在复制完成后消失了（可能有杀毒 / 清理软件在删文件）")
            with open(os.path.join(out, "_updater_manifest.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"target": target_norm, "app_name": app_name,
                           "time": time.strftime("%Y-%m-%d %H:%M:%S")},
                          f, ensure_ascii=False)
            last = None
            break
        except Exception as e:
            last = e
            shutil.rmtree(out, ignore_errors=True)
            if attempt == 0:
                time.sleep(1.0)
    if last is not None:
        log_error("备份失败", last, f"target={target} app={app_name} keep={keep}")
        raise last
    # 清理超量旧备份：只按「同一程序前缀」收集，避免误删其它程序的备份。
    # 用 manifest 里的 app_name 再核一次：Maa 和 Maa_bbb 前缀互相包含，光看名字会误删。
    keep = max(1, int(keep or 1))
    cands: list[tuple[float, str]] = []
    for p in glob.glob(os.path.join(cache, safe + "_*")):
        if os.path.normcase(os.path.normpath(p)) == os.path.normcase(out):
            continue                      # 绝不碰刚建好的这份
        mf = _backup_manifest(p)
        if mf.get("app_name") and str(mf["app_name"]) != str(app_name):
            continue                      # 另一个程序的备份（前缀撞车）
        try:
            cands.append((os.path.getmtime(p), p))
        except OSError:
            continue                      # 并发/清理软件已经删了，跳过就好
    cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
    for _, old in cands[max(0, keep - 1):]:
        shutil.rmtree(old, ignore_errors=True)
    return out


def open_url(url: str) -> None:
    """用默认浏览器打开链接（失败时静默忽略）。"""
    try:
        import webbrowser

        webbrowser.open(url)
    except Exception:
        pass


def is_process_running(exe_name: str) -> bool:
    if not exe_name or not exe_name.lower().endswith(".exe"):
        return False
    try:
        r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {exe_name}"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=15, **SILENT)
        return exe_name.lower() in (r.stdout or "").lower()
    except Exception:
        return False


# ==================================================================== git 辅助

def git(repo: str, args, timeout=120, cfg=None):
    cmd = ["git", "-C", repo]
    if cfg:
        cmd += cfg
    cmd += args
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, **SILENT)


def git_checked(repo: str, args, timeout=120, cfg=None):
    """执行 git 命令并检查返回码；失败时返回 None（调用方必须处理），避免把空 stdout
    当成「没有落后提交 / 工作区干净」这类错误结论。"""
    r = git(repo, args, timeout=timeout, cfg=cfg)
    if r.returncode != 0:
        return None
    return r


def is_https_github(repo: str) -> bool:
    try:
        return git(repo, ["remote", "get-url", "origin"], timeout=10).stdout.strip().startswith(
            "https://github.com/")
    except Exception:
        return False


def origin_slug(repo: str) -> str:
    try:
        url = git(repo, ["remote", "get-url", "origin"], timeout=10).stdout.strip()
        m = re.search(r"github\.com[:/]([^/]+)/([^/\s]+?)(?:\.git)?$", url)
        return f"{m.group(1)}/{m.group(2)}" if m else ""
    except Exception:
        return ""


def sniff_repo(path: str) -> str:
    """从程序目录的元数据里嗅探 GitHub 仓库 owner/repo。"""
    cands = []
    iface = os.path.join(path, "interface.json")
    if os.path.exists(iface):
        try:
            with open(iface, encoding="utf-8-sig") as f:
                data = json.load(f)
            for k in ("github", "repo", "url", "homepage", "mirror"):
                v = data.get(k)
                if isinstance(v, str) and "github.com" in v:
                    m = re.search(r"github\.com/([^/\s#?]+)/([^/\s#?]+)", v)
                    if m:
                        return f"{m.group(1)}/{m.group(2).removesuffix('.git')}"
        except Exception:
            pass
    for pat in ("*.json", "*.txt", "*.md", "*.yml", "*.yaml"):
        for f in glob.glob(os.path.join(path, pat))[:20]:
            try:
                if os.path.getsize(f) > 400_000:
                    continue
                with open(f, encoding="utf-8", errors="ignore") as fh:
                    text = fh.read()
            except Exception:
                continue
            for m in re.finditer(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", text):
                full = m.group(0)
                if _REPO_NOISE.search(full):
                    continue
                cands.append(f"{m.group(1)}/{m.group(2).removesuffix('.git')}")
    if not cands:
        return ""
    freq = {}
    for c in cands:
        freq[c] = freq.get(c, 0) + 1
    return max(freq.items(), key=lambda kv: kv[1])[0]


def open_in_explorer(path: str) -> None:
    try:
        os.startfile(path)  # type: ignore[attr-defined]
    except Exception:
        subprocess.Popen(["explorer", path])
