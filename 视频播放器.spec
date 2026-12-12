# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：onedir + 无控制台，内置 VLC 内核与图标。"""

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=[
        ("vendor/vlc", "vendor/vlc"),
        ("图标.png", "."),
    ],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "PyQt5"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="本地视频播放器",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="assets/app.ico",
    version="assets/version_info.txt",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="本地视频播放器",
)

# PyInstaller 复制插件时会刷新 DLL 的修改时间，随包的 plugins.dat 因此失效；
# libvlc 缓存失效时每次启动都要重新加载 365 个插件（实测十几秒）。
# 打完包后重建插件缓存，保证首次启动就走缓存。
import os
import subprocess

_plugins = os.path.join(DISTPATH, coll.name, "_internal", "vendor", "vlc",
                        "vlc-3.0.21", "plugins")
_gen = os.path.join(os.path.dirname(_plugins), "vlc-cache-gen.exe")
if os.path.isdir(_plugins) and os.path.exists(_gen):
    subprocess.run([_gen, _plugins], check=False)

