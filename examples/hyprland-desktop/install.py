#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0
"""Install this example for the current user. Starting the tray is separate."""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf


def install(path, content, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        staged.write_bytes(content)
        staged.chmod(mode)
        os.replace(staged, path)


def install_icons(source, data):
    theme = data / "icons/hicolor"
    for icon in (source / "icons").glob("noca-desktop*.svg"):
        install(theme / "scalable/apps" / icon.name, icon.read_bytes())
        for size in (16, 22, 24, 32, 48, 128):
            pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_size(str(icon), size, size)
            _, png = pixbuf.save_to_bufferv("png", [], [])
            install(theme / f"{size}x{size}/apps" / (icon.stem + ".png"), png)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--existing-entry", help="reuse a desktop entry already integrated with noca_tasks")
    args = parser.parse_args()
    home = Path.home()
    library = home / ".local/lib/noca-desktop"
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    entry = args.existing_entry or "noca-desktop.desktop"
    if not re.fullmatch(r"[A-Za-z0-9_-]+[.]desktop", entry):
        parser.error("Expected a desktop entry filename")
    desktop = data / "applications" / entry
    if args.existing_entry and not desktop.is_file():
        parser.error("Desktop entry does not exist")
    if not args.existing_entry and not os.access(home / ".local/bin/noca-agent", os.X_OK):
        parser.error("Install an executable standalone agent wrapper at ~/.local/bin/noca-agent first")
    if not data.is_absolute() or not config.is_absolute() or any(c in str(home) + str(data) for c in '"$%\\\n\r`'):
        parser.error("Use absolute installation paths without shell or desktop-entry expansions")

    source = Path(__file__).resolve().parent
    for name in ("noca_tasks.py", "noca_ipc.py", "tray.py"):
        install(library / name, (source / name).read_bytes(), 0o700)
    install_icons(source, data)
    if not args.existing_entry:
        install(desktop, f"""[Desktop Entry]
Type=Application
Name=NOCA
Comment=Run desktop tasks with the standalone NOCA agent
Terminal=true
Icon=noca-desktop
Exec=/usr/bin/python3 -B "{library}/noca_tasks.py" --agent "{home}/.local/bin/noca-agent"
Categories=Utility;
""".encode())
    install(config / "systemd/user/noca-desktop-tray.service", f"""[Unit]
Description=NOCA desktop task reviews and permissions
PartOf=graphical-session.target
After=graphical-session-pre.target

[Service]
Type=exec
ExecStart=/usr/bin/python3 -B "{library}/tray.py" --desktop "{desktop}"
Restart=on-failure
RestartSec=5
UMask=0077

[Install]
WantedBy=graphical-session.target
""".encode())
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", str(desktop.parent)], check=True)
    print(f"Installed noca-desktop-tray.service for {desktop.name}")


if __name__ == "__main__":
    main()
