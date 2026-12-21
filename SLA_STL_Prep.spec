# -*- mode: python ; coding: utf-8 -*-
import os
from PyInstaller.utils.hooks import collect_all

pymeshlab_datas, pymeshlab_binaries, pymeshlab_hiddenimports = collect_all("pymeshlab")
webview_datas, webview_binaries, webview_hiddenimports = collect_all("webview")
pythonnet_datas, pythonnet_binaries, pythonnet_hiddenimports = collect_all("pythonnet")
clr_datas, clr_binaries, clr_hiddenimports = collect_all("clr_loader")

sculta_src = os.path.expandvars(r"%LOCALAPPDATA%\Programs\sculta\sculta.exe")
extra_binaries = []
if os.path.exists(sculta_src):
    extra_binaries.append((sculta_src, "bin"))

a = Analysis(
    ["app_desktop.py"],
    pathex=["."],
    binaries=pymeshlab_binaries + webview_binaries + pythonnet_binaries + clr_binaries + extra_binaries,
    datas=[
        ("static", "static"),
        ("process_stl.py", "."),
    ] + pymeshlab_datas + webview_datas + pythonnet_datas + clr_datas,
    hiddenimports=[
        "pipeline",
        "server",
        "multipart",
        "python_multipart",
        "uvicorn.logging",
        "uvicorn.loops",
        "uvicorn.loops.auto",
        "uvicorn.protocols",
        "uvicorn.protocols.http",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan",
        "uvicorn.lifespan.on",
        "uvicorn.lifespan.off",
        "anyio._backends._asyncio",
    ] + pymeshlab_hiddenimports + webview_hiddenimports + pythonnet_hiddenimports + clr_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "torch",
        "torchvision",
        "transformers",
        "cv2",
        "scipy",
        "matplotlib",
        "sklearn",
        "skimage",
        "onnx",
        "onnxruntime",
        "insightface",
        "albumentations",
        "sympy",
        "PIL",
        "tkinter",
        "PyQt5",
        "PyQt6",
        "PySide2",
        "PySide6",
        "IPython",
        "jupyter",
        "pytest",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SLA_STL_Prep",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon="app_icon.ico",
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="SLA_STL_Prep",
)
