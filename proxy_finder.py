import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Tuple
import httpx

logger = logging.getLogger("ajiopulse-proxy")

FREE_IN_PROXY_SOURCES = [
    ("ProxyScrape-v4", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&country=in&protocol=http&proxy_format=ipport&format=text&timeout=8000"),
    ("ProxyScrape-v2", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=8000&country=IN&ssl=all&anonymity=all"),
    ("ProxyListDL", "https://www.proxy-list.download/api/v1/get?type=http&country=IN"),
    ("GeoNode-IN", "https://proxylist.geonode.com/api/proxy-list?country=IN&limit=80&page=1&sort_by=lastChecked&sort_type=desc"),
]

IP_PORT_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3}:\d{2,5})\b")

TEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
}


async def fetch_free_indian_proxy_candidates(max_candidates: int = 120) -> List[str]:
    """Fetches fresh free Indian HTTP proxy candidates from multiple public sources."""
    candidates: List[str] = []
    seen = set()

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        async def _pull(name: str, url: str) -> List[str]:
            found: List[str] = []
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    return found
                if "geonode" in name.lower():
                    data = resp.json()
                    for item in data.get("data", []):
                        ip = item.get("ip")
                        port = item.get("port")
                        protos = [p.lower() for p in (item.get("protocols") or [])]
                        if ip and port and ("http" in protos or "https" in protos):
                            found.append(f"http://{ip}:{port}")
                else:
                    for m in IP_PORT_RE.findall(resp.text):
                        found.append(f"http://{m}")
            except Exception as exc:
                logger.debug("Proxy source %s failed: %s", name, exc)
            return found

        results = await asyncio.gather(*[_pull(n, u) for n, u in FREE_IN_PROXY_SOURCES])
        for batch in results:
            for p in batch:
                if p not in seen:
                    seen.add(p)
                    candidates.append(p)
                    if len(candidates) >= max_candidates:
                        return candidates

    return candidates


async def _test_single_proxy(proxy_url: str, sem: asyncio.Semaphore) -> Dict[str, Any]:
    """Tests whether an Indian proxy is alive and whether Ajio allows it without Akamai block."""
    async with sem:
        t0 = time.monotonic()
        try:
            async with httpx.AsyncClient(
                proxy=proxy_url,
                timeout=httpx.Timeout(6.5, connect=4.5),
                follow_redirects=True,
                verify=False,
                headers=TEST_HEADERS,
            ) as client:
                resp = await client.get("https://www.ajio.com/")
                latency_ms = int((time.monotonic() - t0) * 1000)
                body_low = (resp.text or "")[:1500].lower()
                is_blocked = (
                    "access denied" in body_low
                    or "errors.edgesuite.net" in body_low
                    or "reference #" in body_low
                )
                ajio_ok = resp.status_code == 200 and not is_blocked and ("ajio" in body_low or len(resp.text) > 5000)
                return {
                    "proxy": proxy_url,
                    "alive": True,
                    "ajio_ok": ajio_ok,
                    "status": resp.status_code,
                    "latency_ms": latency_ms,
                }
        except Exception:
            return {"proxy": proxy_url, "alive": False, "ajio_ok": False, "status": 0, "latency_ms": 99999}


async def find_working_indian_proxies(max_test: int = 80, concurrency: int = 25) -> Dict[str, Any]:
    """
    Fetches & concurrently tests free Indian proxies.
    Prioritizes proxies that load ajio.com cleanly without Akamai 'Access Denied',
    and also keeps fastest alive IN proxies (since Playwright Chromium TLS can still pass).
    """
    candidates = await fetch_free_indian_proxy_candidates(max_candidates=max_test)
    if not candidates:
        return {
            "total_fetched": 0,
            "alive_count": 0,
            "ajio_clean_count": 0,
            "best_proxy": "",
            "proxies": [],
        }

    sem = asyncio.Semaphore(concurrency)
    tested = await asyncio.gather(*[_test_single_proxy(p, sem) for p in candidates])

    alive = [r for r in tested if r["alive"]]
    ajio_clean = sorted([r for r in alive if r["ajio_ok"]], key=lambda x: x["latency_ms"])
    alive_other = sorted([r for r in alive if not r["ajio_ok"]], key=lambda x: x["latency_ms"])

    ranked = ajio_clean + alive_other
    best = ranked[0]["proxy"] if ranked else ""

    return {
        "total_fetched": len(candidates),
        "alive_count": len(alive),
        "ajio_clean_count": len(ajio_clean),
        "best_proxy": best,
        "proxies": ranked[:10],
    }
