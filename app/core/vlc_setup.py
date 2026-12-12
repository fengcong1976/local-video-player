# -*- coding: utf-8 -*-
"""在导入 python-vlc 之前注入内置 VLC 内核路径。

用户系统无需安装 VLC，播放内核随程序一起分发（vendor/vlc）。
"""

import os
import subprocess

from .resources import app_root

# add_dll_directory 返回的句柄需常驻，否则目录会被提前移出 DLL 搜索路径
_DLL_DIR_HANDLE = None


def _locate_vlc():
    """定位包含 libvlc.dll 的目录（兼容带版本号的子目录）。"""
    vlc_root = os.path.join(app_root(), "vendor", "vlc")
    candidates = [vlc_root]
    if os.path.isdir(vlc_root):
        candidates += [os.path.join(vlc_root, d)
                       for d in sorted(os.listdir(vlc_root))]
    for folder in candidates:
        if os.path.exists(os.path.join(folder, "libvlc.dll")):
            return folder
    return None


def ensure_plugins_cache():
    """插件缓存与插件文件对不上时重建。

    libvlc 只在缓存有效时按需加载插件；缓存一旦失效，每次启动都要把
    365 个插件全部加载一遍（实测十几秒），而且 libvlc 自己不会补写缓存。
    打包与安装过程会刷新插件 DLL 的修改时间，使随包的 plugins.dat 失效，
    所以启动时检查一次时间戳，失效就重建（重建本身也要十几秒，放在后台线程）。
    """
    vlc_dir = _locate_vlc()
    if not vlc_dir:
        return
    plugins = os.path.join(vlc_dir, "plugins")
    cache = os.path.join(plugins, "plugins.dat")
    gen = os.path.join(vlc_dir, "vlc-cache-gen.exe")
    if not (os.path.isdir(plugins) and os.path.exists(gen)):
        return
    try:
        cache_time = os.path.getmtime(cache) if os.path.exists(cache) else 0.0
        newest = 0.0
        for root, _dirs, files in os.walk(plugins):
            for name in files:
                if name.lower().endswith(".dll"):
                    newest = max(newest,
                                 os.path.getmtime(os.path.join(root, name)))
    except OSError:
        return
    if newest <= cache_time:
        return
    try:
        subprocess.run([gen, plugins], timeout=120,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def setup_vlc_env():
    """配置 libvlc 与插件路径，供 python-vlc 定位内置内核。"""
    vlc_dir = _locate_vlc()
    if not vlc_dir:
        return False
    os.environ["PYTHON_VLC_LIB_PATH"] = os.path.join(vlc_dir, "libvlc.dll")
    os.environ["PYTHON_VLC_MODULE_PATH"] = os.path.join(vlc_dir, "plugins")
    if os.name == "nt" and hasattr(os, "add_dll_directory"):
        global _DLL_DIR_HANDLE
        try:
            _DLL_DIR_HANDLE = os.add_dll_directory(vlc_dir)
        except OSError:
            pass
    os.environ["PATH"] = vlc_dir + os.pathsep + os.environ.get("PATH", "")
    return True
