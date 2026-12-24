# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0

"""One private Linux socket per review. The terminal alone talks to the agent."""

import fcntl
import itertools
import json
import os
from pathlib import Path
import socket
import stat
import struct


_LIMIT = 64 * 1024
_KEYS = itertools.count(1)


def _path(create=False):
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", ""))
    directory = runtime / "noca-desktop"
    if not runtime.is_absolute():
        raise OSError("Missing private user runtime directory")
    for path in (runtime, directory):
        if create and path == directory:
            path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("Unsafe user runtime directory")
    return str(directory / "tray.sock")


def _same_user(sock):
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    return struct.unpack("iII", creds)[1] == os.getuid()


def _send(sock, message):
    packet = json.dumps(message, ensure_ascii=False, allow_nan=False).encode()
    if len(packet) > _LIMIT or sock.send(packet) != len(packet):
        raise OSError("Cannot send tray message")


def receive(sock):
    """Read one complete packet. A closed socket or malformed packet grants nothing."""
    try:
        packet = sock.recv(_LIMIT + 1)
        if len(packet) <= _LIMIT:
            message = json.loads(packet.decode())
            if isinstance(message, dict):
                return message
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _connect(message):
    sock = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        sock.settimeout(1)
        sock.connect(_path())
        if not _same_user(sock):
            raise OSError("Unexpected tray owner")
        _send(sock, message)
        return sock
    except (OSError, TypeError, ValueError, RecursionError):
        if sock is not None:
            sock.close()
        return None


def take_mode():
    """Only the tray can arm a mode. Absence or failure always means Ask."""
    sock = _connect({"op": "take"})
    if sock is not None:
        with sock:
            result = receive(sock)
            if result in ({"mode": "once"}, {"mode": "session"}):
                return result["mode"]
    return "ask"


def open_review(request):
    """Close the returned socket to withdraw the notification and dialog."""
    return _connect({"op": "review", "request": request})


def _valid(request):
    if not isinstance(request, dict) or "expires" not in request:
        return False
    for key in ("task", "question", "details"):
        text = request.get(key)
        if not isinstance(text, str) or "\0" in text or not _utf8(text):
            return False
    expiry = request["expires"]
    return (isinstance(request.get("approval"), bool) and isinstance(request.get("refresh"), bool)
            and (expiry is None or (type(expiry) in (int, float) and 0 <= expiry < 2**53)))


def _utf8(text):
    # JSON escapes may encode lone surrogates which GTK cannot display.
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


class Server:
    """GLib runs all callbacks, including consumption of the one-task permission."""

    def __init__(self, take_mode, on_open, on_close):
        from gi.repository import GLib

        self.glib = GLib
        self.take_mode, self.on_open, self.on_close = take_mode, on_open, on_close
        self.clients = {}
        self.open = set()
        self.path = _path(create=True)
        self.lock = os.open(os.path.dirname(self.path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            # Only remove an abandoned socket while holding the directory lock.
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.lexists(self.path):
                old = os.lstat(self.path)
                if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.getuid():
                    raise OSError("Unexpected file at tray socket path")
                os.unlink(self.path)
            self.listener.bind(self.path)
            self.inode = os.lstat(self.path).st_ino
            self.listener.setblocking(False)
            self.listener.listen()
            self.watch = GLib.io_add_watch(self.listener.fileno(), GLib.PRIORITY_DEFAULT,
                                           GLib.IO_IN, self._accept)
        except Exception:
            self.listener.close()
            os.close(self.lock)
            raise

    def _accept(self, _fd, _condition):
        try:
            conn, _ = self.listener.accept()
        except OSError:
            return True
        conn.setblocking(False)
        if not _same_user(conn):
            conn.close()
            return True
        key = next(_KEYS)
        glib = self.glib
        source = glib.io_add_watch(conn.fileno(), glib.PRIORITY_DEFAULT,
                                   glib.IO_IN | glib.IO_HUP | glib.IO_ERR, self._read, key)
        self.clients[key] = conn, source
        return True

    def _read(self, _fd, condition, key):
        if key in self.open or condition & (self.glib.IO_HUP | self.glib.IO_ERR):
            self._drop(key)
            return False
        message = receive(self.clients[key][0]) or {}
        if message == {"op": "take"}:
            self.reply(key, {"mode": self.take_mode()})
        elif message.get("op") == "review" and _valid(message.get("request")):
            self.open.add(key)
            self.on_open(key, message["request"])
        else:
            self._drop(key)
        return key in self.clients

    def reply(self, key, message):
        if key not in self.clients:
            return
        try:
            _send(self.clients[key][0], message)
        except (OSError, TypeError, ValueError, RecursionError):
            pass
        self._drop(key)

    def _drop(self, key):
        conn, source = self.clients.pop(key)
        self.glib.source_remove(source)
        conn.close()
        if key in self.open:
            self.open.remove(key)
            self.on_close(key)

    def close(self):
        if self.listener.fileno() < 0:
            return
        self.glib.source_remove(self.watch)
        self.listener.close()
        for key in list(self.clients):
            self._drop(key)
        try:
            if os.path.lexists(self.path) and os.lstat(self.path).st_ino == self.inode:
                os.unlink(self.path)
        finally:
            os.close(self.lock)
