# -*- coding: utf-8 -*-
"""一键回归冒烟（v1.6.57）：ruff + 文档一致性 + 关键纯逻辑 / 诊断包断言。

用法：``py -3.15 verify_smoke.py [--no-lint] [--no-docs]``
不启动界面、不读写真实配置（诊断包导出到临时目录）。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

ERRORS: list[str] = []


def check(name, fn):
    try:
        fn()
    except Exception as e:
        msg = "%s: %s: %s" % (name, type(e).__name__, e)
        ERRORS.append(msg)
        print("[FAIL] %s — %s" % (name, e))
    else:
        print("[ok] %s" % name)


def run_lint():
    r = subprocess.run(
        [sys.executable, "-m", "ruff", "check", ".", "--select", "F,B,E9",
         "--output-format", "concise"],
        cwd=HERE, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if "No module named ruff" in (r.stderr or ""):
        print("[skip] ruff 未安装，跳过静态检查")
        return
    if r.returncode != 0:
        raise AssertionError((r.stdout or r.stderr).strip()[:2000])


def run_docs():
    import check_docs
    issues = check_docs.collect_issues()
    if issues:
        raise AssertionError("; ".join(issues))


def smoke_version():
    import core
    if not re.fullmatch(r"\d+\.\d+\.\d+", core.APP_VERSION):
        raise AssertionError("APP_VERSION 格式异常：%r" % core.APP_VERSION)
    if not core.APP_NAME:
        raise AssertionError("APP_NAME 为空")


def smoke_pick_release():
    import core
    stable = {"tag_name": "v1.0.0", "draft": False, "prerelease": False,
              "published_at": "2026-01-01T00:00:00Z"}
    pre = {"tag_name": "v1.1.0-beta", "draft": False, "prerelease": True,
           "published_at": "2026-02-01T00:00:00Z"}
    draft = {"tag_name": "v2.0.0", "draft": True, "prerelease": False,
             "published_at": "2026-03-01T00:00:00Z"}
    rels = [draft, pre, stable]
    if core.pick_release(rels, allow_pre=False)["tag_name"] != "v1.0.0":
        raise AssertionError("allow_pre=False 应优先正式版并忽略草稿")
    if core.pick_release(rels, allow_pre=True)["tag_name"] != "v1.1.0-beta":
        raise AssertionError("allow_pre=True 应按发布时间取最新（预发布也可）")
    if core.pick_release([draft], allow_pre=True) is not None:
        raise AssertionError("全是草稿应返回 None")
    if core.pick_release([], allow_pre=False) is not None:
        raise AssertionError("空列表应返回 None")
    if core.pick_release([pre], allow_pre=False)["tag_name"] != "v1.1.0-beta":
        raise AssertionError("没有正式版时应回退到预发布版")


def smoke_daily_due():
    import core
    t_0859 = time.struct_time((2026, 1, 1, 8, 59, 0, 3, 1, -1))
    t_0900 = time.struct_time((2026, 1, 1, 9, 0, 0, 3, 1, -1))
    t_0930 = time.struct_time((2026, 1, 1, 9, 30, 0, 3, 1, -1))
    bg = {"daily_check_time": "09:00", "last_daily_check": ""}
    if core.daily_due(bg, t_0859):
        raise AssertionError("未到点不应触发")
    if not core.daily_due(bg, t_0900):
        raise AssertionError("到点应触发")
    if not core.daily_due(bg, t_0930):
        raise AssertionError("错过时刻后当天应补跑")
    if core.daily_due({"daily_check_time": "09:00", "last_daily_check": "2026-01-01"}, t_0930):
        raise AssertionError("当天已查过不应重复触发")
    if core.daily_due({"daily_check_time": "", "last_daily_check": ""}, t_0930):
        raise AssertionError("留空应视为关闭")
    if core.daily_due({"daily_check_time": "25:99", "last_daily_check": ""}, t_0930):
        raise AssertionError("非法时刻应视为关闭")
    if core.norm_hhmm("9:5") != "09:05" or core.norm_hhmm("25:00") != "":
        raise AssertionError("norm_hhmm 归一化异常")


def smoke_default_config():
    import core
    cfg = core.default_config()
    if "update" not in cfg or "background" not in cfg:
        raise AssertionError("default_config 缺少 update / background 段")
    if "prerelease" not in cfg["update"]:
        raise AssertionError("default_config['update'] 缺少 prerelease 开关")


def smoke_diag_redact():
    import diag
    if "secret" in diag.redact("https://api.github.com/?access_token=secret"):
        raise AssertionError("redact 未遮蔽 access_token")
    masked = diag._mask_obj({"github_token": "x", "keep": 1})
    if masked["github_token"] != "***" or masked["keep"] != 1:
        raise AssertionError("_mask_obj 脱敏异常")
    if not diag.default_export_path().endswith(".zip"):
        raise AssertionError("default_export_path 应以 .zip 结尾")


def smoke_diag_collect():
    import diag
    tmp = tempfile.mkdtemp(prefix="au_diag_")
    try:
        out = diag.collect(os.path.join(tmp, "diag.zip"))
        with zipfile.ZipFile(out) as z:
            names = z.namelist()
            if "info.txt" not in names or "config_summary.json" not in names:
                raise AssertionError("诊断包缺少 info.txt / config_summary.json")
            info = z.read("info.txt").decode("utf-8")
            if diag.APP_NAME not in info or diag.app_version() not in info:
                raise AssertionError("info.txt 缺少应用名或版本号")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def smoke_crash_rotate():
    import core
    tmp = tempfile.mkdtemp(prefix="au_crash_")
    try:
        p = os.path.join(tmp, "crash.log")
        # 小文件不轮转
        with open(p, "w", encoding="utf-8") as f:
            f.write("small")
        if core.rotate_crash_log(p, max_bytes=16):
            raise AssertionError("未达阈值不应轮转")
        if os.path.exists(p + ".1"):
            raise AssertionError("未轮转不应产生 .1")
        # 超阈值轮转：旧 .1 后移为 .2，新的成为 .1
        with open(p + ".1", "w", encoding="utf-8") as f:
            f.write("old1")
        with open(p, "w", encoding="utf-8") as f:
            f.write("x" * 64)
        if not core.rotate_crash_log(p, max_bytes=16, keep=3):
            raise AssertionError("超阈值应轮转")
        if os.path.exists(p):
            raise AssertionError("轮转后原文件应移走")
        if open(p + ".1", encoding="utf-8").read() != "x" * 64:
            raise AssertionError("原文件应成为 .1")
        if open(p + ".2", encoding="utf-8").read() != "old1":
            raise AssertionError("旧 .1 应后移为 .2")
        # 满档轮转：.1→.2、.2→.3、最旧 .3 丢弃，原文件成为 .1
        with open(p, "w", encoding="utf-8") as f:
            f.write("z" * 64)
        for i, tag in ((1, "a" * 64), (2, "b" * 64), (3, "c" * 64)):
            with open(f"{p}.{i}", "w", encoding="utf-8") as f:
                f.write(tag)
        if not core.rotate_crash_log(p, max_bytes=16, keep=3):
            raise AssertionError("满档时也应轮转")
        if open(p + ".1", encoding="utf-8").read() != "z" * 64:
            raise AssertionError("原文件应成为 .1")
        if open(p + ".2", encoding="utf-8").read() != "a" * 64:
            raise AssertionError("旧 .1 应后移为 .2")
        if open(p + ".3", encoding="utf-8").read() != "b" * 64:
            raise AssertionError("旧 .2 应后移为 .3，且最旧的 .3 被丢弃")
        # 文件不存在不报错、不轮转
        if core.rotate_crash_log(os.path.join(tmp, "none.log"), max_bytes=1):
            raise AssertionError("不存在的文件不应轮转")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    args = set(sys.argv[1:])
    print("== 自动化更新器 一键回归冒烟 ==")
    if "--no-docs" not in args:
        check("文档一致性", run_docs)
    if "--no-lint" not in args:
        check("ruff (F,B,E9)", run_lint)
    check("版本号", smoke_version)
    check("发布候选选择", smoke_pick_release)
    check("每日定时检查判定", smoke_daily_due)
    check("默认配置", smoke_default_config)
    check("诊断脱敏", smoke_diag_redact)
    check("诊断包导出", smoke_diag_collect)
    check("crash.log 大小轮转", smoke_crash_rotate)
    if ERRORS:
        print("\n结果：%d 项失败" % len(ERRORS))
        return 1
    print("\n结果：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
