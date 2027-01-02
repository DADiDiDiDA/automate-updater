# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir（目录分发）打包配置 · 自动化更新器。

v1.6.50 起由 onefile 改为 onedir：产出 dist\AutomateUpdater\AutomateUpdater.exe +
_internal\（DLL / PYD / assets / update.md）。启动时不再解压单文件；部署时 exe 与
_internal\ 必须同级。关闭 UPX（避免加载 DLL 时二次解压）。
"""

a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=[],
    datas=[('assets', 'assets'), ('update.md', '.')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='AutomateUpdater',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    # v1.6.65：程序必须管理员运行——exe 清单要求提权（启动即弹 UAC），
    # 覆盖/清理受保护目录、结束占用进程等操作全部以管理员身份执行
    uac_admin=True,
    icon=['assets/icon.ico'],
    contents_directory='_internal',
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='AutomateUpdater',
)
