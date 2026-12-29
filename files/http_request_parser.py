#!/usr/bin/env python3
"""Strict HTTP request parser for the ExpressVPN control server.

Reads one HTTP/1.x request from stdin and emits a compact JSON description on
stdout. Input/limit errors are returned as JSON error objects so the Bash
handler can always produce an HTTP JSON response instead of crashing or
closing silently.

Limits (bytes) are passed as argv:
  argv[1] max request-line bytes
  argv[2] max header-section bytes
  argv[3] max header count
  argv[4] max request body bytes
"""

from __future__ import annotations

import base64
import json
import re
import sys
from typing import Any


TOKEN_RE = re.compile(rb"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
DIGITS_RE = re.compile(r"^[0-9]+$")


class RequestError(Exception):
    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def emit_error(status: str, message: str) -> None:
    print(json.dumps({"ok": False, "status": status, "message": message}, separators=(",", ":")))


def read_line(stream: Any, limit: int, what: str) -> bytes | None:
    """Read one line bounded to limit bytes excluding line ending."""
    data = stream.readline(limit + 2)
    if data == b"":
        return None
    has_newline = data.endswith(b"\n")
    content = data[:-1] if has_newline else data
    if content.endswith(b"\r"):
        content = content[:-1]
    if len(content) > limit:
        raise RequestError("413 Payload Too Large", f"{what} exceeds {limit} bytes")
    if not has_newline:
        raise RequestError("400 Bad Request", f"Malformed {what}: missing line ending")
    if b"\r" in content:
        raise RequestError("400 Bad Request", f"Malformed {what}: bare carriage return")
    return content


def parse_request(max_line: int, max_header_bytes: int, max_header_count: int, max_body: int) -> dict[str, Any]:
    stream = sys.stdin.buffer

    request_line = read_line(stream, max_line, "request line")
    if request_line is None:
        raise RequestError("400 Bad Request", "Empty request")
    if not request_line:
        raise RequestError("400 Bad Request", "Malformed request line")
    if any(byte < 0x20 or byte == 0x7F for byte in request_line):
        raise RequestError("400 Bad Request", "Malformed request line")

    parts = request_line.split(b" ")
    if len(parts) != 3:
        raise RequestError("400 Bad Request", "Malformed request line")
    method_bytes, target_bytes, version_bytes = parts
    if not method_bytes or not target_bytes or not version_bytes:
        raise RequestError("400 Bad Request", "Malformed request line")
    if not TOKEN_RE.match(method_bytes):
        raise RequestError("400 Bad Request", "Invalid request method")
    if version_bytes not in (b"HTTP/1.0", b"HTTP/1.1"):
        raise RequestError("400 Bad Request", "Unsupported HTTP version")
    if not target_bytes.startswith(b"/"):
        raise RequestError("400 Bad Request", "Invalid request target")
    if any(byte < 0x21 or byte > 0x7E for byte in target_bytes):
        raise RequestError("400 Bad Request", "Invalid request target")

    method = method_bytes.decode("ascii")
    target = target_bytes.decode("ascii")
    version = version_bytes.decode("ascii")

    authorization = ""
    api_key = ""
    content_length = 0
    seen_content_length = False
    header_bytes = 0
    header_count = 0

    while True:
        line = read_line(stream, max_header_bytes, "header")
        if line is None:
            raise RequestError("400 Bad Request", "Incomplete request headers")
        if line == b"":
            break

        header_count += 1
        if header_count > max_header_count:
            raise RequestError("413 Payload Too Large", f"Too many request headers (max {max_header_count})")
        header_bytes += len(line) + 2
        if header_bytes > max_header_bytes:
            raise RequestError("413 Payload Too Large", f"Request headers exceed {max_header_bytes} bytes")

        if line[:1] in (b" ", b"\t"):
            raise RequestError("400 Bad Request", "Obsolete header folding is not supported")
        if b":" not in line:
            raise RequestError("400 Bad Request", "Malformed request header")
        name_bytes, value_bytes = line.split(b":", 1)
        if not name_bytes or not TOKEN_RE.match(name_bytes):
            raise RequestError("400 Bad Request", "Invalid request header name")
        value_bytes = value_bytes.strip(b" \t")
        if any(byte < 0x20 and byte != 0x09 or byte == 0x7F for byte in value_bytes):
            raise RequestError("400 Bad Request", "Invalid request header value")

        name = name_bytes.decode("ascii").lower()
        value = value_bytes.decode("latin-1")

        if name == "content-length":
            if seen_content_length:
                raise RequestError("400 Bad Request", "Duplicate Content-Length header")
            if not DIGITS_RE.match(value):
                raise RequestError("400 Bad Request", "Invalid Content-Length header")
            if len(value) > 20 or int(value) > max_body:
                raise RequestError("413 Payload Too Large", f"Request body exceeds {max_body} bytes")
            content_length = int(value)
            seen_content_length = True
        elif name == "transfer-encoding":
            raise RequestError("400 Bad Request", "Transfer-Encoding is not supported")
        elif name == "authorization":
            authorization = value
        elif name == "x-api-key":
            api_key = value

    body = b""
    if content_length > 0:
        chunks: list[bytes] = []
        remaining = content_length
        while remaining > 0:
            chunk = stream.read(remaining)
            if not chunk:
                raise RequestError("400 Bad Request", "Incomplete request body")
            chunks.append(chunk)
            remaining -= len(chunk)
        body = b"".join(chunks)
    if b"\x00" in body:
        raise RequestError("400 Bad Request", "Request body contains a NUL byte")

    return {
        "ok": True,
        "method": method,
        "path": target,
        "version": version,
        "authorization": authorization,
        "api_key": api_key,
        "content_length": content_length,
        "body_b64": base64.b64encode(body).decode("ascii"),
    }


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        emit_error("500 Internal Server Error", "Request parser configuration error")
        return 0
    try:
        limits = [int(value) for value in argv]
        if any(value <= 0 for value in limits):
            raise ValueError("limits must be positive")
    except ValueError:
        emit_error("500 Internal Server Error", "Request parser configuration error")
        return 0
    try:
        result = parse_request(*limits)
    except RequestError as exc:
        emit_error(exc.status, exc.message)
    except Exception:
        emit_error("500 Internal Server Error", "Request parsing failed")
    else:
        print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
