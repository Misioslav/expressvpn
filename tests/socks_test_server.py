#!/usr/bin/env python3
"""Minimal SOCKS5 test server used by credential-free SOCKS integration tests.

Mimics the relevant CLI/behavior subset of rofl0r/microsocks:
- -i/-p bind address and port
- -q, -0 (scrub -u/-P from argv), -1 (cache auth per source IP)
- -w whitelist source IPs that bypass authentication
- -u/-P RFC 1929 username/password authentication
- CONNECT command tunneling

It is test-only: it never connects anywhere except targets requested by a local
test client, and uses no external network.
"""

from __future__ import annotations

import ipaddress
import os
import select
import socket
import socketserver
import sys
import threading
from pathlib import Path
from typing import Any


def _parse_args(argv: list[str]) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": False,
        "scrub": False,
        "auth_once": False,
        "whitelist": "",
        "user": "",
        "password": "",
        "listen_ip": "0.0.0.0",
        "listen_port": 1080,
    }
    scrubbed = os.environ.get("FAKE_MICROSOCKS_SCRUBBED") == "1"
    if scrubbed:
        opts["user"] = os.environ.get("FAKE_MICROSOCKS_USER", "")
        opts["password"] = os.environ.get("FAKE_MICROSOCKS_PASS", "")
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "-q":
            opts["quiet"] = True
        elif arg == "-0":
            opts["scrub"] = True
        elif arg == "-1":
            opts["auth_once"] = True
        elif arg == "-w":
            i += 1
            opts["whitelist"] = argv[i] if i < len(argv) else ""
        elif arg == "-u":
            i += 1
            if not scrubbed:
                opts["user"] = argv[i] if i < len(argv) else ""
        elif arg == "-P":
            i += 1
            if not scrubbed:
                opts["password"] = argv[i] if i < len(argv) else ""
        elif arg == "-i":
            i += 1
            opts["listen_ip"] = argv[i] if i < len(argv) else "0.0.0.0"
        elif arg == "-p":
            i += 1
            raw = argv[i] if i < len(argv) else "1080"
            try:
                opts["listen_port"] = int(raw)
            except ValueError:
                raise SystemExit(f"invalid port: {raw}") from None
        else:
            raise SystemExit(f"unsupported option: {arg}")
        i += 1
    return opts


def _scrub_argv_if_requested(opts: dict[str, Any], original_argv: list[str]) -> None:
    if not opts["scrub"] or os.environ.get("FAKE_MICROSOCKS_SCRUBBED") == "1":
        return
    if "-u" not in original_argv and "-P" not in original_argv:
        return
    env = os.environ.copy()
    env["FAKE_MICROSOCKS_SCRUBBED"] = "1"
    env["FAKE_MICROSOCKS_USER"] = opts["user"]
    env["FAKE_MICROSOCKS_PASS"] = opts["password"]
    new_argv = [sys.executable, os.path.abspath(__file__)]
    if opts["quiet"]:
        new_argv.append("-q")
    if opts["auth_once"]:
        new_argv.append("-1")
    if opts["whitelist"]:
        new_argv.extend(["-w", opts["whitelist"]])
    new_argv.extend(["-i", opts["listen_ip"], "-p", str(opts["listen_port"])])
    os.execve(sys.executable, new_argv, env)


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ConnectionError("eof")
        data += chunk
    return data


def _whitelisted(client_ip: str, whitelist: str) -> bool:
    if not whitelist:
        return False
    for entry in whitelist.replace(",", " ").split():
        try:
            if ipaddress.ip_address(client_ip) in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            if entry == client_ip:
                return True
    return False


class SocksState:
    def __init__(self, opts: dict[str, Any]) -> None:
        self.opts = opts
        self.lock = threading.Lock()
        self.authenticated_ips: set[str] = set()


class SocksHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        state: SocksState = self.server.state  # type: ignore[attr-defined]
        opts = state.opts
        client = self.request
        client.settimeout(5.0)
        try:
            header = _recv_exact(client, 2)
            if header[0] != 5:
                return
            methods = list(_recv_exact(client, header[1]))
            client_ip = self.client_address[0]
            has_creds = bool(opts["user"] and opts["password"])
            bypass = _whitelisted(client_ip, opts["whitelist"])
            if opts["auth_once"]:
                with state.lock:
                    bypass = bypass or client_ip in state.authenticated_ips
            if bypass or not has_creds:
                if 0x00 not in methods:
                    client.sendall(b"\x05\xff")
                    return
                client.sendall(b"\x05\x00")
                need_auth = False
            else:
                if 0x02 not in methods:
                    client.sendall(b"\x05\xff")
                    return
                client.sendall(b"\x05\x02")
                need_auth = True

            if need_auth:
                auth_ver = _recv_exact(client, 1)
                if auth_ver != b"\x01":
                    client.sendall(b"\x01\x01")
                    return
                ulen = _recv_exact(client, 1)[0]
                username = _recv_exact(client, ulen).decode("utf-8", errors="replace")
                plen = _recv_exact(client, 1)[0]
                password = _recv_exact(client, plen).decode("utf-8", errors="replace")
                if username != opts["user"] or password != opts["password"]:
                    client.sendall(b"\x01\x01")
                    return
                client.sendall(b"\x01\x00")
                if opts["auth_once"]:
                    with state.lock:
                        state.authenticated_ips.add(client_ip)

            request = _recv_exact(client, 4)
            if request[0] != 5 or request[1] != 1:
                client.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            atyp = request[3]
            if atyp == 1:
                host = socket.inet_ntoa(_recv_exact(client, 4))
            elif atyp == 3:
                length = _recv_exact(client, 1)[0]
                host = _recv_exact(client, length).decode("ascii")
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, _recv_exact(client, 16))
            else:
                client.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            port = int.from_bytes(_recv_exact(client, 2), "big")
            try:
                remote = socket.create_connection((host, port), timeout=5.0)
            except OSError:
                client.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            try:
                client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
                self._relay(client, remote)
            finally:
                remote.close()
        except (ConnectionError, OSError, socket.timeout):
            return

    @staticmethod
    def _relay(left: socket.socket, right: socket.socket) -> None:
        left.setblocking(False)
        right.setblocking(False)
        open_sockets = [left, right]
        while open_sockets:
            readable, _, _ = select.select(open_sockets, [], [], 1.0)
            if not readable:
                continue
            for sock in readable:
                try:
                    data = sock.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                other = right if sock is left else left
                try:
                    other.setblocking(True)
                    other.sendall(data)
                    other.setblocking(False)
                except OSError:
                    return


class SocksServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main(argv: list[str]) -> int:
    opts = _parse_args(argv)
    if opts["auth_once"] or opts["whitelist"]:
        if not (opts["user"] and opts["password"]):
            print("error: -1/-w options must be used together with user/pass", file=sys.stderr)
            return 1
    if bool(opts["user"]) != bool(opts["password"]):
        print("error: both -u and -P must be set", file=sys.stderr)
        return 1
    _scrub_argv_if_requested(opts, argv)

    bind_ip = opts["listen_ip"]
    port = int(opts["listen_port"])
    host = "127.0.0.1" if bind_ip in ("", "0.0.0.0", "*") else bind_ip
    if host in ("::", "::0"):
        host = "::1"
    address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
    SocksServer.address_family = address_family
    try:
        server = SocksServer((host, port), SocksHandler)
    except OSError as exc:
        print(f"bind failed: {exc}", file=sys.stderr)
        return 1
    server.state = SocksState(opts)  # type: ignore[attr-defined]
    pid_file = os.environ.get("FAKE_MICROSOCKS_PID_FILE", "")
    if pid_file:
        Path(pid_file).write_text(f"{os.getpid()}\n", encoding="utf-8")
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
