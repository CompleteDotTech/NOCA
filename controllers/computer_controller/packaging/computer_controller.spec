# -*- mode: python ; coding: utf-8 -*-

import os
import shutil
import sys
import sysconfig
from pathlib import Path


repo_root = Path.cwd().resolve()
native_prefix = os.environ.get('NOCA_NATIVE_PREFIX') if sys.platform == 'win32' else None
native_overlay = Path(native_prefix).parent / 'stdlib' if native_prefix else None
patched_native_binaries = [(str(path), '.') for path in native_overlay.glob('*.pyd')] if native_overlay else []
windows_manifest = (
    str(
        repo_root
        / 'computer_controller'
        / 'packaging'
        / 'windows-per-monitor-v2.manifest'
    )
    if sys.platform.startswith('win')
    else None
)
entrypoint = repo_root / "computer_controller" / "launcher.py"
native_hiddenimports = []
native_pathex = []
native_binaries = []
native_datas = []
if sys.platform.startswith("linux"):
    from PyInstaller.utils.hooks.gi import GiModuleInfo

    python_version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    linux_site_packages = {
        *(Path(path) for path in sys.path if path),
        Path("/usr/lib/python3/dist-packages"),
        Path("/usr/lib") / python_version / "site-packages",
        Path("/usr/lib64") / python_version / "site-packages",
        Path(sys.base_prefix) / "lib" / "python3" / "dist-packages",
        Path(sys.base_prefix) / "lib" / python_version / "site-packages",
        Path(sys.base_prefix) / "lib64" / python_version / "site-packages",
    }
    extension_suffix = sysconfig.get_config_var("EXT_SUFFIX")
    gi_source = next(
        (
            path / "gi"
            for path in sorted(linux_site_packages)
            if extension_suffix
            and (path / "gi" / f"_gi{extension_suffix}").is_file()
        ),
        None,
    )
    if gi_source is None:
        raise RuntimeError(
            "Linux Computer Interaction builds require Python GObject bindings "
            "compatible with the build interpreter (python3-gi on Debian-family "
            "systems or python3-gobject on Fedora-family systems)."
        )
    native_module_root = repo_root / "build" / "computer_controller_native"
    shutil.rmtree(native_module_root, ignore_errors=True)
    native_module_root.mkdir(parents=True)
    shutil.copytree(gi_source, native_module_root / "gi")
    metadata_candidates = sorted(
        path
        for path in gi_source.parent.iterdir()
        if path.name.lower().startswith("pygobject-")
        and path.name.lower().endswith((".dist-info", ".egg-info"))
    )
    pygobject_metadata = metadata_candidates[0] if metadata_candidates else None
    if pygobject_metadata is None:
        raise RuntimeError(
            "The installed Python GObject binding has no package metadata."
        )
    if pygobject_metadata.is_dir():
        shutil.copytree(
            pygobject_metadata,
            native_module_root / pygobject_metadata.name,
        )
    else:
        shutil.copy2(pygobject_metadata, native_module_root)
    native_pathex.append(str(native_module_root))
    atspi_module = GiModuleInfo("Atspi", "2.0")
    if not atspi_module.available:
        raise RuntimeError(
            "Linux Computer Interaction builds require the AT-SPI 2.0 "
            "introspection binding."
        )
    atspi_binaries, atspi_datas, atspi_hiddenimports = (
        atspi_module.collect_typelib_data()
    )
    native_binaries.extend(atspi_binaries)
    native_datas.extend(atspi_datas)
    native_hiddenimports.extend([
        "Xlib.display",
        "Xlib.X",
        "Xlib.XK",
        "Xlib.ext.damage",
        "Xlib.ext.randr",
        "Xlib.ext.xfixes",
        "Xlib.ext.xtest",
        "gi",
        "gi.repository",
        *atspi_hiddenimports,
    ])
elif sys.platform.startswith("win"):
    import comtypes.client

    comtypes.client.GetModule("UIAutomationCore.dll")
    native_hiddenimports.extend([
        "comtypes",
        "comtypes.client",
        "comtypes.gen.UIAutomationClient",
        "computer_controller.platforms.windows.native",
        "computer_controller.platforms.windows.semantic",
        "computer_controller.platforms.windows.visual",
    ])
elif sys.platform == "darwin":
    native_hiddenimports.extend([
        "Quartz",
        "AppKit",
        "Foundation",
        "ApplicationServices",
        "ScreenCaptureKit",
        "objc",
        "computer_controller.platforms.macos.native",
        "computer_controller.platforms.macos.visual",
    ])
def remove_incompatible_linux_runtime_binaries(analysis):
    if not sys.platform.startswith("linux"):
        return
    blocked_names = {"libgcc_s.so.1"}
    analysis.binaries = [
        entry
        for entry in analysis.binaries
        if not any(Path(str(part)).name in blocked_names for part in entry[:2])
    ]


a = Analysis(
    [str(entrypoint)],
    pathex=[str(repo_root)] + native_pathex,
    binaries=native_binaries + patched_native_binaries,
    datas=native_datas,
    hiddenimports=[
        "computer_controller",
        "computer_controller.api.auth",
        "computer_controller.api.health_routes",
        "computer_controller.contracts",
        "computer_controller.contracts.actions",
        "computer_controller.contracts.adapters",
        "computer_controller.contracts.base",
        "computer_controller.contracts.envelopes",
        "computer_controller.contracts.errors",
        "computer_controller.contracts.health",
        "computer_controller.contracts.outcomes",
        "computer_controller.contracts.scalars",
        "computer_controller.contracts.scheduler",
        "computer_controller.core.lifespan",
        "computer_controller.core.physical_input",
        "computer_controller.core.resource_keys",
        "computer_controller.core.scheduler",
        "computer_controller.platforms.linux.hyprland",
        "computer_controller.platforms.linux.native",
        "computer_controller.platforms.linux.wayland_tools",
        "computer_controller.platforms.linux.wayland_devices",
        "computer_controller.platforms.linux.visual",
        "computer_controller.platforms.linux.x11",
        "computer_controller.main",
        "computer_controller.services.input_controller",
        "computer_controller.services.input_runner",
        "uvicorn.lifespan.on",
        "uvicorn.lifespan.off",
        "uvicorn.protocols.http.h11_impl",
        "uvicorn.loops.auto",
        "uvicorn.loops.asyncio",
        "fastapi.applications",
        "fastapi.routing",
        "pydantic",
        "re2",
        "rfc8785",
        "service_transport",
        "pyautogui",
        "pyscreeze",
        "PIL",
        "PIL.Image",
        "PIL.ImageGrab",
    ] + native_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[str(repo_root / 'scripts/windows_native_bootstrap.py')] if native_overlay else [],
    excludes=[
        "browser_controller",
        "computer_controller.legacy",
        "http_auth",
        "terminal_controller",
    ],
    noarchive=False,
)

remove_incompatible_linux_runtime_binaries(a)

if native_prefix:
    sys.path.insert(0, str(repo_root / 'scripts'))
    from build_secure_windows import replace_dynamic_zlib
    replace_dynamic_zlib(a, Path(native_prefix))

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='computer_controller',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # Preserve native module hashes for security checks.
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    manifest=windows_manifest,
)
