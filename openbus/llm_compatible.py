from __future__ import annotations

import json
import os
import socket
import threading
import time
from base64 import b64encode
from concurrent.futures import Future
from contextlib import closing, suppress
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection, LineTooLong
from ipaddress import ip_address
from urllib.parse import SplitResult, urlsplit

_ENV = ("TMUXRC_LLM_API", "TMUXRC_LLM_BASE_URL", "TMUXRC_LLM_MODEL", "TMUXRC_LLM_API_KEY")
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_CHUNK_LINE = 65536
_dns_slots = threading.BoundedSemaphore(4)


class ClassifierConfigError(ValueError):
    pass


class ClassifierHTTPError(Exception):
    def __init__(self, status: int):
        super().__init__(status)
        self.status = status


class InvalidCompletionError(ValueError):
    pass


@dataclass(frozen=True)
class ClassifierEndpoint:
    api: str
    base_url: SplitResult
    model: str
    key: str = field(repr=False)


def classifier_configured() -> bool:
    return any(name in os.environ for name in _ENV)


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def classifier_endpoint() -> ClassifierEndpoint | None:
    if not classifier_configured():
        return None
    api, base, model, key = (os.environ.get(name, "").strip() for name in _ENV)
    if api not in ("openai", "anthropic") or not base or not model:
        raise ClassifierConfigError(
            "Set TMUXRC_LLM_API (openai or anthropic), TMUXRC_LLM_BASE_URL and TMUXRC_LLM_MODEL"
        )
    try:
        url = urlsplit(base)
        port = url.port
    except ValueError:
        raise ClassifierConfigError("Invalid TMUXRC_LLM_BASE_URL") from None
    if (url.scheme not in ("http", "https") or not url.hostname or port == 0
            or url.username is not None or "?" in base or "#" in base
            or not base.isascii() or not base.isprintable() or " " in base):
        raise ClassifierConfigError("Invalid TMUXRC_LLM_BASE_URL")
    if url.scheme == "http" and not _loopback(url.hostname):
        raise ClassifierConfigError("TMUXRC_LLM_BASE_URL requires HTTPS outside loopback")
    if key and (not key.isascii() or not key.isprintable()):
        raise ClassifierConfigError("Invalid TMUXRC_LLM_API_KEY")
    return ClassifierEndpoint(api, url, model, key)


def _addresses(host: str, port: int, timeout: float) -> list:
    if host == "localhost":
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port)),
                (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("::1", port, 0, 0))]
    try:
        ip_address(host)
    except ValueError:
        pass
    else:
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)

    if not _dns_slots.acquire(blocking=False):
        raise TimeoutError
    future = Future()

    def resolve():
        try:
            future.set_result(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except (OSError, ValueError) as exc:
            future.set_exception(exc)
        finally:
            _dns_slots.release()

    try:
        threading.Thread(target=resolve, daemon=True, name="classifier-dns").start()
    except RuntimeError:
        _dns_slots.release()
        raise
    return future.result(timeout=timeout)


class _RequestDeadline:
    def __init__(self, deadline: float):
        self.deadline = deadline
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None
        self._timer = threading.Timer(self.remaining(), self._interrupt)
        self._timer.daemon = True

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def __enter__(self):
        self._timer.start()
        return self

    def __exit__(self, *exc):
        self._timer.cancel()
        self._close()

    def _close(self) -> None:
        with self._lock:
            if self._socket is not None:
                self._socket.close()
                self._socket = None

    def _interrupt(self) -> None:
        with self._lock, suppress(OSError):
            if self._socket is not None:
                self._socket.shutdown(socket.SHUT_RDWR)

    def connect(self, address: tuple[str, int], timeout: float, source_address=None):
        error = OSError("Classifier endpoint has no usable addresses")
        for family, kind, proto, _, peer in _addresses(*address, min(timeout, self.remaining())):
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                with self._lock:
                    sock.settimeout(min(timeout, self.remaining()))
                    self._socket = sock.dup()
                if source_address is not None:
                    sock.bind(source_address)
                sock.connect(peer)
            except OSError as exc:
                if sock is not None:
                    sock.close()
                self._close()
                self.remaining()
                error = exc
            else:
                return sock
        raise error


class _ClassifierResponse(HTTPResponse):
    def _read_next_chunk_size(self) -> int:
        line = self.fp.readline(_MAX_CHUNK_LINE + 1)
        if len(line) > _MAX_CHUNK_LINE:
            raise LineTooLong("chunk size")
        if not line.endswith(b"\r\n"):
            raise HTTPException("invalid chunk size")
        size, separator, _ = line[:-2].partition(b";")
        if separator:
            size = size.rstrip(b" \t")
        if not size or size.strip(b"0123456789abcdefABCDEF"):
            raise HTTPException("invalid chunk size")
        return int(size, 16)


class _HTTPConnection(HTTPConnection):
    response_class = _ClassifierResponse

    def __init__(self, host, port, *, timeout, clock):
        super().__init__(host, port, timeout=timeout)
        self._create_connection = clock.connect


class _HTTPSConnection(HTTPSConnection):
    response_class = _ClassifierResponse

    def __init__(self, host, port, *, timeout, clock):
        super().__init__(host, port, timeout=timeout)
        self._create_connection = clock.connect


def _read_response(response, clock: _RequestDeadline) -> bytes:
    if not 200 <= response.status < 300:
        raise ClassifierHTTPError(response.status)
    if response.length is not None and response.length > _MAX_RESPONSE_BYTES:
        raise InvalidCompletionError
    body = response.read(_MAX_RESPONSE_BYTES + 1)
    clock.remaining()
    if len(body) > _MAX_RESPONSE_BYTES or response.length:
        raise InvalidCompletionError
    return body


def _post(endpoint: ClassifierEndpoint, route: str, payload: dict,
          headers: dict, timeout: float, deadline: float) -> dict:
    url = endpoint.base_url
    connect = _HTTPSConnection if url.scheme == "https" else _HTTPConnection
    port = url.port or connect.default_port
    with _RequestDeadline(deadline) as clock, closing(
        connect(url.hostname, port, timeout=timeout, clock=clock)
    ) as conn:
        try:
            conn.request("POST", url.path.rstrip("/") + route, json.dumps(payload).encode(),
                         {"Content-Type": "application/json", **headers})
            with conn.getresponse() as response:
                body = _read_response(response, clock)
        except (OSError, HTTPException):
            clock.remaining()
            raise
    result = json.loads(body)
    if not isinstance(result, dict):
        raise InvalidCompletionError
    return result


def _count(data, key: str) -> int:
    value = data.get(key) if isinstance(data, dict) else None
    return value if type(value) is int and value >= 0 else 0


def complete(endpoint: ClassifierEndpoint, system: str | None, text: str, *,
             image_png: bytes | None = None, timeout: float,
             deadline: float) -> tuple[str, tuple[int, int, int]]:
    image = b64encode(image_png).decode("ascii") if image_png is not None else None
    messages = []
    payload = {"model": endpoint.model, "messages": messages, "temperature": 0}
    if endpoint.api == "openai":
        if system is not None:
            messages.append({"role": "system", "content": system})
            payload["response_format"] = {"type": "json_object"}
        content = text if image is None else [
            {"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image}"}},
        ]
        messages.append({"role": "user", "content": content})
        headers = {"Authorization": f"Bearer {endpoint.key}"} if endpoint.key else {}
        result = _post(endpoint, "/chat/completions", payload, headers, timeout, deadline)
        try:
            answer = result["choices"][0]["message"]["content"]
        except (KeyError, TypeError, IndexError):
            raise InvalidCompletionError from None
        usage = result.get("usage")
        prompt = _count(usage, "prompt_tokens")
        details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else None
        cached = min(prompt, _count(details, "cached_tokens"))
        output = _count(usage, "completion_tokens")
    else:
        if system is not None:
            payload["system"] = system
        payload["max_tokens"] = 8192 if system is not None else 256
        content = [{"type": "text", "text": text}]
        if image is not None:
            content.append({"type": "image", "source": {
                "type": "base64", "media_type": "image/png", "data": image,
            }})
        messages.append({"role": "user", "content": content})
        headers = {"anthropic-version": "2023-06-01"}
        if endpoint.key:
            headers["x-api-key"] = endpoint.key
        result = _post(endpoint, "/messages", payload, headers, timeout, deadline)
        blocks = result.get("content")
        if not isinstance(blocks, list):
            raise InvalidCompletionError
        answer = "\n".join(block["text"] for block in blocks if isinstance(block, dict)
                           and block.get("type") == "text" and isinstance(block.get("text"), str))
        usage = result.get("usage")
        cached = _count(usage, "cache_read_input_tokens")
        prompt = (
            _count(usage, "input_tokens") + _count(usage, "cache_creation_input_tokens") + cached
        )
        output = _count(usage, "output_tokens")
    if not isinstance(answer, str) or not answer.strip():
        raise InvalidCompletionError
    return answer, (prompt, cached, output)
