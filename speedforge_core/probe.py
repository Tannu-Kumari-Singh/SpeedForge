from __future__ import annotations

import asyncio
import contextlib
from email.utils import parsedate_to_datetime
import re
import time

import aiohttp.abc

from .backends import (
    BackendDisconnectedError,
    BackendNetworkError,
    BackendResponseError,
    BackendSession,
    BackendTimeoutError,
    create_backend_session,
    is_backend_available,
)
from .models import (
    DEFAULT_USER_AGENT,
    FALLBACK_USER_AGENTS,
    ContentRangeInfo,
    DownloadError,
    InterfaceInfo,
    ProbeResult,
)
from .storage import extract_filename

_CONTENT_RANGE_RE = re.compile(
    r"^\s*bytes\s+(?:(\d+)-(\d+)|\*)/(\d+|\*)\s*$", re.IGNORECASE
)


def parse_content_range(header_val: str | None) -> ContentRangeInfo | None:
    if not header_val:
        return None
    m = _CONTENT_RANGE_RE.match(header_val)
    if not m:
        return None
    start = int(m.group(1)) if m.group(1) is not None else None
    end = int(m.group(2)) if m.group(2) is not None else None
    total = int(m.group(3)) if m.group(3) != "*" else None
    if start is not None and end is not None and end < start:
        return None
    if total is not None and end is not None and end >= total:
        return None
    return ContentRangeInfo(start=start, end=end, total=total)


def parse_retry_after(value: str | None, max_wait: float = 60.0) -> float | None:
    if not value:
        return None
    stripped = value.strip()
    try:
        secs = float(stripped)
        return max(0.5, min(secs, max_wait))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(stripped)
        delta = dt.timestamp() - time.time()
        return max(0.5, min(delta, max_wait))
    except (TypeError, ValueError, OverflowError):
        return None


def parse_int_header(val: str | None) -> int | None:
    if val is None:
        return None
    try:
        num = int(val.strip())
        return num if num >= 0 else None
    except ValueError:
        return None


async def _probe_head(
    session: BackendSession,
    url: str,
    effective_ua: str,
    source_url: str,
    backend_name: str,
) -> ProbeResult:
    async with session.request("HEAD", url, allow_redirects=True) as resp:
        resp.raise_for_status()
        final_url = resp.url
        size = parse_int_header(resp.headers.get("Content-Length"))
        accept_ranges = (resp.headers.get("Accept-Ranges") or "").lower() == "bytes"
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        return ProbeResult(
            final_url=final_url,
            total_size=size,
            supports_ranges=accept_ranges and (size is None or size > 0),
            filename=extract_filename(final_url, resp.headers.get("Content-Disposition"), ctype),
            etag=(resp.headers.get("ETag") or "").strip(),
            last_modified=(resp.headers.get("Last-Modified") or "").strip(),
            content_type=ctype,
            status=resp.status,
            cookies=session.filter_cookies(final_url),
            effective_user_agent=effective_ua,
            effective_backend=backend_name,
            source_url=source_url,
        )


async def _probe_plain_get(
    session: BackendSession,
    url: str,
    effective_ua: str,
    source_url: str,
    backend_name: str,
) -> ProbeResult:
    async with session.request("GET", url, allow_redirects=True) as resp:
        resp.raise_for_status()
        final_url = resp.url
        size = parse_int_header(resp.headers.get("Content-Length"))
        accept_ranges = (resp.headers.get("Accept-Ranges") or "").lower() == "bytes"
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        result = ProbeResult(
            final_url=final_url,
            total_size=size,
            supports_ranges=accept_ranges and size is not None and size > 1,
            filename=extract_filename(final_url, resp.headers.get("Content-Disposition"), ctype),
            etag=(resp.headers.get("ETag") or "").strip(),
            last_modified=(resp.headers.get("Last-Modified") or "").strip(),
            content_type=ctype,
            status=resp.status,
            cookies=session.filter_cookies(final_url),
            effective_user_agent=effective_ua,
            effective_backend=backend_name,
            source_url=source_url,
        )
        resp.close()
        return result


async def _probe_once_with_ua(
    url: str,
    iface: InterfaceInfo,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    user_agent: str,
    backend_name: str,
    resolver: aiohttp.abc.AbstractResolver | None = None,
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
) -> ProbeResult:
    base_headers = dict(headers)
    base_headers["User-Agent"] = user_agent
    base_headers.setdefault("Accept", "*/*")
    base_headers["Accept-Encoding"] = "identity"

    session = create_backend_session(
        backend_name,
        iface=iface,
        limit=2,
        ssl_setting=ssl_setting,
        timeout_sec=timeout_sec,
        headers=base_headers,
        resolver=resolver,
        connect_timeout=timeout_sec,
        proxy=proxy,
        per_iface_dns=per_iface_dns,
        use_doh=use_doh,
    )

    try:
        range_headers = {"Range": "bytes=0-0"}
        for attempt in range(2):
            try:
                async with session.request(
                    "GET", url, headers=range_headers, allow_redirects=True
                ) as resp:
                    final_url = resp.url
                    cd = resp.headers.get("Content-Disposition")
                    etag = (resp.headers.get("ETag") or "").strip()
                    last_mod = (resp.headers.get("Last-Modified") or "").strip()
                    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()

                    if resp.status == 206:
                        cr = parse_content_range(resp.headers.get("Content-Range"))
                        with contextlib.suppress(
                            BackendNetworkError, BackendDisconnectedError, BackendTimeoutError, asyncio.TimeoutError
                        ):
                            await resp.read()
                        total_size = cr.total if cr else None
                        if total_size is None:
                            with contextlib.suppress(
                                BackendResponseError,
                                BackendNetworkError,
                                BackendDisconnectedError,
                                BackendTimeoutError,
                                asyncio.TimeoutError,
                            ):
                                head_res = await _probe_head(
                                    session, final_url, user_agent, url, session.name
                                )
                                total_size = head_res.total_size
                        return ProbeResult(
                            final_url=final_url,
                            total_size=total_size,
                            supports_ranges=(total_size is None or total_size > 1),
                            filename=extract_filename(final_url, cd, ctype),
                            etag=etag,
                            last_modified=last_mod,
                            content_type=ctype,
                            status=206,
                            cookies=session.filter_cookies(final_url),
                            effective_user_agent=user_agent,
                            effective_backend=session.name,
                            source_url=url,
                        )

                    if resp.status == 200:
                        size = parse_int_header(resp.headers.get("Content-Length"))
                        resp.close()
                        return ProbeResult(
                            final_url=final_url,
                            total_size=size,
                            supports_ranges=False,
                            filename=extract_filename(final_url, cd, ctype),
                            etag=etag,
                            last_modified=last_mod,
                            content_type=ctype,
                            status=200,
                            cookies=session.filter_cookies(final_url),
                            effective_user_agent=user_agent,
                            effective_backend=session.name,
                            source_url=url,
                        )

                    if resp.status == 416:
                        cr = parse_content_range(resp.headers.get("Content-Range"))
                        resp.close()
                        if cr and cr.total == 0:
                            return ProbeResult(
                                final_url=final_url,
                                total_size=0,
                                supports_ranges=False,
                                filename=extract_filename(final_url, cd, ctype),
                                etag=etag,
                                last_modified=last_mod,
                                content_type=ctype,
                                status=416,
                                cookies=session.filter_cookies(final_url),
                                effective_user_agent=user_agent,
                                effective_backend=session.name,
                                source_url=url,
                            )
                        break

                    if resp.status in (429, 500, 502, 503, 504) and attempt == 0:
                        wait = parse_retry_after(resp.headers.get("Retry-After"), max_wait=5.0) or 1.0
                        resp.close()
                        await asyncio.sleep(wait)
                        continue

                    if resp.status in (400, 403, 405, 501):
                        resp.close()
                        break

                    resp.raise_for_status()
            except BackendResponseError as exc:
                if exc.status not in (400, 403, 405, 416, 501):
                    raise
                break
            except (BackendNetworkError, BackendDisconnectedError, BackendTimeoutError, asyncio.TimeoutError):
                break

        try:
            return await _probe_head(session, url, user_agent, url, session.name)
        except BackendResponseError as exc:
            if exc.status not in (400, 403, 405, 501):
                raise
        except (BackendNetworkError, BackendDisconnectedError, BackendTimeoutError, asyncio.TimeoutError):
            pass

        return await _probe_plain_get(session, url, user_agent, url, session.name)
    finally:
        await session.close()


async def probe_url_on_interface(
    url: str,
    iface: InterfaceInfo,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float = 12.0,
    resolver: aiohttp.abc.AbstractResolver | None = None,
    backend: str = "auto",
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
) -> ProbeResult:
    """Probe file metadata over a specific interface with resilient method, UA, and backend fallbacks."""
    explicit_ua = next(
        (v for k, v in headers.items() if k.lower() == "user-agent"), None
    )
    ua_candidates = (explicit_ua,) if explicit_ua else (DEFAULT_USER_AGENT, *FALLBACK_USER_AGENTS)
    backend_candidates: list[str]
    if backend == "auto":
        backend_candidates = ["aiohttp"]
        if is_backend_available("curl_cffi"):
            backend_candidates.append("curl_cffi")
    else:
        backend_candidates = [backend]

    last_exc: BaseException | None = None

    for b_idx, b_name in enumerate(backend_candidates):
        u_list = (ua_candidates[0],) if b_name == "curl_cffi" else ua_candidates
        for u_idx, ua in enumerate(u_list):
            try:
                probe_extra_kw: dict[str, object] = {}
                if proxy:
                    probe_extra_kw["proxy"] = proxy
                if per_iface_dns:
                    probe_extra_kw["per_iface_dns"] = per_iface_dns
                if use_doh:
                    probe_extra_kw["use_doh"] = use_doh
                return await _probe_once_with_ua(
                    url,
                    iface,
                    headers,
                    ssl_setting,
                    timeout_sec,
                    ua,
                    b_name,
                    resolver=resolver if b_name == "aiohttp" else None,
                    **probe_extra_kw,
                )
            except BackendResponseError as exc:
                last_exc = exc
                is_last_try = (b_idx == len(backend_candidates) - 1) and (u_idx == len(u_list) - 1)
                if exc.status not in (403, 406, 429) or is_last_try:
                    raise
            except (BackendDisconnectedError, BackendNetworkError, BackendTimeoutError) as exc:
                last_exc = exc
                is_last_try = (b_idx == len(backend_candidates) - 1) and (u_idx == len(u_list) - 1)
                if is_last_try:
                    raise

    assert last_exc is not None
    raise last_exc


def select_canonical_probe(
    results: list[tuple[InterfaceInfo, ProbeResult]],
    *,
    strict_etag: bool = True,
) -> tuple[ProbeResult, list[tuple[InterfaceInfo, ProbeResult]], list[tuple[InterfaceInfo, str]]]:
    """Cross-check probe results across interfaces/mirrors to filter portals/mismatches."""
    def score(pair: tuple[InterfaceInfo, ProbeResult]) -> tuple[int, int, int]:
        _, res = pair
        non_html = 0 if res.content_type == "text/html" else 1
        ranged = 1 if res.supports_ranges else 0
        size_score = res.total_size if res.total_size is not None else -1
        return (non_html, ranged, size_score)

    best_iface, canonical = max(results, key=score)
    compatible: list[tuple[InterfaceInfo, ProbeResult]] = []
    rejected: list[tuple[InterfaceInfo, str]] = []

    for iface, res in results:
        if res.total_size != canonical.total_size:
            rejected.append(
                (
                    iface,
                    f"size mismatch ({res.total_size} vs {canonical.total_size} on {best_iface.name})",
                )
            )
            continue
        if canonical.supports_ranges and not res.supports_ranges:
            rejected.append((iface, "does not support HTTP byte-range requests (206)"))
            continue
        if (
            canonical.content_type
            and canonical.content_type != "text/html"
            and res.content_type == "text/html"
        ):
            rejected.append((iface, "returned text/html (possible captive portal)"))
            continue
        if (
            strict_etag
            and canonical.etag
            and res.etag
            and not canonical.etag.startswith("W/")
            and not res.etag.startswith("W/")
            and canonical.etag != res.etag
        ):
            rejected.append((iface, f"ETag mismatch ({res.etag} vs {canonical.etag})"))
            continue
        compatible.append((iface, res))

    return canonical, compatible, rejected


async def preflight_probe_all(
    url: str,
    candidates: list[InterfaceInfo],
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float = 12.0,
    resolvers: dict[str, aiohttp.abc.AbstractResolver] | None = None,
    backend: str = "auto",
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
) -> tuple[ProbeResult, list[tuple[InterfaceInfo, ProbeResult]], list[tuple[InterfaceInfo, str]]]:
    """Probe the target URL across all candidate interfaces in parallel."""
    tasks = [
        asyncio.create_task(
            probe_url_on_interface(
                url,
                iface,
                headers,
                ssl_setting,
                timeout_sec,
                resolver=resolvers.get(iface.ip) if resolvers else None,
                backend=backend,
                proxy=proxy,
                per_iface_dns=per_iface_dns,
                use_doh=use_doh,
            )
        )
        for iface in candidates
    ]
    raw_outcomes = await asyncio.gather(*tasks, return_exceptions=True)

    succeeded: list[tuple[InterfaceInfo, ProbeResult]] = []
    failed: list[tuple[InterfaceInfo, str]] = []

    for iface, outcome in zip(candidates, raw_outcomes):
        if isinstance(outcome, BaseException):
            failed.append((iface, f"{type(outcome).__name__}: {outcome}"))
        else:
            succeeded.append((iface, outcome))

    if not succeeded:
        reasons = "\n".join(f"  - {iface.name} ({iface.ip}): {err}" for iface, err in failed)
        raise DownloadError(f"All interfaces failed to reach URL:\n{reasons}")

    canonical, compatible, rejected = select_canonical_probe(succeeded, strict_etag=True)
    failed.extend(rejected)
    return canonical, compatible, failed


async def preflight_probe_mirrors(
    urls: list[str],
    candidates: list[InterfaceInfo],
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float = 12.0,
    resolvers: dict[str, aiohttp.abc.AbstractResolver] | None = None,
    backend: str = "auto",
    strict_mirrors: bool = False,
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
) -> tuple[
    ProbeResult,
    dict[str, list[tuple[InterfaceInfo, ProbeResult]]],
    list[tuple[InterfaceInfo, str]],
]:
    """Probe primary URL + mirrors across interfaces, verifying matching total_size."""
    primary_url = urls[0]
    canonical, primary_compat, warnings = await preflight_probe_all(
        primary_url,
        candidates,
        headers,
        ssl_setting,
        timeout_sec=timeout_sec,
        resolvers=resolvers,
        backend=backend,
        proxy=proxy,
        per_iface_dns=per_iface_dns,
        use_doh=use_doh,
    )
    per_iface_mirrors: dict[str, list[tuple[InterfaceInfo, ProbeResult]]] = {
        iface.ip: [(iface, res)] for iface, res in primary_compat
    }

    if len(urls) <= 1 or not canonical.supports_ranges or canonical.total_size is None:
        return canonical, per_iface_mirrors, warnings

    extra_urls = urls[1:]
    tasks = []
    pairs: list[tuple[str, InterfaceInfo]] = []
    compat_ifaces = [iface for iface, _ in primary_compat]
    for m_url in extra_urls:
        for iface in compat_ifaces:
            pairs.append((m_url, iface))
            tasks.append(
                asyncio.create_task(
                    probe_url_on_interface(
                        m_url,
                        iface,
                        headers,
                        ssl_setting,
                        timeout_sec,
                        resolver=resolvers.get(iface.ip) if resolvers else None,
                        backend=backend,
                        proxy=proxy,
                        per_iface_dns=per_iface_dns,
                        use_doh=use_doh,
                    )
                )
            )
    outcomes = await asyncio.gather(*tasks, return_exceptions=True)

    for (m_url, iface), outcome in zip(pairs, outcomes):
        if isinstance(outcome, BaseException):
            warnings.append((iface, f"mirror {m_url} unreachable ({type(outcome).__name__})"))
            continue
        if outcome.total_size != canonical.total_size:
            warnings.append(
                (
                    iface,
                    f"mirror {m_url} size mismatch ({outcome.total_size} vs {canonical.total_size})",
                )
            )
            continue
        if not outcome.supports_ranges:
            warnings.append((iface, f"mirror {m_url} does not support ranges"))
            continue
        if (
            canonical.content_type
            and canonical.content_type != "text/html"
            and outcome.content_type == "text/html"
        ):
            warnings.append((iface, f"mirror {m_url} returned text/html"))
            continue
        if (
            strict_mirrors
            and canonical.etag
            and outcome.etag
            and not canonical.etag.startswith("W/")
            and not outcome.etag.startswith("W/")
            and canonical.etag != outcome.etag
        ):
            warnings.append((iface, f"mirror {m_url} ETag mismatch"))
            continue
        per_iface_mirrors[iface.ip].append((iface, outcome))

    return canonical, per_iface_mirrors, warnings
