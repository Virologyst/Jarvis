"""Reading the phone's notifications from KDE Connect's own D-Bus, on the brain PC.

kdeconnect-cli --list-notifications prints nothing: it asks before its list has loaded. So the
brain asks the KDE Connect daemon itself, over the private message bus the Windows app runs
(dbus-daemon, listening on 127.0.0.1 only, on a port chosen at start). It signs in as the Jarvis
account with that bus's DBUS_COOKIE_SHA1 cookie (in ~/.dbus-keyrings, which only the account can
read), exactly as KDE Connect's own tools do. The cookie is read for the handshake and never
logged, stored or sent anywhere else.

Read-only: activeNotifications and each notification's properties. Nothing is dismissed,
replied to or changed. Blocking (sockets and subprocesses): call it in a thread.
"""
from __future__ import annotations

import csv
import hashlib
import io
import os
import secrets
import socket
import subprocess

from jeepney import DBusAddress, Properties, new_method_call
from jeepney.low_level import MessageType, Parser

SERVICE = "org.kde.kdeconnect"
TIMEOUT_S = 5.0
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class BusError(Exception):
    pass


def _run(args: list[str]) -> str:
    return subprocess.run(args, capture_output=True, text=True, timeout=10,
                          creationflags=_NO_WINDOW).stdout


def desktop_bus_pids(listing: str) -> set[str]:
    """dbus-daemon processes in a desktop session, from `tasklist /FO CSV /NH`. Session 0 (where
    the brain and SSH run) is left out: a KDE Connect started there has no phone, and talking to
    it would hide the real one."""
    return {row[1] for row in csv.reader(io.StringIO(listing))
            if len(row) > 3 and row[0].lower() == "dbus-daemon.exe" and row[3].strip() not in ("", "0")}


def bus_port() -> int:
    """The local port the desktop's KDE Connect message bus (dbus-daemon) listens on."""
    pids = desktop_bus_pids(_run(
        ["tasklist", "/FI", "IMAGENAME eq dbus-daemon.exe", "/FO", "CSV", "/NH"]))
    for line in _run(["netstat", "-ano", "-p", "TCP"]).splitlines():
        p = line.split()
        if len(p) == 5 and p[3] == "LISTENING" and p[4] in pids and p[1].startswith("127.0.0.1:"):
            return int(p[1].rsplit(":", 1)[1])
    raise BusError("KDE Connect isn't running on the brain PC's desktop. It starts when the "
                   "Jarvis account signs in; open it there.")


def bus_address() -> str:
    """For kdeconnect-cli: DBUS_SESSION_BUS_ADDRESS, so it uses the desktop's bus instead of
    starting a second KDE Connect (without the phone) in the brain's own session."""
    return f"tcp:host=127.0.0.1,port={bus_port()}"


def _user_sid() -> str:
    out = _run(["whoami", "/user", "/fo", "csv", "/nh"])
    try:
        return next(csv.reader(io.StringIO(out)))[1]
    except (StopIteration, IndexError):
        raise BusError("couldn't tell which Windows account this is")


class Bus:
    def __init__(self, port: int | None = None):
        self.sock = socket.create_connection(("127.0.0.1", port or bus_port()), TIMEOUT_S)
        self.sock.settimeout(TIMEOUT_S)
        self.parser = Parser()
        self.serial = 0
        try:
            self._auth()
            self.call(DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus",
                                  interface="org.freedesktop.DBus"), "Hello")
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self) -> "Bus":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _line(self) -> str:
        buf = b""
        while not buf.endswith(b"\r\n"):
            ch = self.sock.recv(1)
            if not ch:
                raise BusError("the message bus closed the connection")
            buf += ch
            if len(buf) > 4096:
                raise BusError("unexpected answer from the message bus")
        return buf.decode("ascii", "replace").strip()

    def _auth(self) -> None:
        self.sock.sendall(b"\0AUTH DBUS_COOKIE_SHA1 " + _user_sid().encode().hex().encode()
                          + b"\r\n")
        reply = self._line().split()
        if len(reply) != 2 or reply[0] != "DATA":
            raise BusError("the message bus refused to sign in")
        try:
            context, cookie_id, challenge = bytes.fromhex(reply[1]).decode().split()
        except ValueError:
            raise BusError("unexpected sign-in challenge from the message bus")
        if not context.replace("_", "").isalnum():
            raise BusError("unexpected keyring name from the message bus")
        path = os.path.join(os.path.expanduser("~"), ".dbus-keyrings", context)
        try:
            with open(path, encoding="ascii") as f:
                cookie = next(p[2] for p in (ln.split() for ln in f)
                              if len(p) == 3 and p[0] == cookie_id)
        except (OSError, StopIteration):
            raise BusError("couldn't find the message bus's sign-in cookie for this account")
        mine = secrets.token_hex(16)
        proof = hashlib.sha1(f"{challenge}:{mine}:{cookie}".encode()).hexdigest()
        self.sock.sendall(b"DATA " + f"{mine} {proof}".encode().hex().encode() + b"\r\n")
        if not self._line().startswith("OK"):
            raise BusError("the message bus didn't accept the sign-in")
        self.sock.sendall(b"BEGIN\r\n")

    def call(self, address: DBusAddress, method: str, signature: str | None = None,
             body: tuple = ()) -> tuple:
        msg = (new_method_call(address, method, signature, body) if signature
               else new_method_call(address, method))
        return self._send(msg)

    def _send(self, msg) -> tuple:
        self.serial += 1
        serial = self.serial
        self.sock.sendall(msg.serialise(serial=serial))
        while True:
            data = self.sock.recv(65536)
            if not data:
                raise BusError("the message bus closed the connection")
            for m in self.parser.feed(data):
                if m.header.fields.get(5) != serial:   # 5 = REPLY_SERIAL; skip signals
                    continue
                if m.header.message_type == MessageType.error:
                    raise BusError(f"KDE Connect: {m.body[0] if m.body else 'error'}")
                return m.body

    def properties(self, address: DBusAddress) -> dict:
        (props,) = self._send(Properties(address).get_all())
        return {k: v[1] for k, v in props.items()}


def phone_notifications(device_id: str, port: int | None = None) -> list[dict]:
    """The notifications KDE Connect has from the phone now: appName, title, text, ticker..."""
    base = f"/modules/kdeconnect/devices/{device_id}/notifications"
    try:
        with Bus(port) as bus:
            (ids,) = bus.call(DBusAddress(base, bus_name=SERVICE,
                                          interface="org.kde.kdeconnect.device.notifications"),
                              "activeNotifications")
            out = []
            for i in ids:
                try:
                    out.append(bus.properties(DBusAddress(
                        f"{base}/{i}", bus_name=SERVICE,
                        interface="org.kde.kdeconnect.device.notifications.notification")))
                except BusError:
                    continue    # dismissed while we were reading
            return out
    except (OSError, socket.timeout) as e:
        raise BusError(f"couldn't reach KDE Connect's message bus ({e})")
