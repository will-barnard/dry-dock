"""Async brew-bucket client for the orchestrator.

A port of brew-bucket's drop-in clients (clients/brew_bucket.py uses
`requests`, which would block the event loop). Everything streams: a site
tarball with its seed media can be hundreds of MB, and neither direction ever
holds a whole object in memory.

Status codes worth branching on (from BREW-BUCKET-API.md):
  503  the NAS storage node is asleep, rebooting or off the LAN — transient
  507  quota exceeded — retrying never helps
  404  no such object
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote

import httpx
import structlog

from app.config import get_settings

log = structlog.get_logger()


class BrewBucketError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def transient(self) -> bool:
        # No status = connection failure; 502/503/504 = the NAS or the mini.
        return self.status is None or self.status in (502, 503, 504)


def _encode(key: str) -> str:
    return "/".join(quote(part, safe="") for part in key.split("/"))


async def _raise_for(res: httpx.Response) -> None:
    if res.status_code < 400:
        return
    try:
        await res.aread()
        msg = res.json().get("error") or f"HTTP {res.status_code}"
    except Exception:
        msg = f"HTTP {res.status_code}"
    raise BrewBucketError(msg, res.status_code)


class BrewBucket:
    def __init__(self, base_url: str, api_key: str, timeout: float = 60.0) -> None:
        if not base_url or not api_key:
            raise ValueError("brew-bucket base_url and api_key are required")
        self.base = base_url.rstrip("/") + "/api/v1"
        self.headers = {"x-api-key": api_key}
        # Connect/read timeouts only; a large transfer may take as long as it
        # takes as long as bytes keep moving.
        self.timeout = httpx.Timeout(timeout, read=timeout, write=timeout, pool=timeout)

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(headers=self.headers, timeout=self.timeout, follow_redirects=True)

    async def list(self, bucket: str, prefix: str = "", limit: int = 200) -> list[dict[str, Any]]:
        """Every object under `prefix`, following cursors."""
        out: list[dict[str, Any]] = []
        cursor = ""
        async with self._client() as c:
            while True:
                try:
                    res = await c.get(
                        f"{self.base}/b/{quote(bucket)}/o",
                        params={"prefix": prefix, "cursor": cursor, "limit": str(limit)},
                    )
                except httpx.HTTPError as exc:
                    raise BrewBucketError(str(exc)) from exc
                await _raise_for(res)
                data = res.json()
                out.extend(data.get("objects") or [])
                cursor = data.get("next_cursor") or data.get("cursor") or ""
                if not cursor or not data.get("objects"):
                    return out

    async def head(self, bucket: str, key: str) -> dict[str, Any] | None:
        async with self._client() as c:
            try:
                res = await c.head(f"{self.base}/b/{quote(bucket)}/o/{_encode(key)}")
            except httpx.HTTPError as exc:
                raise BrewBucketError(str(exc)) from exc
        if res.status_code == 404:
            return None
        await _raise_for(res)
        return {
            "size": int(res.headers.get("content-length") or 0),
            "content_type": res.headers.get("content-type"),
            "hash": (res.headers.get("etag") or "").strip('"'),
        }

    async def get_json(self, bucket: str, key: str, max_bytes: int = 2_000_000) -> Any:
        async with self._client() as c:
            try:
                res = await c.get(f"{self.base}/b/{quote(bucket)}/o/{_encode(key)}")
            except httpx.HTTPError as exc:
                raise BrewBucketError(str(exc)) from exc
            await _raise_for(res)
            if len(res.content) > max_bytes:
                raise BrewBucketError(f"{key} is larger than {max_bytes} bytes")
            return res.json()

    async def download(self, bucket: str, key: str, dest: Path, max_bytes: int | None = None) -> int:
        """Stream an object to `dest`. Returns bytes written."""
        written = 0
        async with self._client() as c:
            try:
                async with c.stream("GET", f"{self.base}/b/{quote(bucket)}/o/{_encode(key)}") as res:
                    await _raise_for(res)
                    with dest.open("wb") as fh:
                        async for chunk in res.aiter_bytes(1 << 20):
                            written += len(chunk)
                            if max_bytes is not None and written > max_bytes:
                                raise BrewBucketError(f"{key} exceeds the {max_bytes // 1048576} MB import limit")
                            fh.write(chunk)
            except httpx.HTTPError as exc:
                raise BrewBucketError(str(exc)) from exc
        return written

    async def stream(self, bucket: str, key: str) -> tuple[AsyncIterator[bytes], dict[str, str]]:
        """Open an object for proxying to a browser. Caller must exhaust the
        iterator (it closes the connection when done)."""
        c = self._client()
        req = c.build_request("GET", f"{self.base}/b/{quote(bucket)}/o/{_encode(key)}")
        try:
            res = await c.send(req, stream=True)
        except httpx.HTTPError as exc:
            await c.aclose()
            raise BrewBucketError(str(exc)) from exc
        if res.status_code >= 400:
            try:
                await _raise_for(res)
            finally:
                await res.aclose()
                await c.aclose()

        async def body() -> AsyncIterator[bytes]:
            try:
                async for chunk in res.aiter_bytes(1 << 20):
                    yield chunk
            finally:
                await res.aclose()
                await c.aclose()

        headers = {k: v for k, v in res.headers.items() if k.lower() in ("content-length", "content-type")}
        return body(), headers

    async def put_file(
        self, bucket: str, key: str, path: Path, content_type: str = "application/octet-stream",
        metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        size = path.stat().st_size
        headers = {"content-type": content_type, "content-length": str(size)}
        for k, v in (metadata or {}).items():
            headers[f"x-meta-{k}"] = str(v)

        async def body() -> AsyncIterator[bytes]:
            with path.open("rb") as fh:
                while chunk := fh.read(1 << 20):
                    yield chunk

        async with self._client() as c:
            try:
                res = await c.put(f"{self.base}/b/{quote(bucket)}/o/{_encode(key)}", content=body(), headers=headers)
            except httpx.HTTPError as exc:
                raise BrewBucketError(str(exc)) from exc
            await _raise_for(res)
            try:
                return res.json()
            except Exception:
                return {}


def get_bucket() -> BrewBucket | None:
    """The configured client, or None when BREW_BUCKET_URL/KEY are unset."""
    s = get_settings()
    if not (s.brew_bucket_url and s.brew_bucket_key):
        return None
    return BrewBucket(s.brew_bucket_url, s.brew_bucket_key)


async def put_with_retry(
    bucket: str, key: str, path: Path, content_type: str, metadata: dict[str, str] | None = None,
    attempts: int = 5,
) -> dict[str, Any]:
    """put_file with backoff on transient failures (the NAS asleep looks like
    a 503). Raises the last error; never retries a 507."""
    client = get_bucket()
    if client is None:
        raise BrewBucketError("brew-bucket isn't configured (BREW_BUCKET_URL / BREW_BUCKET_KEY)")
    for attempt in range(1, attempts + 1):
        try:
            return await client.put_file(bucket, key, path, content_type, metadata)
        except BrewBucketError as exc:
            if not exc.transient or attempt == attempts:
                raise
            delay = 5 * 2 ** (attempt - 1)
            log.info("brew_bucket.retry", key=key, attempt=attempt, status=exc.status, delay=delay)
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")
