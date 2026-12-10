# -*- mode: python ; coding: utf-8 -*-
# Windows 构建：onedir 瘦身后端目录（siwx-backend/siwx-backend.exe）
# 配合原生 WebView2 桌面壳（StoriesInWX.exe）打包为便携 ZIP 与 Inno Setup 安装包，
# 彻底消除 onefile 每次启动/拉起子进程反复向 %TEMP%\_MEI* 解压的卡顿与杀软误报。
import sys
from pathlib import Path

ROOT = Path(SPECPATH).parent


def _app_version() -> str:
    """版本唯一来源：siwx/__init__.py 的 __version__（不 import，避免拉入依赖）。"""
    try:
        for line in (ROOT / "siwx" / "__init__.py").read_text(encoding="utf-8").splitlines():
            if line.startswith("__version__"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return "0.0.0"


def _version_tuple(ver_str: str) -> tuple[int, int, int, int]:
    clean = ver_str.lstrip("v").split("-", 1)[0]
    parts = []
    for seg in clean.split("."):
        try:
            parts.append(int(seg))
        except ValueError:
            parts.append(0)
    while len(parts) < 4:
        parts.append(0)
    return (parts[0], parts[1], parts[2], parts[3])


def _build_windows_version_info(ver_str: str):
    """在 Windows 构建态下生成完整 PE VSVersionInfo 元信息，非 Windows 安全返回 None。"""
    if sys.platform != "win32":
        return None
    try:
        from PyInstaller.utils.win32.versioninfo import (
            FixedFileInfo,
            StringFileInfo,
            StringStruct,
            StringTable,
            VarFileInfo,
            VarStruct,
            VSVersionInfo,
        )
    except Exception:
        return None

    ver_nums = _version_tuple(ver_str)
    ver_full = ".".join(str(x) for x in ver_nums)
    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=ver_nums,
            prodvers=ver_nums,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "080404b0",
                        [
                            StringStruct("CompanyName", "Stories in WX"),
                            StringStruct("FileDescription", "Stories in WX 本地后端服务"),
                            StringStruct("FileVersion", ver_full),
                            StringStruct("InternalName", "siwx-backend"),
                            StringStruct("LegalCopyright", "Copyright (C) Stories in WX Contributors"),
                            StringStruct("OriginalFilename", "siwx-backend.exe"),
                            StringStruct("ProductName", "Stories in WX"),
                            StringStruct("ProductVersion", ver_full),
                        ],
                    ),
                    StringTable(
                        "040904b0",
                        [
                            StringStruct("CompanyName", "Stories in WX"),
                            StringStruct("FileDescription", "Stories in WX Local Backend Service"),
                            StringStruct("FileVersion", ver_full),
                            StringStruct("InternalName", "siwx-backend"),
                            StringStruct("LegalCopyright", "Copyright (C) Stories in WX Contributors"),
                            StringStruct("OriginalFilename", "siwx-backend.exe"),
                            StringStruct("ProductName", "Stories in WX"),
                            StringStruct("ProductVersion", ver_full),
                        ],
                    ),
                ]
            ),
            VarFileInfo([VarStruct("Translation", [0x0804, 1200, 0x0409, 1200])]),
        ],
    )


def _silk_decoder_bins():
    root = ROOT / "siwx" / "vendor" / "silk-decoder"
    if not root.is_dir():
        return []
    names = {"silk_v3_decoder.exe", "silk-decoder.exe", "silk_decoder.exe", "decoder.exe"}
    out = []
    for p in root.rglob("*"):
        if p.is_file() and p.name in names:
            out.append((str(p), str(Path("vendor") / "silk-decoder" / p.parent.relative_to(root))))
    return out


def _collect_siwx_hiddenimports() -> list[str]:
    """显式声明关键运行时与延迟加载模块，并自动补齐 siwx/ 下全部 Windows 相关子模块。"""
    explicit = [
        "pilk",
        "waitress",
        "waitress.server",
        "waitress.adjustments",
        "waitress.channel",
        "waitress.task",
        "siwx.agent_hub",
        "siwx.api_agent_hub",
        "siwx.qr_svg",
        "siwx.pay_ledger",
        "siwx.api_pay",
        "siwx.desktop_win",
        "siwx.server",
        "siwx.live_sync",
        "siwx.live_alerts",
        "siwx.watch_history",
        "siwx.sns_archive",
        "siwx.annual_render",
        "siwx.annual_wrapped",
        "siwx.daily_render",
        "siwx.daily_report",
        "siwx.doc_export",
        "siwx.voice",
        "siwx.voice_stt",
        "siwx.auto_update",
        "siwx.mcp_server",
        "siwx.winproc",
    ]
    skip_prefixes = ("siwx.linux_hook", "siwx.macos_nosip", "siwx.media_wxgf_macos",
                     "siwx.strategies.linux_hook", "siwx.strategies.macos_lldb")
    pkg_root = ROOT / "siwx"
    discovered = []
    if pkg_root.is_dir():
        for py_file in sorted(pkg_root.rglob("*.py")):
            rel = py_file.relative_to(ROOT).with_suffix("")
            parts = list(rel.parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            mod = ".".join(parts)
            if not mod or any(mod == p or mod.startswith(p + ".") for p in skip_prefixes):
                continue
            discovered.append(mod)
    # 保持顺序去重
    seen = set()
    result = []
    for m in explicit + discovered:
        if m not in seen:
            seen.add(m)
            result.append(m)
    return result


APP_VERSION = _app_version()
VERSION_INFO = _build_windows_version_info(APP_VERSION)
ICON_FILE = ROOT / "packaging" / "app.ico"
MANIFEST_FILE = ROOT / "win-app" / "app.manifest"

a = Analysis(
    [str(ROOT / "run.py")],
    pathex=[str(ROOT)],
    datas=[
        (str(ROOT / "siwx" / "ui"), "ui"),
        (str(ROOT / "siwx" / "assets"), "siwx/assets"),
        (str(ROOT / "siwx" / "templates"), "siwx/templates"),
        (str(ROOT / "version.json"), "."),
    ],
    hiddenimports=_collect_siwx_hiddenimports(),
    binaries=_silk_decoder_bins(),
    excludes=[
        "tkinter",
        "_tkinter",
        "unittest",
        "pydoc",
        "doctest",
        "test",
        "pygments",
        "lib2to3",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="siwx-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # GUI 子系统（无黑框终端）：命令行传参（--help / auto / mcp / doctor）
    # 由 siwx.desktop_win.setup_windows_gui_stdio 桥接输出。
    console=False,
    icon=str(ICON_FILE) if ICON_FILE.is_file() else None,
    manifest=str(MANIFEST_FILE) if MANIFEST_FILE.is_file() else None,
    version=VERSION_INFO,
    upx=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="siwx-backend",
)
