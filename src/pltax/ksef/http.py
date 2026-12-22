"""Cienka warstwa HTTP: bazowy URL, Bearer, ponawianie po 429, czytelne błędy."""

import json
import logging
import time

import httpx

from .env import Environment

log = logging.getLogger(__name__)


class KsefError(Exception):
    def __init__(self, message: str, *, status: int | None = None, body: object = None):
        super().__init__(message)
        self.status = status
        self.body = body


class KsefHttp:
    def __init__(self, env: Environment, *, timeout: float = 60.0, max_retries: int = 5,
                 transport: httpx.BaseTransport | None = None):
        self.env = env
        self.max_retries = max_retries
        self._client = httpx.Client(
            base_url=env.base_url,
            timeout=timeout,
            transport=transport,
            headers={"Accept": "application/json", "X-Error-Format": "problem-details"},
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def request(self, method: str, path: str, *, bearer: str | None = None, **kwargs) -> httpx.Response:
        headers = dict(kwargs.pop("headers", None) or {})
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        for attempt in range(self.max_retries + 1):
            resp = self._client.request(method, path, headers=headers, **kwargs)
            if resp.status_code == 429 and attempt < self.max_retries:
                wait = _retry_after(resp)
                log.warning("429 Too Many Requests na %s, czekam %ss", path, wait)
                time.sleep(wait)
                continue
            if resp.is_error:
                raise _error(resp)
            return resp
        raise AssertionError("unreachable")

    def get(self, path: str, **kw) -> httpx.Response:
        return self.request("GET", path, **kw)

    def post(self, path: str, **kw) -> httpx.Response:
        return self.request("POST", path, **kw)


def _retry_after(resp: httpx.Response) -> float:
    try:
        return max(1.0, float(resp.headers.get("Retry-After", "10")))
    except ValueError:
        return 10.0


def _error(resp: httpx.Response) -> KsefError:
    try:
        body = resp.json()
    except ValueError:
        body = resp.text
    detail = body
    if isinstance(body, dict):
        # Problem Details (RFC 7807) albo starszy format ExceptionResponse; pokazujemy wszystko poza śmieciami
        extra = {k: v for k, v in body.items() if k not in ("type", "title", "status", "instance", "traceId")}
        detail = body.get("title") or ""
        if extra:
            detail += " " + json.dumps(extra, ensure_ascii=False)
    return KsefError(
        f"{resp.request.method} {resp.request.url.path} -> HTTP {resp.status_code}: {detail}",
        status=resp.status_code,
        body=body,
    )
