#!/usr/bin/env python3
"""
myntra_coupons.py - Myntra per-product coupon reader (pure stdlib, no extra deps)

WHAT IT DOES
  Given a Myntra product URL, reads the product's own "Mega Deal" widget from the
  product page HTML (server-side rendered, no login, no API key) and returns:
    - coupon code + savings            (e.g. EORSSAVE, 154)
    - bank offers with savings         (e.g. Kotak Bank Credit Card, 35)
    - final payable after all offers   (e.g. 323)
  The widget contains the product's style id, so ONLY the product in the URL is read.

PUBLIC API
  get_myntra_coupon_data(url, html=None, use_cache=True) -> dict   (never raises)
      {
        "found": bool,                  # False = no Mega Deal widget / fetch failed
        "coupons_json": str,            # JSON list [{"code","description","savings"}], live offers only
        "best_coupon_code": str,        # best real COUPON (not bank offer), "" if none
        "best_coupon_savings": int,
        "final_payable": int,           # price after coupon + bank offer, 0 if unknown
        "error": str,                   # only when fetch/parse failed
      }

CLI TEST
  python myntra_coupons.py "<myntra product url>"
"""
from __future__ import annotations

import gzip
import json
import logging
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
_UA = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36")

_CACHE: Dict[str, Tuple[float, dict]] = {}
_CACHE_TTL_SEC = 1800.0       # 30 min for a result
_CACHE_TTL_FAIL_SEC = 300.0   # 5 min for a failure, so a bad moment is retried soon
_FETCH_TIMEOUT = 12
_MAX_BYTES = 4_000_000


def style_id(url: str) -> Optional[str]:
    m = re.search(r"/(\d{6,9})(?:/|$|\?)", url or "")
    return m.group(1) if m else None


def _fetch_html(url: str) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-IN,en;q=0.9",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT) as r:
        data = r.read(_MAX_BYTES)
        if r.headers.get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
        return data.decode("utf-8", "ignore")


def _extract_obj(s: str, j: int) -> Optional[str]:
    """JSON object text starting at s[j] == '{' (string/escape aware)."""
    depth, instr, esc = 0, False, False
    for k in range(j, len(s)):
        c = s[k]
        if instr:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                instr = False
        else:
            if c == '"':
                instr = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return s[j:k + 1]
    return None


def _clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s or "")
    return re.sub(r"\s+", " ", s).strip()


def _heading(h: Optional[dict]) -> Tuple[str, str]:
    """(plain heading text, bold part e.g. coupon code)."""
    h = h or {}
    raw = (h.get("prefix") or "") + " " + (h.get("suffix") or "")
    bold = re.search(r"bold>\s*([^<]+?)\s*</Text>", raw)
    return _clean(raw), (bold.group(1).strip() if bold else "")


def parse_myntra_coupons(html: str, sid: Optional[str]) -> dict:
    """Parse ONE product's widget. Returns {found, final_payable, total_off, coupons[]}."""
    out = {"found": False, "final_payable": 0, "total_off": 0, "coupons": []}
    if not sid or not html:
        return out
    widget = None
    for m in re.finditer(r'"data":\{"id":%s,' % re.escape(str(sid)), html):
        j = html.find("{", m.start() + len('"data":'))
        raw = _extract_obj(html, j)
        if not raw or '"halfcardData"' not in raw:
            continue
        try:
            widget = json.loads(raw)
            break
        except Exception:
            continue
    if not widget:
        return out

    out["found"] = True
    out["final_payable"] = int(widget.get("finalPriceAfterDiscount") or 0)
    out["total_off"] = int(widget.get("discountAmount") or 0)
    now_ms = int(time.time() * 1000)

    for o in (widget.get("halfcardData") or {}).get("nepOffers") or []:
        try:
            amt = int(o.get("discountAmount") or 0)
        except (TypeError, ValueError):
            continue
        if amt <= 0:
            continue
        text, bold = _heading(o.get("heading"))
        is_coupon = "coupon" in text.lower() and bool(bold)
        desc = ((o.get("beforeAddToBag") or {}).get("description")
                or o.get("description") or "")
        end_ms = int((o.get("offerExpiryDetails") or {}).get("endTime") or 0)
        out["coupons"].append({
            "code": bold if is_coupon else "BANK",
            "description": _clean(desc) if is_coupon else f"{text} - {_clean(desc)}".strip(" -"),
            "savings": amt,
            "type": "COUPON" if is_coupon else "BANK",
            "expires_ms": end_ms,
            "expired": bool(end_ms and end_ms < now_ms),
        })
    return out


def _empty(error: str = "") -> dict:
    return {"found": False, "coupons_json": "[]", "best_coupon_code": "",
            "best_coupon_savings": 0, "final_payable": 0, "error": error}


def get_myntra_coupon_data(url: str, html: Optional[str] = None, use_cache: bool = True) -> dict:
    """Fail-safe entry point for the bot. Never raises."""
    try:
        if "myntra.com" not in (url or "").lower():
            return _empty("not a myntra url")
        sid = style_id(url)
        if not sid:
            return _empty("style id not found in url")

        now = time.time()
        if use_cache and html is None:
            hit = _CACHE.get(sid)
            if hit and now < hit[0]:
                return hit[1]

        try:
            page = html if html is not None else _fetch_html(url)
        except Exception as exc:
            logger.warning("Myntra coupon fetch failed for %s: %s", sid, exc)
            res = _empty(f"fetch failed: {exc}")
            _CACHE[sid] = (now + _CACHE_TTL_FAIL_SEC, res)
            return res

        parsed = parse_myntra_coupons(page, sid)
        live = [c for c in parsed["coupons"] if not c["expired"]]
        coupons_only = [c for c in live if c["type"] == "COUPON"]
        best = max(coupons_only, key=lambda c: c["savings"]) if coupons_only else None
        res = {
            "found": parsed["found"],
            "coupons_json": json.dumps(
                [{"code": c["code"], "description": c["description"], "savings": c["savings"]}
                 for c in live], ensure_ascii=False),
            "best_coupon_code": best["code"] if best else "",
            "best_coupon_savings": best["savings"] if best else 0,
            "final_payable": parsed["final_payable"],
            "error": "",
        }
        if html is None:
            ttl = _CACHE_TTL_SEC if parsed["found"] else _CACHE_TTL_FAIL_SEC
            _CACHE[sid] = (now + ttl, res)
        return res
    except Exception as exc:  # absolute safety net
        logger.warning("Myntra coupon parse crashed: %s", exc)
        return _empty(f"crash: {exc}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    u = sys.argv[1]
    page = _fetch_html(u)
    sid_ = style_id(u)
    p = parse_myntra_coupons(page, sid_)
    print(f"style id={sid_}  widget found={p['found']}")
    print(f"final payable=Rs{p['final_payable']}  total off=Rs{p['total_off']}")
    for c in p["coupons"]:
        exp = (datetime.fromtimestamp(c["expires_ms"] / 1000, IST).strftime("%d %b %I:%M %p IST")
               if c["expires_ms"] else "")
        print(f"  [{c['type']}] {c['code']}  save Rs{c['savings']} | {c['description']}"
              f"{' | ends ' + exp if exp else ''}{' (EXPIRED)' if c['expired'] else ''}")
    d = get_myntra_coupon_data(u, html=page)
    print("\nbest_coupon_code =", d["best_coupon_code"], "| best_coupon_savings =", d["best_coupon_savings"])
    print("coupons_json =", d["coupons_json"])
