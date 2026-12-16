from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
import contextlib
import importlib.util
from typing import Any

import aiohttp
import aiohttp.abc

from .interfaces import make_connector
from .models import DEFAULT_USER_AGENT, DownloadError, InterfaceInfo


class BackendResponseError(Exception):
    def __init__(self, status: int, message: str = "", headers: Mapping[str, str] | None = None) -> None:
        super().__init__(f"HTTP {status}: {message}" if message else f"HTTP {status}")
        self.status = status
        self.reason = message
        self.headers = headers or {}


class BackendDisconnectedError(Exception):
    """Raised when the remote server disconnects unexpectedly."""


class BackendTimeoutError(TimeoutError):
    """Raised when a backend connect/read times out."""


class BackendNetworkError(OSError):
    """Raised on transient socket/transport failures."""


def is_backend_available(name: str) -> bool:
    key = name.lower()
    if key in ("auto", "aiohttp"):
        return True
    if key == "h2":
        return importlib.util.find_spec("httpx") is not None and importlib.util.find_spec("h2") is not None
    if key == "curl_cffi":
        return importlib.util.find_spec("curl_cffi") is not None
    return False


class _CaseInsensitiveHeaders:
    def __init__(self, raw: Mapping[str, str]) -> None:
        self._items = {k.lower(): v for k, v in raw.items()}

    def get(self, key: str, default: str | None = None) -> str | None:
        return self._items.get(key.lower(), default)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key.lower() in self._items


class UnifiedResponse:
    def __init__(
        self,
        *,
        status: int,
        reason: str,
        headers: Mapping[str, str],
        url: str,
        iter_fn,
        read_fn,
        close_fn,
    ) -> None:
        self.status = status
        self.reason = reason
        self.headers = _CaseInsensitiveHeaders(headers)
        self.url = url
        self._iter_fn = iter_fn
        self._read_fn = read_fn
        self._close_fn = close_fn

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise BackendResponseError(self.status, self.reason, self.headers._items)

    async def read(self) -> bytes:
        return await self._read_fn()

    def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
        return self._iter_fn(size)

    def close(self) -> None:
        self._close_fn()


class BackendSession:
    name: str = "aiohttp"

    @contextlib.asynccontextmanager
    async def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        allow_redirects: bool = True,
    ) -> AsyncIterator[UnifiedResponse]:
        raise NotImplementedError
        yield  # pragma: no cover

    def update_cookies(self, cookies: dict[str, str]) -> None:
        pass

    def filter_cookies(self, url: str) -> dict[str, str]:
        return {}

    async def close(self) -> None:
        pass


class AiohttpBackendSession(BackendSession):
    name = "aiohttp"

    def __init__(
        self,
        iface: InterfaceInfo,
        limit: int,
        ssl_setting: bool,
        timeout_sec: float,
        headers: dict[str, str],
        resolver: aiohttp.abc.AbstractResolver | None = None,
        connect_timeout: float = 15.0,
    ) -> None:
        connector = make_connector(
            iface, limit=limit, ssl_setting=ssl_setting, resolver=resolver
        )
        timeout = aiohttp.ClientTimeout(
            total=None, connect=30, sock_connect=connect_timeout, sock_read=timeout_sec
        )
        self._session = aiohttp.ClientSession(
            connector=connector,
            headers=headers,
            timeout=timeout,
            cookie_jar=aiohttp.CookieJar(unsafe=True),
        )

    @contextlib.asynccontextmanager
    async def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        allow_redirects: bool = True,
    ) -> AsyncIterator[UnifiedResponse]:
        try:
            async with self._session.request(
                method, url, headers=headers, allow_redirects=allow_redirects
            ) as resp:
                hdrs = {k: v for k, v in resp.headers.items()}
                yield UnifiedResponse(
                    status=resp.status,
                    reason=resp.reason or "",
                    headers=hdrs,
                    url=str(resp.url),
                    iter_fn=resp.content.iter_chunked,
                    read_fn=resp.read,
                    close_fn=resp.close,
                )
        except aiohttp.ServerDisconnectedError as exc:
            raise BackendDisconnectedError(str(exc)) from exc
        except (aiohttp.ServerTimeoutError, asyncio.TimeoutError) as exc:
            raise BackendTimeoutError(str(exc)) from exc
        except (aiohttp.ClientConnectorError, aiohttp.ClientOSError, aiohttp.ClientPayloadError, OSError) as exc:
            raise BackendNetworkError(str(exc)) from exc
        except aiohttp.ClientResponseError as exc:
            raise BackendResponseError(exc.status, exc.message) from exc

    def update_cookies(self, cookies: dict[str, str]) -> None:
        if cookies:
            self._session.cookie_jar.update_cookies(cookies)

    def filter_cookies(self, url: str) -> dict[str, str]:
        try:
            from yarl import URL

            filtered = self._session.cookie_jar.filter_cookies(URL(url))
            return {k: morsel.value for k, morsel in filtered.items()}
        except Exception:
            return {}

    async def close(self) -> None:
        await self._session.close()


class HttpxH2BackendSession(BackendSession):
    name = "h2"

    def __init__(
        self,
        iface: InterfaceInfo,
        limit: int,
        ssl_setting: bool,
        timeout_sec: float,
        headers: dict[str, str],
        connect_timeout: float = 15.0,
    ) -> None:
        if not is_backend_available("h2"):
            raise DownloadError("HTTP/2 backend requires 'httpx' and 'h2'. Run: pip install h2")
        import httpx

        transport = httpx.AsyncHTTPTransport(
            http2=True,
            verify=ssl_setting,
            trust_env=False,
            local_address=iface.ip,
            limits=httpx.Limits(max_connections=limit, max_keepalive_connections=limit),
        )
        self._client = httpx.AsyncClient(
            transport=transport,
            headers=headers,
            verify=ssl_setting,
            http2=True,
            trust_env=False,
            follow_redirects=True,
            timeout=httpx.Timeout(None, connect=connect_timeout, read=timeout_sec),
        )

    @contextlib.asynccontextmanager
    async def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        allow_redirects: bool = True,
    ) -> AsyncIterator[UnifiedResponse]:
        import httpx

        try:
            async with self._client.stream(
                method,
                url,
                headers=headers,
                follow_redirects=allow_redirects,
            ) as resp:
                hdrs = {k: v for k, v in resp.headers.items()}

                async def _iter(sz: int) -> AsyncIterator[bytes]:
                    try:
                        async for chunk in resp.aiter_bytes(sz):
                            yield chunk
                    except httpx.TimeoutException as exc:
                        raise BackendTimeoutError(str(exc)) from exc
                    except httpx.RemoteProtocolError as exc:
                        raise BackendDisconnectedError(str(exc)) from exc
                    except (httpx.TransportError, OSError) as exc:
                        raise BackendNetworkError(str(exc)) from exc

                async def _read() -> bytes:
                    return await resp.aread()

                def _close() -> None:
                    # Exiting stream context closes underlying stream
                    pass

                yield UnifiedResponse(
                    status=resp.status_code,
                    reason=resp.reason_phrase or "",
                    headers=hdrs,
                    url=str(resp.url),
                    iter_fn=_iter,
                    read_fn=_read,
                    close_fn=_close,
                )
        except httpx.TimeoutException as exc:
            raise BackendTimeoutError(str(exc)) from exc
        except httpx.RemoteProtocolError as exc:
            raise BackendDisconnectedError(str(exc)) from exc
        except (httpx.TransportError, OSError) as exc:
            raise BackendNetworkError(str(exc)) from exc

    def update_cookies(self, cookies: dict[str, str]) -> None:
        if cookies:
            self._client.cookies.update(cookies)

    def filter_cookies(self, url: str) -> dict[str, str]:
        try:
            return {k: v for k, v in self._client.cookies.items()}
        except Exception:
            return {}

    async def close(self) -> None:
        await self._client.aclose()


class CurlCffiBackendSession(BackendSession):
    name = "curl_cffi"

    def __init__(
        self,
        iface: InterfaceInfo,
        limit: int,
        ssl_setting: bool,
        timeout_sec: float,
        headers: dict[str, str],
        impersonate: str = "chrome",
        connect_timeout: float = 15.0,
    ) -> None:
        if not is_backend_available("curl_cffi"):
            raise DownloadError(
                "Browser-TLS backend requires 'curl_cffi'. Run: pip install curl_cffi"
            )
        from curl_cffi.requests import AsyncSession

        clean_headers = {k: v for k, v in headers.items() if k.lower() != "accept-encoding"}
        # Let impersonate manage default browser User-Agent unless user provided non-default UA
        if clean_headers.get("User-Agent") == DEFAULT_USER_AGENT:
            clean_headers.pop("User-Agent", None)
        dns_list = [d for d in iface.dns_servers] if iface.dns_servers else None
        self._session = AsyncSession(
            impersonate=impersonate,
            interface=iface.ip,
            dns=dns_list,
            verify=ssl_setting,
            trust_env=False,
            max_clients=max(limit, 4),
            allow_redirects=True,
            timeout=(connect_timeout, timeout_sec),
            headers=clean_headers,
        )

    @contextlib.asynccontextmanager
    async def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        allow_redirects: bool = True,
    ) -> AsyncIterator[UnifiedResponse]:
        from curl_cffi.requests import errors as curl_errors

        try:
            async with self._session.stream(
                method,
                url,
                headers=headers,
                allow_redirects=allow_redirects,
                accept_encoding="identity",
            ) as resp:
                hdrs = {k: str(v) for k, v in resp.headers.items()}

                async def _iter(sz: int) -> AsyncIterator[bytes]:
                    try:
                        async for chunk in resp.aiter_content(chunk_size=sz):
                            if chunk:
                                yield chunk
                    except curl_errors.RequestsError as exc:
                        msg = str(exc).lower()
                        if "timed out" in msg or "timeout" in msg:
                            raise BackendTimeoutError(str(exc)) from exc
                        raise BackendNetworkError(str(exc)) from exc

                async def _read() -> bytes:
                    return await resp.acontent()

                def _close() -> None:
                    pass

                yield UnifiedResponse(
                    status=int(resp.status_code),
                    reason=str(getattr(resp, "reason", "") or ""),
                    headers=hdrs,
                    url=str(resp.url),
                    iter_fn=_iter,
                    read_fn=_read,
                    close_fn=_close,
                )
        except curl_errors.RequestsError as exc:
            msg = str(exc).lower()
            if "timed out" in msg or "timeout" in msg:
                raise BackendTimeoutError(str(exc)) from exc
            if "empty reply" in msg or "reset" in msg or "closed" in msg:
                raise BackendDisconnectedError(str(exc)) from exc
            raise BackendNetworkError(str(exc)) from exc

    def update_cookies(self, cookies: dict[str, str]) -> None:
        if cookies:
            self._session.cookies.update(cookies)

    def filter_cookies(self, url: str) -> dict[str, str]:
        try:
            return dict(self._session.cookies.items())
        except Exception:
            return {}

    async def close(self) -> None:
        await self._session.close()


def create_backend_session(
    backend_name: str,
    *,
    iface: InterfaceInfo,
    limit: int,
    ssl_setting: bool,
    timeout_sec: float,
    headers: dict[str, str],
    resolver: aiohttp.abc.AbstractResolver | None = None,
    connect_timeout: float = 15.0,
) -> BackendSession:
    key = backend_name.lower()
    if key in ("auto", "aiohttp"):
        return AiohttpBackendSession(
            iface=iface,
            limit=limit,
            ssl_setting=ssl_setting,
            timeout_sec=timeout_sec,
            headers=headers,
            resolver=resolver,
            connect_timeout=connect_timeout,
        )
    if key == "h2":
        return HttpxH2BackendSession(
            iface=iface,
            limit=limit,
            ssl_setting=ssl_setting,
            timeout_sec=timeout_sec,
            headers=headers,
            connect_timeout=connect_timeout,
        )
    if key == "curl_cffi":
        return CurlCffiBackendSession(
            iface=iface,
            limit=limit,
            ssl_setting=ssl_setting,
            timeout_sec=timeout_sec,
            headers=headers,
            connect_timeout=connect_timeout,
        )
    raise DownloadError(f"Unknown backend {backend_name!r}; expected auto, aiohttp, h2, or curl_cffi")
