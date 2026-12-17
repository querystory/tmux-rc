from __future__ import annotations

import json
import os
from base64 import b64encode
from dataclasses import dataclass, field
from ipaddress import ip_address
from urllib.parse import SplitResult, urlsplit

import httpx

_ENV = ("TMUXRC_LLM_API", "TMUXRC_LLM_BASE_URL", "TMUXRC_LLM_MODEL", "TMUXRC_LLM_API_KEY")


class ClassifierConfigError(ValueError):
    pass


class ClassifierHTTPError(Exception):
    def __init__(self, status: int):
        super().__init__(status)
        self.status = status


class InvalidCompletionError(ValueError):
    def __init__(self, usage=None) -> None:
        super().__init__()
        self.usage = usage  # (in, cached, out, cost) when an unusable reply was still billed


@dataclass(frozen=True)
class ClassifierEndpoint:
    api: str
    base_url: SplitResult
    model: str
    key: str = field(repr=False)


def classifier_configured() -> bool:
    """True when a compatible endpoint is opted into.

    A blank value counts as unset: an empty ``TMUXRC_LLM_API=`` must not turn off the
    Vertex route. The key alone does not opt in: it lives in openai.env, outside .env,
    so it stays behind when the other three are removed to go back to Vertex."""
    return any(os.environ.get(n, "").strip() for n in _ENV[:3])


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


def _post(endpoint: ClassifierEndpoint, route: str, payload: dict,
          headers: dict, timeout: float) -> dict:
    # The caller's _with_deadline is the wall-clock bound. httpx owns connect, DNS,
    # redirects and the read; follow_redirects stays off so a 3xx is a status, not a fetch.
    try:
        response = httpx.post(
            endpoint.base_url.geturl().rstrip("/") + route,
            json=payload,
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
        )
    except httpx.TimeoutException:
        raise
    except httpx.RequestError as exc:
        raise ConnectionError(str(exc)) from exc
    if not 200 <= response.status_code < 300:
        raise ClassifierHTTPError(response.status_code)
    try:
        result = json.loads(response.content)
    except ValueError:  # a page (wrong base URL, a proxy login), not an API reply
        raise ClassifierHTTPError(response.status_code) from None
    if not isinstance(result, dict):
        raise InvalidCompletionError
    return result


def _count(data, key: str) -> int:
    value = data.get(key) if isinstance(data, dict) else None
    return value if type(value) is int and value >= 0 else 0


def complete(endpoint: ClassifierEndpoint, system: str | None, text: str, *,
             image_png: bytes | None = None, timeout: float) -> tuple[str, tuple[int, int, int]]:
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
        result = _post(endpoint, "/chat/completions", payload, headers, timeout)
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
        result = _post(endpoint, "/messages", payload, headers, timeout)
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
