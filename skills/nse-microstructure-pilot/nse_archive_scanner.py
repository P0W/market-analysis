#!/usr/bin/env python3
"""
NSE Microstructure Pilot v2 — Untapped NSE Clearing, Derivatives & Corporate Scanner
with Deterministic `best_bet` ("Single Cleanest Stock to Bet On") Pipeline.

Zero external dependencies (Python 3.8+ standard library; parallel ThreadPool ingestion).

INGESTS 9 PUBLIC NSE CLEARING / DERIVATIVES / CORPORATE STREAMS:
1. Full Cash Bhavcopy (`sec_bhavdata_full_DDMMYYYY.csv`):
   - Internal `DATE1` verification against NSE's HTTP-200 holiday stale-file trap.
   - Missing delivery (`"-"`) preserved as `None` (never cached/treated as 0).
   - Consecutive-session split/bonus back-adjustment (including 1:10 bonuses = 0.9091)
     with unverified-discontinuity quarantine (`unverified_price_gap`).
   - SMA20-seeded EMA(20), true SMA(50), SMA(100), Wilder RSI(14), Wilder ATR(14),
     Close Location Value (`CLV`), 20D median turnover, and prior-month reference close.
2. Margin Trading Facility Book (`mrg_trading_DDMMYY.zip`):
   - Parses true `"Reporting date"` from preamble; distinguishes `ELIGIBLE_PRESENT`,
     `DISAPPEARED_HALT_OR_RENAME`, and `NOT_IN_MTF_REPORT`.
3. NSCCL VaR & Ad-Hoc Margin (`C_VAR1_DDMMYYYY_6..1.DAT`):
   - Probes intraday slots `6 -> 1` across `EQ`, `BE`, and `BZ` series; fail-closed
     when missing (`margin_known=False`).
4. Combined F&O OI & Ban (`combineoi_DDMMYYYY.zip` + `fo_secban_DDMMYYYY.csv`):
   - Header-mapped; catches `"No Fresh Positions"` / non-numeric limits + `fo_secban`.
5. Unified Surveillance Indicator (`REG1_INDddmmyy.csv`):
   - Header-mapped; blocks ASM, GSM, IRP, Default, ICA, Pledge, Add-on PB, Unsolicited SMS,
     Social Media, ESM, BZ/SZ, Suspended (`S`), and `<100 unique PANs in 30d`.
6. Adjusted 52-Week High/Low (`CM_52_wk_High_low_DDMMYYYY.csv`):
   - Exchange-official corporate-action-adjusted 52W High & Low.
7. NSE F&O UDiFF Bhavcopy (`BhavCopy_NSE_FO_0_0_0_YYYYMMDD_F_0000.csv.zip`):
   - Automatic nearest-expiry Call OI Wall (`strike >= spot`), Put Support Wall
     (`strike <= spot`), actual Stock Futures (`STF`) OI & OI change %, and `lot_size`.
8. Bulk & Block Deals (`bulk.csv`, `block.csv`) + Index Close (`ind_close_all_DDMMYYYY.csv`):
   - Filters out promoter/PE block-sale distribution spikes and gauges Nifty/breadth regime.
9. Primary Filings & Event Calendar (`/api/corporate-announcements` incl. `voiceSummary`
   + `/api/event-calendar`):
   - Blocks blind CNC entries ahead of upcoming 5-day earnings/board meetings or red flags.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import datetime as dt
import io
import json
import math
import os
import re
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

# Ensure sibling module `cnc_trade_planner` is always importable regardless of cwd / importlib
_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import cnc_trade_planner as planner  # noqa: E402


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
NSE_ARCHIVE_HOSTS = (
    "https://nsearchives.nseindia.com",
    "https://nsearchives.nseindia.in",
)
NSE_API_BASE = "https://www.nseindia.com"
DEFAULT_CACHE_DIR = Path(__file__).resolve().parent / ".cache"

# Known clean corporate-action ratios (10:1, 5:1, 4:1, 5:2, 2:1, 3:2, 4:3, 5:4, 1:10 bonus=10/11, 1:5=5/6, 1:4=4/5, 1:3=3/4, 1:2=2/3, 1:1=0.5, plus reverse splits)
KNOWN_CA_RATIOS: Tuple[float, ...] = (
    0.10, 0.20, 0.25, 0.40, 0.50, 2.0 / 3.0, 0.75, 0.80, 5.0 / 6.0, 10.0 / 11.0,
    1.25, 1.50, 2.0, 2.5, 4.0, 5.0, 10.0,
)

BINARY_EVENT_KEYWORDS: Tuple[str, ...] = (
    "financial result",
    "quarterly result",
    "audited result",
    "unaudited result",
    "consider and approve the financial",
    "buyback",
    "delisting",
    "demerger",
    "amalgamation",
    "rights issue",
    "fund raising",
    "qualified opinion",
    "adverse opinion",
    "forensic audit",
    "default",
    "insolvency",
)

ADVERSE_ANNOUNCEMENT_KEYWORDS: Tuple[str, ...] = (
    "qualified opinion",
    "adverse opinion",
    "disclaimer of opinion",
    "default in payment",
    "insolvency",
    "search and seizure",
    "show cause notice",
    "suspension of trading",
    "resignation of statutory auditor",
    "fraud",
)

_NEG_404_PATHS: Set[str] = set()
_NET_LOCK = threading.Lock()
_CONSECUTIVE_TIMEOUTS = 0


class ArchiveNotFound(Exception):
    pass


def _ist_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=5, minutes=30)


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    s = str(val).strip().replace(",", "")
    if not s or s in ("-", "NA", "N/A", "nan", "None"):
        return default
    try:
        v = float(s)
        return v if math.isfinite(v) else default
    except ValueError:
        return default


def _optional_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip().replace(",", "")
    if not s or s in ("-", "NA", "N/A", "nan", "None"):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _evict_old_cache_files(cache_dir: Path, max_age_days: int = 400) -> None:
    if not cache_dir.exists():
        return
    cutoff = time.time() - max_age_days * 86400
    for p in cache_dir.iterdir():
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
        except OSError:
            continue


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".tmp_{os.getpid()}_{threading.get_ident()}_{target.name}"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _http_fetch_bytes(
    path: str,
    cache_dir: Optional[Path] = None,
    use_cache: bool = True,
    timeout: int = 12,
    ttl_seconds: Optional[int] = None,
    validator: Optional[Callable[[bytes], bool]] = None,
) -> bytes:
    """
    Thread-safe, circuit-broken NSE archive fetcher with:
      - Negative 404 memoization
      - Optional TTL (so intraday/same-day files refresh instead of freezing forever)
      - Payload validation (e.g., ZIP magic bytes or non-pending delivery) BEFORE caching
      - Atomic temp-file rename writes
    """
    global _CONSECUTIVE_TIMEOUTS
    if path in _NEG_404_PATHS:
        raise ArchiveNotFound(f"Memoized 404 for {path}")

    expect_zip = path.lower().endswith(".zip")
    cache_file: Optional[Path] = None
    if cache_dir is not None and use_cache:
        safe_name = path.strip("/").replace("/", "__")
        cache_file = cache_dir / safe_name
        if cache_file.exists():
            try:
                st = cache_file.stat()
                fresh = ttl_seconds is None or (time.time() - st.st_mtime) <= ttl_seconds
                if st.st_size > 0 and fresh:
                    cached = cache_file.read_bytes()
                    if (not expect_zip or cached[:4] == b"PK\x03\x04") and (validator is None or validator(cached)):
                        return cached
            except OSError:
                pass

    with _NET_LOCK:
        if _CONSECUTIVE_TIMEOUTS >= 6:
            raise ArchiveNotFound("Network circuit breaker open after repeated NSE archive timeouts")

    last_err: Optional[Exception] = None
    for host in NSE_ARCHIVE_HOSTS:
        url = host + path
        req = urllib.request.Request(
            url,
            headers={"User-Agent": UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
            with _NET_LOCK:
                _CONSECUTIVE_TIMEOUTS = 0
            if not data:
                raise ArchiveNotFound(f"Empty response body for {path}")
            if expect_zip and data[:4] != b"PK\x03\x04":
                raise ArchiveNotFound(f"Non-ZIP payload returned for {path}")
            allow_cache = validator(data) if validator is not None else True
            if cache_file is not None and use_cache and allow_cache:
                _atomic_write_bytes(cache_file, data)
            return data
        except urllib.error.HTTPError as exc:
            last_err = exc
            with _NET_LOCK:
                _CONSECUTIVE_TIMEOUTS = 0
            if exc.code == 404:
                _NEG_404_PATHS.add(path)
                break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
            with _NET_LOCK:
                _CONSECUTIVE_TIMEOUTS += 1

    raise ArchiveNotFound(f"Archive unavailable for {path}: {last_err}")


def _same_day_ttl(d: dt.date) -> Optional[int]:
    """Before 19:30 IST, files for today (or T-1 before 09:00 IST) use a 20-minute cache TTL."""
    now_ist = _ist_now()
    if d >= now_ist.date() and (now_ist.hour, now_ist.minute) < (19, 30):
        return 1200
    return None


def _nse_json_get(api_subpath: str, timeout: int = 12) -> Tuple[str, Any]:
    """Fetches NSE JSON endpoint with verified referer headers and explicit status reporting."""
    url = f"{NSE_API_BASE}{api_subpath}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": f"{NSE_API_BASE}/companies-listing/corporate-filings-announcements",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        return "ok", payload
    except Exception as exc:
        return f"unavailable: {type(exc).__name__}", None


def fetch_corporate_announcements(symbol: str, limit: int = 10, timeout: int = 12) -> Dict[str, Any]:
    """
    Fetches latest primary NSE corporate announcements for `symbol` (including NSE's
    `voiceSummary` digest of PDF attachments) and classifies adverse/event signals.
    """
    sym = urllib.parse.quote(symbol.strip().upper())
    status, items = _nse_json_get(f"/api/corporate-announcements?index=equities&symbol={sym}", timeout=timeout)
    if status != "ok" or not isinstance(items, list):
        return {"status": status, "items": [], "adverse_flags": [], "binary_flags": []}

    out: List[Dict[str, Any]] = []
    adverse_flags: List[str] = []
    binary_flags: List[str] = []
    now_date = _ist_now().date()

    for row in items[:limit]:
        ts = str(row.get("an_dt") or row.get("sort_date") or "")
        subj = str(row.get("desc") or "")
        head = str(row.get("attchmntText") or "")[:300]
        summary = str(row.get("voiceSummary") or "")[:550]
        combined_low = f"{subj} {head} {summary}".lower()

        ann_date: Optional[dt.date] = None
        for fmt in ("%d-%b-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d-%b-%Y"):
            try:
                ann_date = dt.datetime.strptime(ts[:len(fmt) if "%" not in fmt else 19].strip(), fmt).date()
                break
            except ValueError:
                continue
        if ann_date is None and len(ts) >= 11:
            try:
                ann_date = dt.datetime.strptime(ts[:11], "%d-%b-%Y").date()
            except ValueError:
                pass

        is_recent = ann_date is None or (now_date - ann_date).days <= 14
        if is_recent:
            for kw in ADVERSE_ANNOUNCEMENT_KEYWORDS:
                if kw in combined_low:
                    adverse_flags.append(f"{kw} ({ts[:11]})")
                    break
            if "board meeting intimation" in subj.lower() and any(k in combined_low for k in ("financial result", "buyback", "fund raising", "rights issue")):
                # Check if future date appears in summary or recent intimation (<7d old)
                if ann_date is not None and (now_date - ann_date).days <= 6:
                    binary_flags.append(f"Recent Board Meeting Intimation ({ts[:11]}): {head[:90]}")

        out.append(
            {
                "timestamp": ts,
                "subject": subj,
                "headline": head,
                "voice_summary": summary,
                "pdf_url": row.get("attchmntFile") or "",
            }
        )

    return {
        "status": "ok",
        "items": out,
        "adverse_flags": adverse_flags,
        "binary_flags": binary_flags,
    }


def fetch_upcoming_event_calendar(days_ahead: int = 5, timeout: int = 12) -> Dict[str, Any]:
    """
    Fetches NSE `/api/event-calendar` once for the entire market and maps symbols
    with binary board meetings / financial results within `[today .. today + days_ahead]`.
    """
    status, rows = _nse_json_get("/api/event-calendar", timeout=timeout)
    if status != "ok" or not isinstance(rows, list):
        return {"status": status, "by_symbol": {}}

    today = _ist_now().date()
    horizon = today + dt.timedelta(days=max(1, int(days_ahead)))
    by_sym: Dict[str, List[Dict[str, str]]] = {}

    for r in rows:
        sym = str(r.get("symbol") or "").strip().upper()
        raw_dt = str(r.get("date") or "").strip()
        purpose = str(r.get("purpose") or "").strip()
        desc = str(r.get("bm_desc") or "").strip()
        if not sym or not raw_dt:
            continue
        try:
            ev_dt = dt.datetime.strptime(raw_dt, "%d-%b-%Y").date()
        except ValueError:
            continue
        if today <= ev_dt <= horizon:
            comb = f"{purpose} {desc}".lower()
            is_binary = any(k in comb for k in BINARY_EVENT_KEYWORDS) or "result" in comb or "dividend" in comb
            by_sym.setdefault(sym, []).append(
                {
                    "date": ev_dt.isoformat(),
                    "purpose": purpose,
                    "description": desc[:180],
                    "is_binary": "true" if is_binary else "false",
                }
            )
    return {"status": "ok", "by_symbol": by_sym}


# ----------------------------------------------------------------------
# Individual File Parsers (Pure Functions — Directly Unit-Testable)
# ----------------------------------------------------------------------

def parse_bhavcopy_csv(
    text: str,
    expected_date: Optional[dt.date] = None,
    symbols_filter: Optional[Set[str]] = None,
) -> Tuple[dt.date, Dict[str, Dict[str, Any]]]:
    """
    Parses `sec_bhavdata_full_DDMMYYYY.csv` for EQ series, enforces `DATE1 == expected_date`,
    and preserves missing `DELIV_QTY` (`"-"`) as `None` rather than `0.0`.
    """
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header:
        raise ArchiveNotFound("Empty bhavcopy CSV")

    col_idx = {h.strip().upper(): i for i, h in enumerate(header)}
    required = (
        "SYMBOL", "SERIES", "DATE1", "PREV_CLOSE", "OPEN_PRICE",
        "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE", "AVG_PRICE",
        "TTL_TRD_QNTY", "DELIV_QTY", "DELIV_PER",
    )
    for req_col in required:
        if req_col not in col_idx:
            raise ValueError(f"Missing column {req_col} in bhavcopy")

    file_date: Optional[dt.date] = None
    rows: Dict[str, Dict[str, Any]] = {}

    for r in reader:
        if len(r) < len(col_idx):
            continue
        if file_date is None:
            raw_dt = r[col_idx["DATE1"]].strip()
            try:
                file_date = dt.datetime.strptime(raw_dt, "%d-%b-%Y").date()
            except ValueError:
                continue
            if expected_date is not None and file_date != expected_date:
                raise ArchiveNotFound(
                    f"Stale holiday bhavcopy: requested {expected_date.isoformat()}, got {file_date.isoformat()}"
                )
        series = r[col_idx["SERIES"]].strip().upper()
        if series != "EQ":
            continue
        sym = r[col_idx["SYMBOL"]].strip().upper()
        if symbols_filter is not None and sym not in symbols_filter:
            continue
        deliv_q = _optional_float(r[col_idx["DELIV_QTY"]])
        deliv_p = _optional_float(r[col_idx["DELIV_PER"]])
        rows[sym] = {
            "date": file_date.isoformat(),
            "prev_close": _safe_float(r[col_idx["PREV_CLOSE"]]),
            "open": _safe_float(r[col_idx["OPEN_PRICE"]]),
            "high": _safe_float(r[col_idx["HIGH_PRICE"]]),
            "low": _safe_float(r[col_idx["LOW_PRICE"]]),
            "close": _safe_float(r[col_idx["CLOSE_PRICE"]]),
            "vwap": _safe_float(r[col_idx["AVG_PRICE"]]),
            "volume": _safe_float(r[col_idx["TTL_TRD_QNTY"]]),
            "deliv_qty": deliv_q,
            "deliv_pct": deliv_p,
        }

    if file_date is None:
        raise ArchiveNotFound("No parseable rows in bhavcopy")
    return file_date, rows


def _bhavcopy_has_populated_delivery(raw_bytes: bytes) -> bool:
    """Prevents permanently caching an early evening bhavcopy whose EQ delivery column is still '-'."""
    try:
        txt = raw_bytes.decode("utf-8", "replace")
        _, rows = parse_bhavcopy_csv(txt)
        if not rows:
            return False
        eq_sample = list(rows.values())[:200]
        numeric_count = sum(1 for v in eq_sample if v["deliv_qty"] is not None and v["deliv_qty"] > 0)
        return numeric_count >= max(5, len(eq_sample) // 4)
    except Exception:
        return False


def parse_mtf_csv_with_meta(text: str) -> Tuple[Optional[dt.date], Dict[str, Dict[str, float]]]:
    """
    Parses `mrg_trading_*.csv` inside `mrg_trading_DDMMYY.zip`, extracting both the
    preamble `Reporting date` and the scripwise MTF book.
    """
    lines = text.splitlines()
    report_date: Optional[dt.date] = None
    start_idx = None
    for idx, line in enumerate(lines[:30]):
        m = re.search(r"reporting\s+date\s+(\d{1,2}-[A-Za-z]{3}-\d{4})", line, flags=re.IGNORECASE)
        if m and report_date is None:
            try:
                report_date = dt.datetime.strptime(m.group(1), "%d-%b-%Y").date()
            except ValueError:
                pass
        low = line.lower()
        if low.startswith("symbol,") and "qty fin" in low:
            start_idx = idx
            break
    if start_idx is None:
        for idx, line in enumerate(lines):
            low = line.lower()
            if low.startswith("symbol,") and "qty fin" in low:
                start_idx = idx
                break
    if start_idx is None:
        raise ValueError("Could not locate MTF scripwise header in mrg_trading CSV")

    reader = csv.reader(io.StringIO("\n".join(lines[start_idx:])))
    _ = next(reader, None)
    out: Dict[str, Dict[str, float]] = {}
    for r in reader:
        if len(r) < 4:
            continue
        sym = r[0].strip().upper()
        if not sym or sym.startswith("TOTAL"):
            continue
        shares = _safe_float(r[2])
        amt_lakhs = _safe_float(r[3])
        out[sym] = {
            "mtf_shares": shares,
            "mtf_lakhs": amt_lakhs,
            "mtf_cr": round(amt_lakhs / 100.0, 3),
        }
    return report_date, out


def parse_mtf_csv(text: str) -> Dict[str, Dict[str, float]]:
    _, data = parse_mtf_csv_with_meta(text)
    return data


def parse_cvar_dat(text: str) -> Dict[str, Dict[str, Any]]:
    """
    Parses NSCCL `C_VAR1_DDMMYYYY_*.DAT` record type `20` across `EQ`, `BE`, and `BZ` series
    (preferring `EQ` if duplicate symbol rows exist, while preserving 100%-margin `BE`/`BZ` rows):
      20,SYMBOL,SERIES,ISIN,SecVaR,IndexVaR,VaRMargin,ELM,AdHocMargin,TotalMargin
    """
    out: Dict[str, Dict[str, Any]] = {}
    for line in text.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 10 or parts[0].strip() != "20":
            continue
        series = parts[2].strip().upper()
        if series not in ("EQ", "BE", "BZ", "SM"):
            continue
        sym = parts[1].strip().upper()
        if not sym:
            continue
        if sym in out and out[sym].get("series") == "EQ" and series != "EQ":
            continue
        out[sym] = {
            "series": series,
            "isin": parts[3].strip(),
            "var_margin_pct": _safe_float(parts[6]),
            "elm_pct": _safe_float(parts[7]),
            "adhoc_margin_pct": _safe_float(parts[8]),
            "total_margin_pct": _safe_float(parts[9]),
        }
    return out


def parse_combineoi_csv(text: str, extra_ban_symbols: Optional[Set[str]] = None) -> Dict[str, Dict[str, Any]]:
    """
    Header-mapped parser for `combineoi_DDMMYYYY.csv`.
    Detects F&O ban whenever `Limit for Next Day` is non-numeric (e.g., `"No Fresh Positions"`
    or `"FORBIDDEN TO TRADE"`) OR when symbol appears in `fo_secban`.
    """
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header:
        return {}

    norm = {re.sub(r"\s+", " ", h.strip().lower()): i for i, h in enumerate(header)}

    def _find_col(*candidates: str, fallback: int) -> int:
        for cand in candidates:
            for k, i in norm.items():
                if cand in k:
                    return i
        return fallback

    i_sym = _find_col("nse symbol", "symbol", fallback=3)
    i_isin = _find_col("isin", fallback=1)
    i_mwpl = _find_col("mwpl", fallback=4)
    i_oi = _find_col("open interest", fallback=5)
    # Disambiguate "open interest" vs "future equivalent open interest"
    for k, idx in norm.items():
        if k == "open interest":
            i_oi = idx
            break
    i_futeq = _find_col("future equivalent", fallback=6)
    i_lim = _find_col("limit for next day", "limit", fallback=7)

    ban_set = extra_ban_symbols or set()
    out: Dict[str, Dict[str, Any]] = {}
    for r in reader:
        if len(r) <= max(i_sym, i_mwpl, i_oi, i_futeq, i_lim):
            continue
        sym = r[i_sym].strip().upper()
        if not sym:
            continue
        mwpl = _safe_float(r[i_mwpl])
        raw_oi = _safe_float(r[i_oi])
        futeq_oi = _safe_float(r[i_futeq])
        limit_raw = r[i_lim].strip()
        clean_lim = limit_raw.replace(",", "").strip()
        is_numeric_limit = bool(re.fullmatch(r"-?\d+(\.\d+)?", clean_lim)) if clean_lim else False
        in_ban = (not is_numeric_limit) or (sym in ban_set)
        mwpl_pct = round((futeq_oi / mwpl) * 100.0, 2) if mwpl > 0 else 0.0
        contract_delta = round(futeq_oi / raw_oi, 4) if raw_oi > 0 else 0.0
        out[sym] = {
            "isin": r[i_isin].strip() if i_isin < len(r) else "",
            "mwpl": mwpl,
            "raw_oi": raw_oi,
            "futeq_oi": futeq_oi,
            "mwpl_pct": mwpl_pct,
            "contract_delta": contract_delta,
            "in_ban_next_day": in_ban,
            "limit_for_next_day": limit_raw,
        }
    return out


def parse_fo_secban_csv(text: str) -> Set[str]:
    banned: Set[str] = set()
    for line in text.splitlines():
        s = line.strip()
        if not s or "securities in ban" in s.lower():
            continue
        parts = [p.strip().upper() for p in s.split(",") if p.strip()]
        if len(parts) >= 2:
            banned.add(parts[1])
        elif len(parts) == 1 and parts[0].isalpha():
            banned.add(parts[0])
    return banned


def parse_reg1_ind_csv(text: str) -> Dict[str, Dict[str, Any]]:
    """
    Header-aware parser for `REG1_INDddmmyy.csv`.
    `"100"` (or empty) denotes CLEAR / NOT APPLICABLE.
    Separates hard surveillance/manipulation blocks (incl. `<100 unique PANs`, Unsolicited SMS,
    Add-on PB, Social Media, Suspended `Status=='S'`, ASM/GSM/IRP/Default/ICA/Pledge/ESM/BZ-SZ)
    from soft flags (`LOSS_MAKING`, `PE > 50`).
    """
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header:
        return {}

    # Default index map (verified against 63-column NSE REG1_IND) overridden by header substring matches
    hard_col_map: Dict[int, str] = {
        5: "GSM",
        6: "LT_ASM",
        7: "UNSOLICITED_SMS",
        8: "IRP_INSOLVENCY",
        9: "ST_ASM",
        10: "CREDIT_DEFAULT",
        11: "ICA",
        14: "PROMOTER_PLEDGE_ALERT",
        15: "ADDON_PRICE_BAND",
        16: "TOTAL_PLEDGE_ALERT",
        17: "SOCIAL_MEDIA_CAUTION",
        18: "ESM",
        20: "ENCUMBERED_GT_50PCT",
        21: "BZ_SZ_SERIES",
        22: "LISTING_FEE_DEFAULT",
        24: "FNO_EXIT_NOTICE",
        27: "LOW_UNIQUE_PAN_LT_100",
    }
    soft_col_map: Dict[int, str] = {
        19: "LOSS_MAKING",
        25: "PE_GT_50",
    }

    hdr_rules_hard = (
        ("gsm", "GSM"),
        ("long_term_additional_surveillance", "LT_ASM"),
        ("unsolicited_sms", "UNSOLICITED_SMS"),
        ("insolvency_resolution", "IRP_INSOLVENCY"),
        ("short_term_additional_surveillance", "ST_ASM"),
        ("default", "CREDIT_DEFAULT"),
        ("ica", "ICA"),
        ("add-on_pb", "ADDON_PRICE_BAND"),
        ("total pledge", "TOTAL_PLEDGE_ALERT"),
        ("social media", "SOCIAL_MEDIA_CAUTION"),
        ("esm", "ESM"),
        ("overall encumbered", "ENCUMBERED_GT_50PCT"),
        ("under bz/sz", "BZ_SZ_SERIES"),
        ("annual listing", "LISTING_FEE_DEFAULT"),
        ("derivative contracts in the scrip", "FNO_EXIT_NOTICE"),
        ("less than 100 unique pan", "LOW_UNIQUE_PAN_LT_100"),
    )
    # Apply header discovery when real descriptive column names are present
    has_real_headers = any("gsm" in h.lower() or "surveillance" in h.lower() for h in header)
    if has_real_headers:
        hard_col_map = {}
        soft_col_map = {}
        for idx, h in enumerate(header):
            hl = h.strip().lower()
            if hl == "pledge":
                hard_col_map[idx] = "PROMOTER_PLEDGE_ALERT"
                continue
            if "loss making" in hl:
                soft_col_map[idx] = "LOSS_MAKING"
                continue
            if "pe is greater than 50" in hl:
                soft_col_map[idx] = "PE_GT_50"
                continue
            for pat, lbl in hdr_rules_hard:
                if pat == "default" and "listing" in hl:
                    continue
                if pat in hl:
                    hard_col_map[idx] = lbl
                    break

    out: Dict[str, Dict[str, Any]] = {}
    for r in reader:
        if len(r) < 15:
            continue
        sym = r[1].strip().upper()
        status_code = r[3].strip().upper() if len(r) > 3 else ""
        series = r[4].strip().upper() if len(r) > 4 else ""
        if not sym or series not in ("EQ", "BE", "BZ", "SM"):
            continue
        hard_flags: List[str] = []
        soft_flags: List[str] = []
        if status_code == "S":
            hard_flags.append("SUSPENDED")
        for col_i, label in hard_col_map.items():
            if col_i < len(r):
                v = r[col_i].strip()
                if v and v != "100":
                    hard_flags.append(f"{label}:{v}" if v not in ("0", "1") else label)
        for col_i, label in soft_col_map.items():
            if col_i < len(r):
                v = r[col_i].strip()
                if v and v != "100":
                    soft_flags.append(label)
        if series in ("BE", "BZ") and f"SERIES_{series}" not in hard_flags:
            hard_flags.append(f"SERIES_{series}")

        out[sym] = {
            "series": series,
            "status": status_code,
            "hard_flags": hard_flags,
            "soft_flags": soft_flags,
            "is_clean": len(hard_flags) == 0,
            "pe_gt_50_flag": "PE_GT_50" in soft_flags,
        }
    return out


def parse_52w_high_low_csv(text: str) -> Dict[str, Dict[str, float]]:
    """
    Parses `/content/CM_52_wk_High_low_DDMMYYYY.csv` (corporate-action-adjusted 52W High/Low).
    """
    lines = text.splitlines()
    start_idx = None
    for idx, line in enumerate(lines[:10]):
        if "SYMBOL" in line.upper() and "52_WEEK_HIGH" in line.upper():
            start_idx = idx
            break
    if start_idx is None:
        return {}
    reader = csv.reader(io.StringIO("\n".join(lines[start_idx:])))
    _ = next(reader, None)
    out: Dict[str, Dict[str, float]] = {}
    for r in reader:
        if len(r) < 5:
            continue
        sym = r[0].strip().strip('"').upper()
        series = r[1].strip().strip('"').upper()
        if series != "EQ":
            continue
        hi = _optional_float(r[2].strip('"'))
        lo = _optional_float(r[4].strip('"'))
        if sym and hi is not None and hi > 0:
            out[sym] = {"high_52w": hi, "low_52w": lo or 0.0}
    return out


def parse_fo_udiff_bhavcopy(text: str, symbols_filter: Optional[Set[str]] = None) -> Dict[str, Dict[str, Any]]:
    """
    Parses NSE F&O UDiFF bhavcopy (`BhavCopy_NSE_FO_0_0_0_YYYYMMDD_F_0000.csv`) to extract
    for every F&O equity:
      - Actual Stock Futures (`STF`) total Open Interest, OI change, andOI change %
      - Nearest unexpired Option (`STO`) Call OI Wall (`strike >= spot`) & Put Support Wall (`strike <= spot`)
      - Standard F&O `lot_size` (`NewBrdLotQty`)
    """
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header:
        return {}
    idx = {h.strip(): i for i, h in enumerate(header)}
    req = ("TradDt", "FinInstrmTp", "TckrSymb", "XpryDt", "StrkPric", "OptnTp", "ClsPric", "UndrlygPric", "OpnIntrst", "ChngInOpnIntrst")
    if any(k not in idx for k in req):
        return {}

    i_td = idx["TradDt"]
    i_tp = idx["FinInstrmTp"]
    i_sym = idx["TckrSymb"]
    i_exp = idx["XpryDt"]
    i_strk = idx["StrkPric"]
    i_opt = idx["OptnTp"]
    i_cls = idx["ClsPric"]
    i_und = idx["UndrlygPric"]
    i_oi = idx["OpnIntrst"]
    i_chg = idx["ChngInOpnIntrst"]
    i_lot = idx.get("NewBrdLotQty")

    fut_agg: Dict[str, List[float]] = {}  # sym -> [oi, chg_oi, lot]
    opt_by_sym_exp: Dict[str, Dict[str, List[Tuple[str, float, float, float, float, float]]]] = {}

    for r in reader:
        if len(r) <= max(i_oi, i_chg):
            continue
        inst_tp = r[i_tp].strip().upper()
        if inst_tp not in ("STF", "STO"):
            continue
        sym = r[i_sym].strip().upper()
        if symbols_filter is not None and sym not in symbols_filter:
            continue
        oi = _safe_float(r[i_oi])
        chg_oi = _safe_float(r[i_chg])
        lot = _safe_float(r[i_lot]) if (i_lot is not None and i_lot < len(r)) else 0.0

        if inst_tp == "STF":
            cur = fut_agg.setdefault(sym, [0.0, 0.0, 0.0])
            cur[0] += oi
            cur[1] += chg_oi
            if lot > 0:
                cur[2] = lot
        else:
            trad_dt = r[i_td].strip()
            exp_dt = r[i_exp].strip()
            if exp_dt < trad_dt:
                continue
            opt_tp = r[i_opt].strip().upper()
            if opt_tp not in ("CE", "PE"):
                continue
            strike = _safe_float(r[i_strk])
            cls_px = _safe_float(r[i_cls])
            und_px = _safe_float(r[i_und])
            opt_by_sym_exp.setdefault(sym, {}).setdefault(exp_dt, []).append((opt_tp, strike, cls_px, und_px, oi, chg_oi))
            if lot > 0 and sym in fut_agg and fut_agg[sym][2] == 0:
                fut_agg[sym][2] = lot

    all_syms = set(fut_agg.keys()) | set(opt_by_sym_exp.keys())
    out: Dict[str, Dict[str, Any]] = {}
    for sym in all_syms:
        f_oi, f_chg, lot_sz = fut_agg.get(sym, [0.0, 0.0, 0.0])
        prev_f_oi = f_oi - f_chg
        fut_oi_chg_pct = round((f_chg / prev_f_oi) * 100.0, 2) if prev_f_oi > 0 else 0.0

        nearest_exp = None
        call_wall = None
        put_wall = None
        exp_map = opt_by_sym_exp.get(sym)
        if exp_map:
            nearest_exp = sorted(exp_map.keys())[0]
            chain = exp_map[nearest_exp]
            spot_ref = next((u for _, _, _, u, _, _ in chain if u > 0), 0.0)
            calls = [(strk, cls, oi, chg) for tp, strk, cls, _, oi, chg in chain if tp == "CE" and (spot_ref <= 0 or strk >= spot_ref * 0.995) and oi > 0]
            puts = [(strk, cls, oi, chg) for tp, strk, cls, _, oi, chg in chain if tp == "PE" and (spot_ref <= 0 or strk <= spot_ref * 1.005) and oi > 0]
            if calls:
                c_best = max(calls, key=lambda x: (x[2], -x[0]))
                call_wall = {
                    "expiry": nearest_exp,
                    "strike": c_best[0],
                    "close_ltp": c_best[1],
                    "oi": c_best[2],
                    "oi_change": c_best[3],
                }
            if puts:
                p_best = max(puts, key=lambda x: (x[2], x[0]))
                put_wall = {
                    "expiry": nearest_exp,
                    "strike": p_best[0],
                    "close_ltp": p_best[1],
                    "oi": p_best[2],
                    "oi_change": p_best[3],
                }

        out[sym] = {
            "lot_size": int(lot_sz) if lot_sz > 0 else None,
            "stf_oi": f_oi,
            "stf_oi_change": f_chg,
            "stf_oi_change_pct": fut_oi_chg_pct,
            "nearest_expiry": nearest_exp,
            "call_wall": call_wall,
            "put_wall": put_wall,
        }
    return out


def parse_bulk_block_csv(text: str, target_date: Optional[dt.date] = None) -> Dict[str, float]:
    """
    Computes net institutional/large-client SELL pressure in Rs Crores (`sell_cr - buy_cr`)
    per symbol on `target_date` (or across the file if `target_date` is None).
    """
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header:
        return {}
    net_sell_cr: Dict[str, float] = {}
    for r in reader:
        if len(r) < 7:
            continue
        raw_dt = r[0].strip()
        if target_date is not None:
            try:
                d = dt.datetime.strptime(raw_dt, "%d-%b-%Y").date()
                if d != target_date:
                    continue
            except ValueError:
                continue
        sym = r[1].strip().upper()
        side = r[4].strip().upper()
        qty = _safe_float(r[5])
        px = _safe_float(r[6])
        val_cr = (qty * px) / 1e7
        if side.startswith("S"):
            net_sell_cr[sym] = net_sell_cr.get(sym, 0.0) + val_cr
        elif side.startswith("B"):
            net_sell_cr[sym] = net_sell_cr.get(sym, 0.0) - val_cr
    return {k: round(v, 2) for k, v in net_sell_cr.items()}


def parse_index_close_csv(text: str) -> Dict[str, Dict[str, float]]:
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header:
        return {}
    out: Dict[str, Dict[str, float]] = {}
    for r in reader:
        if len(r) < 8:
            continue
        name = r[0].strip().upper()
        out[name] = {
            "close": _safe_float(r[5]),
            "change_pct": _safe_float(r[7]),
            "pe": _safe_float(r[10]) if len(r) > 10 else 0.0,
        }
    return out


# ----------------------------------------------------------------------
# Corporate-Action Back-Adjustment & Technicals Engine
# ----------------------------------------------------------------------

def _matches_known_ca_factor(ratio: float, tol_rel: float = 0.022) -> bool:
    return any(abs(ratio - f) / f <= tol_rel for f in KNOWN_CA_RATIOS)


def adjust_series_for_splits(
    bars: List[Dict[str, Any]],
    ladder_dates: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """
    Detects corporate split/bonus base-price adjustments when `prev_close[t] / close[t-1]`
    diverges by > 1.5% across consecutive market sessions (or clean standard split/bonus
    factors like 1:10 bonus = 0.9091, 2:1 = 0.5, 10:1 = 0.1).
    Quarantines unexplained large gaps across missing/suspended sessions (`unverified_gap=True`)
    instead of fabricating splits!
    """
    adj = [dict(b) for b in bars]
    events: List[Dict[str, Any]] = []
    unverified_gap = False
    date_pos = {d: idx for idx, d in enumerate(ladder_dates)} if ladder_dates else None

    for i in range(1, len(adj)):
        prior_close = adj[i - 1]["close"]
        ex_prev_close = adj[i]["prev_close"]
        if prior_close <= 0 or ex_prev_close <= 0:
            continue
        ratio = ex_prev_close / prior_close
        rel_diff = abs(ratio - 1.0)
        if rel_diff <= 0.015:
            continue

        # Check whether the two bars are consecutive trading sessions in the market ladder
        consecutive = True
        if date_pos is not None:
            p0 = date_pos.get(adj[i - 1]["date"])
            p1 = date_pos.get(adj[i]["date"])
            if p0 is not None and p1 is not None and (p1 - p0) > 1:
                consecutive = False
        else:
            try:
                d0 = dt.date.fromisoformat(adj[i - 1]["date"])
                d1 = dt.date.fromisoformat(adj[i]["date"])
                if (d1 - d0).days > 6:
                    consecutive = False
            except ValueError:
                pass

        known_factor = _matches_known_ca_factor(ratio)
        if consecutive and (known_factor or rel_diff >= 0.045):
            events.append(
                {
                    "ex_date": adj[i]["date"],
                    "adjustment_factor": round(ratio, 6),
                    "approx_split": f"{round(1.0 / ratio, 2)}:1" if ratio < 1.0 else f"1:{round(ratio, 2)}",
                }
            )
            for j in range(0, i):
                for px_key in ("prev_close", "open", "high", "low", "close", "vwap"):
                    adj[j][px_key] = adj[j][px_key] * ratio
                if adj[j].get("volume") is not None:
                    adj[j]["volume"] = adj[j]["volume"] / ratio
                if adj[j].get("deliv_qty") is not None:
                    adj[j]["deliv_qty"] = adj[j]["deliv_qty"] / ratio
        else:
            unverified_gap = True

    return adj, events, unverified_gap


def compute_technicals(
    bars_raw: List[Dict[str, Any]],
    flag_window: int = 3,
    ladder_dates: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Computes split-adjusted EMA(20) (SMA-seeded), true SMA(50), true SMA(100),
    Wilder RSI(14), Wilder ATR(14), Close Location Value (`clv`), 20D median turnover,
    prior-month reference close (for NSE price-slab ticks), and consolidation flag box.
    """
    if not bars_raw:
        raise ValueError("Empty bar history")
    bars, split_events, unverified_gap = adjust_series_for_splits(bars_raw, ladder_dates=ladder_dates)
    closes = [b["close"] for b in bars]
    n = len(bars)
    latest = bars[-1]

    # SMA-seeded EMA(20)
    seed_len = min(20, n)
    ema20 = sum(closes[:seed_len]) / seed_len
    k20 = 2.0 / (20.0 + 1.0)
    for c in closes[seed_len:]:
        ema20 = c * k20 + ema20 * (1.0 - k20)

    sma50: Optional[float] = (sum(closes[-50:]) / 50.0) if n >= 50 else None
    sma100: Optional[float] = (sum(closes[-100:]) / 100.0) if n >= 100 else None

    # Wilder RSI(14) & Wilder ATR(14)
    rsi14 = 50.0
    atr14 = max(0.01, latest["high"] - latest["low"])
    if n >= 2:
        gains: List[float] = []
        losses: List[float] = []
        trs: List[float] = []
        for i in range(1, n):
            diff = closes[i] - closes[i - 1]
            gains.append(max(0.0, diff))
            losses.append(max(0.0, -diff))
            tr = max(
                bars[i]["high"] - bars[i]["low"],
                abs(bars[i]["high"] - closes[i - 1]),
                abs(bars[i]["low"] - closes[i - 1]),
            )
            trs.append(tr)

        period = min(14, len(trs))
        avg_gain = sum(gains[:period]) / period
        avg_loss = sum(losses[:period]) / period
        atr_val = sum(trs[:period]) / period
        for i in range(period, len(trs)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period
            atr_val = (atr_val * (period - 1) + trs[i]) / period

        if avg_gain == 0.0 and avg_loss == 0.0:
            rsi14 = 50.0
        elif avg_loss == 0.0:
            rsi14 = 100.0
        else:
            rs = avg_gain / avg_loss
            rsi14 = 100.0 - (100.0 / (1.0 + rs))
        atr14 = max(0.01, atr_val)

    # Delivery metrics (strictly preserving None when DELIV_QTY was "-")
    latest_deliv_qty = latest.get("deliv_qty")
    delivery_missing = latest_deliv_qty is None
    prior_deliv = [
        float(b["deliv_qty"])
        for b in bars[-11:-1]
        if b.get("deliv_qty") is not None and float(b["deliv_qty"]) > 0
    ]
    if not prior_deliv:
        prior_deliv = [
            float(b["deliv_qty"])
            for b in bars[-10:]
            if b.get("deliv_qty") is not None and float(b["deliv_qty"]) > 0
        ]
    avg_10d_deliv = sum(prior_deliv) / len(prior_deliv) if prior_deliv else 0.0
    if latest_deliv_qty is not None and avg_10d_deliv > 0:
        deliv_mult_10d = float(latest_deliv_qty) / avg_10d_deliv
        latest_deliv_cr = (float(latest_deliv_qty) * latest["close"]) / 1e7
    else:
        deliv_mult_10d = 0.0
        latest_deliv_cr = 0.0

    # 20-day median turnover (Rs Cr)
    recent_turnovers = [(b["close"] * b["volume"]) / 1e7 for b in bars[-20:] if b["volume"] > 0]
    median_20d_turnover_cr = statistics.median(recent_turnovers) if recent_turnovers else 0.0

    # Prior-month close for NSE price-band tick inference
    latest_ym = latest["date"][:7]
    prior_month_bars = [b["close"] for b in bars if b["date"][:7] < latest_ym]
    prior_month_close = prior_month_bars[-1] if prior_month_bars else latest["close"]

    # Consolidation flag box prior to latest session
    effective_flag_bars = 0
    if n >= 3:
        prior_slice = bars[max(0, n - 1 - flag_window) : n - 1]
        effective_flag_bars = len(prior_slice)
        flag_high = max(b["high"] for b in prior_slice)
        flag_low = min(b["low"] for b in prior_slice)
        if len(prior_slice) > 2 and (flag_high - flag_low) > 1.5 * atr14:
            tight_slice = bars[max(0, n - 3) : n - 1]
            t_hi = max(b["high"] for b in tight_slice)
            t_lo = min(b["low"] for b in tight_slice)
            if (t_hi - t_lo) < (flag_high - flag_low):
                flag_high, flag_low = t_hi, t_lo
                effective_flag_bars = len(tight_slice)
    else:
        flag_high = latest["high"]
        flag_low = latest["low"]
        effective_flag_bars = n

    window_high = max(b["high"] for b in bars)
    window_low = min(b["low"] for b in bars)

    # Split-safe daily return directly from latest exchange-adjusted prev_close!
    if latest["prev_close"] > 0:
        day_ret_pct = ((latest["close"] / latest["prev_close"]) - 1.0) * 100.0
    elif n >= 2 and bars[-2]["close"] > 0:
        day_ret_pct = ((latest["close"] - bars[-2]["close"]) / bars[-2]["close"]) * 100.0
    else:
        day_ret_pct = 0.0

    ret_20d_pct = (((closes[-1] / closes[-21]) - 1.0) * 100.0) if n >= 21 and closes[-21] > 0 else 0.0
    ret_60d_pct = (((closes[-1] / closes[-61]) - 1.0) * 100.0) if n >= 61 and closes[-61] > 0 else 0.0
    day_span = latest["high"] - latest["low"]
    clv = ((latest["close"] - latest["low"]) / day_span) if day_span > 0 else 0.5

    return {
        "sessions_count": n,
        "latest_date": latest["date"],
        "close": round(latest["close"], 2),
        "prev_close": round(latest["prev_close"], 2),
        "prior_month_close": round(prior_month_close, 2),
        "vwap": round(latest["vwap"], 2),
        "day_return_pct": round(day_ret_pct, 2),
        "return_20d_pct": round(ret_20d_pct, 2),
        "return_60d_pct": round(ret_60d_pct, 2),
        "clv": round(clv, 3),
        "ema20": round(ema20, 2),
        "sma50": round(sma50, 2) if sma50 is not None else None,
        "sma100": round(sma100, 2) if sma100 is not None else None,
        "rsi14": round(rsi14, 2),
        "atr14": round(atr14, 2),
        "window_high": round(window_high, 2),
        "window_low": round(window_low, 2),
        "flag_high": round(flag_high, 2),
        "flag_low": round(flag_low, 2),
        "effective_flag_bars": effective_flag_bars,
        "median_20d_turnover_cr": round(median_20d_turnover_cr, 2),
        "delivery_missing": delivery_missing,
        "latest_deliv_qty": round(float(latest_deliv_qty), 0) if latest_deliv_qty is not None else None,
        "latest_deliv_cr": round(latest_deliv_cr, 2),
        "latest_deliv_pct": round(float(latest["deliv_pct"]), 2) if latest.get("deliv_pct") is not None else None,
        "avg_10d_deliv_qty": round(avg_10d_deliv, 0),
        "deliv_mult_10d": round(deliv_mult_10d, 2),
        "split_adjustments_detected": split_events,
        "unverified_price_gap": unverified_gap,
    }


# ----------------------------------------------------------------------
# Parallel Archive Walkers & Auxiliary Market Snapshots
# ----------------------------------------------------------------------

def _iter_weekdays_back(anchor: dt.date, max_calendar_days: int = 240) -> Iterable[dt.date]:
    for offset in range(0, max_calendar_days + 1):
        d = anchor - dt.timedelta(days=offset)
        if d.weekday() < 5:
            yield d


def fetch_bhav_ladder(
    sessions: int = 65,
    anchor_date: Optional[dt.date] = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    symbols_filter: Optional[Set[str]] = None,
    max_workers: int = 8,
) -> List[Tuple[dt.date, Dict[str, Dict[str, Any]]]]:
    """
    Fetches `sessions` deduplicated trading days of `sec_bhavdata_full` in parallel
    batches using `ThreadPoolExecutor`, validating `DATE1` and non-pending delivery.
    """
    _evict_old_cache_files(cache_dir)
    anchor = anchor_date or _ist_now().date()
    max_cal = max(45, int(sessions * 1.85) + 15)
    candidate_dates = list(_iter_weekdays_back(anchor, max_calendar_days=max_cal))

    collected: Dict[dt.date, Dict[str, Dict[str, Any]]] = {}
    batch_size = max(8, min(24, max_workers * 3))

    def _fetch_one(d: dt.date) -> Optional[Tuple[dt.date, Dict[str, Dict[str, Any]]]]:
        path = f"/products/content/sec_bhavdata_full_{d.strftime('%d%m%Y')}.csv"
        raw = _http_fetch_bytes(
            path,
            cache_dir=cache_dir,
            ttl_seconds=_same_day_ttl(d),
            validator=_bhavcopy_has_populated_delivery,
        )
        f_date, parsed = parse_bhavcopy_csv(
            raw.decode("utf-8", "replace"),
            expected_date=d,
            symbols_filter=symbols_filter,
        )
        return f_date, parsed

    for start in range(0, len(candidate_dates), batch_size):
        if len(collected) >= sessions:
            break
        need = sessions - len(collected)
        chunk = candidate_dates[start : start + max(batch_size, need + 4)]
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(_fetch_one, d): d for d in chunk}
            for fut in as_completed(futs):
                try:
                    res = fut.result()
                    if res is not None and res[0] not in collected:
                        collected[res[0]] = res[1]
                except (ArchiveNotFound, ValueError, csv.Error):
                    continue

    ordered_dates = sorted(collected.keys())[-sessions:]
    return [(d, collected[d]) for d in ordered_dates]


def fetch_latest_n_archives(
    kind: str,
    count: int = 2,
    anchor_date: Optional[dt.date] = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    symbols_filter: Optional[Set[str]] = None,
) -> List[Tuple[dt.date, Any]]:
    """
    Walks backward from `anchor_date` to collect `count` validated snapshots for:
      - `mtf` (keyed by internal `Reporting date` when present)
      - `cvar` (probing intraday slots `6, 5, 4, 3, 2, 1` in descending order!)
      - `combineoi` (cross-checked with `fo_secban_DDMMYYYY.csv`)
      - `reg1`
      - `high52w` (`/content/CM_52_wk_High_low_DDMMYYYY.csv`)
      - `fo_udiff` (`/content/fo/BhavCopy_NSE_FO_0_0_0_YYYYMMDD_F_0000.csv.zip`)
      - `ind_close` (`/content/indices/ind_close_all_DDMMYYYY.csv`)
    """
    anchor = anchor_date or _ist_now().date()
    out: List[Tuple[dt.date, Any]] = []
    seen_eff_dates: Set[dt.date] = set()

    for d in _iter_weekdays_back(anchor, max_calendar_days=30):
        ttl = _same_day_ttl(d)
        try:
            if kind == "mtf":
                path = f"/content/equities/mrg_trading_{d.strftime('%d%m%y')}.zip"
                raw = _http_fetch_bytes(path, cache_dir=cache_dir, ttl_seconds=ttl)
                with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                    csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
                    if not csv_names:
                        continue
                    rep_dt, parsed = parse_mtf_csv_with_meta(zf.read(csv_names[0]).decode("utf-8", "replace"))
                eff_d = rep_dt or d
                if parsed and eff_d not in seen_eff_dates:
                    seen_eff_dates.add(eff_d)
                    out.append((eff_d, parsed))
            elif kind == "cvar":
                parsed_cvar = None
                for slot in ("6", "5", "4", "3", "2", "1"):
                    path = f"/archives/nsccl/var/C_VAR1_{d.strftime('%d%m%Y')}_{slot}.DAT"
                    # For today's date, never permanently cache intraday slots before 19:30 IST
                    slot_ttl = 900 if d >= _ist_now().date() else None
                    try:
                        raw = _http_fetch_bytes(
                            path,
                            cache_dir=cache_dir,
                            ttl_seconds=slot_ttl,
                            validator=lambda b, dd=d: (
                                len(b) > 64
                                and len(b.decode("utf-8", "replace").splitlines()[0].split(",")) >= 2
                                and b.decode("utf-8", "replace").splitlines()[0].split(",")[1].strip() == dd.strftime("%d%m%Y")
                            ),
                        )
                        txt = raw.decode("utf-8", "replace")
                        first = txt.splitlines()[0].split(",") if txt.splitlines() else []
                        if len(first) < 2 or first[1].strip() != d.strftime("%d%m%Y"):
                            continue
                        parsed_cvar = parse_cvar_dat(txt)
                        if parsed_cvar:
                            break
                    except ArchiveNotFound:
                        continue
                if parsed_cvar and d not in seen_eff_dates:
                    seen_eff_dates.add(d)
                    out.append((d, parsed_cvar))
            elif kind == "combineoi":
                path = f"/archives/nsccl/mwpl/combineoi_{d.strftime('%d%m%Y')}.zip"
                raw = _http_fetch_bytes(path, cache_dir=cache_dir, ttl_seconds=ttl)
                ban_syms: Set[str] = set()
                try:
                    ban_raw = _http_fetch_bytes(
                        f"/archives/fo/sec_ban/fo_secban_{d.strftime('%d%m%Y')}.csv",
                        cache_dir=cache_dir,
                        ttl_seconds=ttl,
                    )
                    ban_syms = parse_fo_secban_csv(ban_raw.decode("utf-8", "replace"))
                except ArchiveNotFound:
                    pass
                with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                    csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
                    if not csv_names:
                        continue
                    parsed = parse_combineoi_csv(
                        zf.read(csv_names[0]).decode("utf-8", "replace"),
                        extra_ban_symbols=ban_syms,
                    )
                if parsed and d not in seen_eff_dates:
                    seen_eff_dates.add(d)
                    out.append((d, parsed))
            elif kind == "reg1":
                path = f"/content/cm/REG1_IND{d.strftime('%d%m%y')}.csv"
                raw = _http_fetch_bytes(path, cache_dir=cache_dir, ttl_seconds=ttl)
                parsed = parse_reg1_ind_csv(raw.decode("utf-8", "replace"))
                if parsed and d not in seen_eff_dates:
                    seen_eff_dates.add(d)
                    out.append((d, parsed))
            elif kind == "high52w":
                path = f"/content/CM_52_wk_High_low_{d.strftime('%d%m%Y')}.csv"
                raw = _http_fetch_bytes(path, cache_dir=cache_dir, ttl_seconds=ttl)
                parsed = parse_52w_high_low_csv(raw.decode("utf-8", "replace"))
                if parsed and d not in seen_eff_dates:
                    seen_eff_dates.add(d)
                    out.append((d, parsed))
            elif kind == "fo_udiff":
                path = f"/content/fo/BhavCopy_NSE_FO_0_0_0_{d.strftime('%Y%m%d')}_F_0000.csv.zip"
                raw = _http_fetch_bytes(path, cache_dir=cache_dir, ttl_seconds=ttl)
                with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                    csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
                    if not csv_names:
                        continue
                    parsed = parse_fo_udiff_bhavcopy(
                        zf.read(csv_names[0]).decode("utf-8", "replace"),
                        symbols_filter=symbols_filter,
                    )
                if parsed and d not in seen_eff_dates:
                    seen_eff_dates.add(d)
                    out.append((d, parsed))
            elif kind == "ind_close":
                path = f"/content/indices/ind_close_all_{d.strftime('%d%m%Y')}.csv"
                raw = _http_fetch_bytes(path, cache_dir=cache_dir, ttl_seconds=ttl)
                parsed = parse_index_close_csv(raw.decode("utf-8", "replace"))
                if parsed and d not in seen_eff_dates:
                    seen_eff_dates.add(d)
                    out.append((d, parsed))
            else:
                raise ValueError(f"Unknown archive kind '{kind}'")

            if len(out) >= count:
                break
        except (ArchiveNotFound, zipfile.BadZipFile, ValueError, csv.Error):
            continue

    out.reverse()  # oldest -> newest
    return out


def fetch_bulk_block_net_sells(target_date: Optional[dt.date], cache_dir: Path = DEFAULT_CACHE_DIR) -> Dict[str, float]:
    combined: Dict[str, float] = {}
    for path in ("/content/equities/bulk.csv", "/content/equities/block.csv"):
        try:
            raw = _http_fetch_bytes(path, cache_dir=cache_dir, ttl_seconds=1800)
            part = parse_bulk_block_csv(raw.decode("utf-8", "replace"), target_date=target_date)
            for k, v in part.items():
                combined[k] = round(combined.get(k, 0.0) + v, 2)
        except ArchiveNotFound:
            continue
    return combined


def _fetch_auxiliary_feeds_parallel(
    anchor: Optional[dt.date],
    cache_dir: Path,
    include_udiff: bool = True,
    symbols_filter: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    tasks: Dict[str, Callable[[], Any]] = {
        "mtf": lambda: fetch_latest_n_archives("mtf", count=6, anchor_date=anchor, cache_dir=cache_dir),
        "cvar": lambda: fetch_latest_n_archives("cvar", count=2, anchor_date=anchor, cache_dir=cache_dir),
        "combineoi": lambda: fetch_latest_n_archives("combineoi", count=2, anchor_date=anchor, cache_dir=cache_dir),
        "reg1": lambda: fetch_latest_n_archives("reg1", count=1, anchor_date=anchor, cache_dir=cache_dir),
        "high52w": lambda: fetch_latest_n_archives("high52w", count=1, anchor_date=anchor, cache_dir=cache_dir),
        "ind_close": lambda: fetch_latest_n_archives("ind_close", count=1, anchor_date=anchor, cache_dir=cache_dir),
    }
    if include_udiff:
        tasks["fo_udiff"] = lambda: fetch_latest_n_archives(
            "fo_udiff", count=1, anchor_date=anchor, cache_dir=cache_dir, symbols_filter=symbols_filter
        )

    results: Dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futs = {pool.submit(fn): name for name, fn in tasks.items()}
        for fut in as_completed(futs):
            name = futs[fut]
            try:
                results[name] = fut.result()
            except Exception:
                results[name] = []
    return results


# ----------------------------------------------------------------------
# Cross-Sectional Alpha Scorer (Pure Function — Fail-Closed & Unit-Testable)
# ----------------------------------------------------------------------

def score_cross_sectional_setups(
    bhav_ladder: List[Tuple[dt.date, Dict[str, Dict[str, Any]]]],
    mtf_snapshots: List[Tuple[dt.date, Dict[str, Dict[str, float]]]],
    cvar_snapshots: List[Tuple[dt.date, Dict[str, Dict[str, Any]]]],
    combineoi_snapshots: List[Tuple[dt.date, Dict[str, Dict[str, Any]]]],
    reg1_snapshot: Dict[str, Dict[str, Any]],
    fo_udiff_map: Optional[Dict[str, Dict[str, Any]]] = None,
    bulk_block_net_sells: Optional[Dict[str, float]] = None,
    top_n: int = 8,
) -> Dict[str, Any]:
    """
    Fail-closed cross-sectional scorer across 3 NSE clearing regimes:
      1. `clean_cash_longs`: Unleveraged cash delivery surge + verified MTF presence with
         flat/falling MTF + positive trend/CLV/RSI bounds + clean REG1/C_VAR1 + non-negative
         derivatives OI (`ANGELONE` archetype).
      2. `mtf_ban_trap_shorts`: Bloated MTF exit days (>= 3.5d, >= Rs 100 Cr) + fresh
         F&O Ban Exit or >= 80% MWPL crowding (`KAYNES` archetype; tagged with executability).
      3. `margin_shock_shorts`: Sudden C_VAR1 AdHoc / Total margin hike >= +8/+10pp
         forcing T+1 broker margin calls (`SUPRIYA` archetype; tagged `FNO_ELIGIBLE` vs `MIS_INTRADAY_ONLY`).
    """
    if not bhav_ladder:
        raise ValueError("bhav_ladder cannot be empty")

    latest_date, latest_bhav = bhav_ladder[-1]
    ladder_dates = [d.isoformat() for d, _ in bhav_ladder]

    data_quality = {
        "bhav_sessions": len(bhav_ladder),
        "bhav_latest_date": latest_date.isoformat(),
        "mtf_snapshots": len(mtf_snapshots),
        "mtf_window": [mtf_snapshots[0][0].isoformat(), mtf_snapshots[-1][0].isoformat()] if mtf_snapshots else [],
        "cvar_snapshots": len(cvar_snapshots),
        "cvar_latest_date": cvar_snapshots[-1][0].isoformat() if cvar_snapshots else None,
        "combineoi_snapshots": len(combineoi_snapshots),
        "combineoi_latest_date": combineoi_snapshots[-1][0].isoformat() if combineoi_snapshots else None,
        "reg1_loaded": bool(reg1_snapshot),
    }

    mandatory_complete = (
        len(mtf_snapshots) >= 2
        and len(cvar_snapshots) >= 1
        and len(combineoi_snapshots) >= 1
        and bool(reg1_snapshot)
    )
    data_quality["mandatory_long_feeds_complete"] = mandatory_complete

    mtf_now = mtf_snapshots[-1][1] if mtf_snapshots else {}
    mtf_old = mtf_snapshots[0][1] if len(mtf_snapshots) >= 2 else {}

    cvar_now = cvar_snapshots[-1][1] if cvar_snapshots else {}
    cvar_prev = cvar_snapshots[-2][1] if len(cvar_snapshots) >= 2 else cvar_now

    coi_now = combineoi_snapshots[-1][1] if combineoi_snapshots else {}
    coi_prev = combineoi_snapshots[-2][1] if len(combineoi_snapshots) >= 2 else {}
    udiff = fo_udiff_map or {}
    bb_sells = bulk_block_net_sells or {}

    clean_longs: List[Dict[str, Any]] = []
    mtf_traps: List[Dict[str, Any]] = []
    margin_shocks: List[Dict[str, Any]] = []

    advancers = 0
    decliners = 0
    above_sma50_count = 0
    liquid_universe_count = 0

    for sym, cur in latest_bhav.items():
        latest_turn_cr = (cur["close"] * cur["volume"]) / 1e7
        if latest_turn_cr < 12.0:
            continue

        sym_bars = [day_map[sym] for _, day_map in bhav_ladder if sym in day_map]
        if len(sym_bars) < 5:
            continue
        tech = compute_technicals(sym_bars, ladder_dates=ladder_dates)
        if tech["median_20d_turnover_cr"] < 15.0:
            continue

        liquid_universe_count += 1
        if tech["day_return_pct"] > 0:
            advancers += 1
        elif tech["day_return_pct"] < 0:
            decliners += 1
        if tech["sma50"] is not None and tech["close"] > tech["sma50"]:
            above_sma50_count += 1

        # MTF status (fail-closed: missing != flat zero!)
        in_mtf_now = sym in mtf_now
        in_mtf_old = sym in mtf_old
        if in_mtf_now:
            mtf_status = "ELIGIBLE_PRESENT"
            m_cur = mtf_now[sym]
            m_prior = mtf_old.get(sym, {"mtf_shares": m_cur["mtf_shares"], "mtf_cr": m_cur["mtf_cr"]})
        elif in_mtf_old and mtf_old[sym]["mtf_shares"] > 0:
            mtf_status = "DISAPPEARED_HALT_OR_RENAME"
            m_cur = {"mtf_shares": 0.0, "mtf_cr": 0.0}
            m_prior = mtf_old[sym]
        else:
            mtf_status = "NOT_IN_MTF_REPORT"
            m_cur = {"mtf_shares": 0.0, "mtf_cr": 0.0}
            m_prior = {"mtf_shares": 0.0, "mtf_cr": 0.0}

        mtf_delta_shares = m_cur["mtf_shares"] - m_prior["mtf_shares"]
        mtf_delta_pct = (
            ((mtf_delta_shares / m_prior["mtf_shares"]) * 100.0)
            if (mtf_status == "ELIGIBLE_PRESENT" and m_prior["mtf_shares"] > 0)
            else 0.0
        )
        mtf_exit_days = (
            m_cur["mtf_shares"] / tech["avg_10d_deliv_qty"] if tech["avg_10d_deliv_qty"] > 0 else 0.0
        )

        # C_VAR1 status (fail-closed)
        cv_cur = cvar_now.get(sym)
        cv_old = cvar_prev.get(sym, cv_cur) if cv_cur else None
        margin_known = cv_cur is not None
        adhoc_jump_pp = (cv_cur["adhoc_margin_pct"] - cv_old["adhoc_margin_pct"]) if (cv_cur and cv_old) else 0.0
        total_margin_jump_pp = (cv_cur["total_margin_pct"] - cv_old["total_margin_pct"]) if (cv_cur and cv_old) else 0.0

        # F&O combineoi + UDiFF status
        fo_cur = coi_now.get(sym)
        fo_old = coi_prev.get(sym)
        ud_cur = udiff.get(sym)
        is_fno = (fo_cur is not None) or (ud_cur is not None)
        futeq_oi_chg_pct = 0.0
        fresh_ban_exit = False
        in_ban_next = False
        mwpl_pct = 0.0
        if fo_cur:
            in_ban_next = bool(fo_cur["in_ban_next_day"])
            mwpl_pct = float(fo_cur["mwpl_pct"])
            if fo_old and fo_old["futeq_oi"] > 0:
                futeq_oi_chg_pct = ((fo_cur["futeq_oi"] - fo_old["futeq_oi"]) / fo_old["futeq_oi"]) * 100.0
                fresh_ban_exit = bool(fo_old["in_ban_next_day"] and not fo_cur["in_ban_next_day"])
        stf_oi_chg_pct = ud_cur["stf_oi_change_pct"] if ud_cur is not None else futeq_oi_chg_pct

        reg_info = reg1_snapshot.get(sym)
        reg1_known = reg_info is not None
        hard_flags = reg_info["hard_flags"] if reg_info else ["REG1_MISSING"]
        soft_flags = reg_info.get("soft_flags", []) if reg_info else []
        net_bb_sell_cr = bb_sells.get(sym, 0.0)

        # Trend stack check (adapts cleanly to short unit-test ladders < 50 bars while enforcing full SMA stack on >= 50/100 bars!)
        sma_stack_ok = (
            tech["close"] > tech["ema20"]
            and (tech["sma50"] is None or (tech["close"] > tech["sma50"] and tech["ema20"] >= tech["sma50"] * 0.995))
            and (tech["sma100"] is None or tech["close"] > tech["sma100"])
        )

        # Regime 1: Clean Unleveraged Cash Long (Fail-closed, blow-off & dead-cat protected!)
        if (
            mandatory_complete
            and reg1_known
            and not hard_flags
            and margin_known
            and cv_cur is not None
            and cv_cur["total_margin_pct"] <= 35.0
            and not in_ban_next
            and not tech["delivery_missing"]
            and not tech["unverified_price_gap"]
            and mtf_status == "ELIGIBLE_PRESENT"
            and sma_stack_ok
            and tech["deliv_mult_10d"] >= 1.45
            and tech["latest_deliv_cr"] >= 10.0
            and 0.35 <= tech["day_return_pct"] <= 8.0
            and tech["clv"] >= 0.50
            and 45.0 <= tech["rsi14"] <= 76.0
            and mtf_delta_shares <= max(0.0, 0.05 * float(tech["latest_deliv_qty"] or 0.0))
            and net_bb_sell_cr < 15.0
            and (not is_fno or max(stf_oi_chg_pct, futeq_oi_chg_pct) >= -1.0)
        ):
            # Log/capped scoring so a 10x illiquid delivery spike or blow-off cannot dominate!
            capped_deliv_pts = 22.0 * min(math.log2(max(1.0, tech["deliv_mult_10d"])), 2.2)
            deliv_value_pts = 6.0 * min(math.log10(max(1.0, tech["latest_deliv_cr"])), 2.5)
            oi_pts = min(max(stf_oi_chg_pct, futeq_oi_chg_pct), 12.0) * 1.8 if is_fno else 0.0
            mtf_unload_pts = min(max(0.0, -mtf_delta_pct), 25.0) * 0.6
            clv_pts = (tech["clv"] - 0.5) * 18.0
            soft_penalty = 8.0 * len(soft_flags) + (6.0 if tech["rsi14"] > 72.0 else 0.0)

            score_long = capped_deliv_pts + deliv_value_pts + oi_pts + mtf_unload_pts + clv_pts - soft_penalty
            clean_longs.append(
                {
                    "symbol": sym,
                    "score": round(score_long, 2),
                    "is_fno_stock": is_fno,
                    "close": tech["close"],
                    "prior_month_close": tech["prior_month_close"],
                    "day_return_pct": tech["day_return_pct"],
                    "return_20d_pct": tech["return_20d_pct"],
                    "clv": tech["clv"],
                    "rsi14": tech["rsi14"],
                    "atr14": tech["atr14"],
                    "ema20": tech["ema20"],
                    "sma50": tech["sma50"],
                    "sma100": tech["sma100"],
                    "window_high": tech["window_high"],
                    "deliv_mult_10d": tech["deliv_mult_10d"],
                    "latest_deliv_cr": tech["latest_deliv_cr"],
                    "median_20d_turnover_cr": tech["median_20d_turnover_cr"],
                    "mtf_status": mtf_status,
                    "mtf_cr": m_cur["mtf_cr"],
                    "mtf_5d_delta_shares": round(mtf_delta_shares, 0),
                    "mtf_5d_delta_pct": round(mtf_delta_pct, 2),
                    "mtf_exit_days": round(mtf_exit_days, 2),
                    "futeq_oi_change_pct": round(futeq_oi_chg_pct, 2),
                    "stf_oi_change_pct": round(stf_oi_chg_pct, 2),
                    "adhoc_margin_pct": cv_cur["adhoc_margin_pct"],
                    "total_margin_pct": cv_cur["total_margin_pct"],
                    "soft_flags": soft_flags,
                    "net_bulk_block_sell_cr": net_bb_sell_cr,
                    "flag_box": [tech["flag_low"], tech["flag_high"]],
                }
            )

        # Regime 2: MTF Leverage + F&O Ban / Crowding Trap Alert (`KAYNES` archetype)
        if m_cur["mtf_cr"] >= 100.0 and mtf_exit_days >= 3.5 and is_fno and (fresh_ban_exit or mwpl_pct >= 80.0):
            exec_route = "FNO_BLOCKED_IN_BAN_INTRADAY_MIS_ONLY" if in_ban_next else "FNO_PUT_OR_FUT_SHORT_ELIGIBLE"
            score_trap = (
                mtf_exit_days * 12.0
                + (30.0 if fresh_ban_exit else 0.0)
                + max(0.0, mwpl_pct - 70.0) * 0.8
                + (12.0 if tech["close"] < tech["ema20"] else 0.0)
                - (10.0 if in_ban_next else 0.0)  # penalize banned names where new F&O positions are blocked!
            )
            mtf_traps.append(
                {
                    "symbol": sym,
                    "score": round(score_trap, 2),
                    "execution_route": exec_route,
                    "close": tech["close"],
                    "day_return_pct": tech["day_return_pct"],
                    "mtf_cr": m_cur["mtf_cr"],
                    "mtf_exit_days": round(mtf_exit_days, 2),
                    "mwpl_pct": mwpl_pct,
                    "fresh_ban_exit": fresh_ban_exit,
                    "in_ban_next_day": in_ban_next,
                    "hard_flags": hard_flags,
                }
            )

        # Regime 3: C_VAR1 Margin-Call Shock Alert (`SUPRIYA` archetype)
        if margin_known and cv_cur is not None and cv_old is not None and (adhoc_jump_pp >= 8.0 or total_margin_jump_pp >= 10.0):
            exec_route = (
                "FNO_PUT_OR_FUT_SHORT_ELIGIBLE"
                if (is_fno and not in_ban_next)
                else "CASH_ONLY_MIS_INTRADAY_OR_AVOID_LONG"
            )
            score_shock = total_margin_jump_pp * 3.0 + mtf_exit_days * 5.0 + (m_cur["mtf_cr"] * 0.05)
            margin_shocks.append(
                {
                    "symbol": sym,
                    "score": round(score_shock, 2),
                    "execution_route": exec_route,
                    "is_fno_stock": is_fno,
                    "close": tech["close"],
                    "prev_total_margin_pct": round(cv_old["total_margin_pct"], 2),
                    "new_total_margin_pct": round(cv_cur["total_margin_pct"], 2),
                    "adhoc_jump_pp": round(adhoc_jump_pp, 2),
                    "total_margin_jump_pp": round(total_margin_jump_pp, 2),
                    "mtf_cr": m_cur["mtf_cr"],
                    "mtf_exit_days": round(mtf_exit_days, 2),
                }
            )

    clean_longs.sort(key=lambda x: (-x["score"], x["symbol"]))
    mtf_traps.sort(key=lambda x: (-x["score"], x["symbol"]))
    margin_shocks.sort(key=lambda x: (-x["score"], x["symbol"]))

    pct_above_sma50 = round((above_sma50_count / liquid_universe_count) * 100.0, 1) if liquid_universe_count > 0 else 0.0
    ad_ratio = round(advancers / max(1, decliners), 2) if liquid_universe_count > 0 else 0.0

    return {
        "as_of_bhav_date": latest_date.isoformat(),
        "data_quality": data_quality,
        "market_breadth": {
            "liquid_eq_count": liquid_universe_count,
            "advancers": advancers,
            "decliners": decliners,
            "advance_decline_ratio": ad_ratio,
            "pct_above_sma50": pct_above_sma50,
        },
        "mtf_window": data_quality["mtf_window"],
        "cvar_window": [cvar_snapshots[0][0].isoformat(), cvar_snapshots[-1][0].isoformat()] if cvar_snapshots else [],
        "clean_cash_longs": clean_longs[:top_n],
        "mtf_ban_trap_shorts": mtf_traps[:top_n],
        "margin_shock_shorts": margin_shocks[:top_n],
        "_all_clean_cash_longs": clean_longs,
    }


# ----------------------------------------------------------------------
# High-Level Workflows (`best_bet`, `scan`, `stock`, `audit_holdings`)
# ----------------------------------------------------------------------

def _parse_anchor_date(raw_val: Any) -> Optional[dt.date]:
    if not raw_val:
        return None
    return dt.date.fromisoformat(str(raw_val).strip()[:10])


def run_market_scan(params: Dict[str, Any]) -> Dict[str, Any]:
    cache_dir = Path(params.get("cache_dir") or DEFAULT_CACHE_DIR)
    anchor = _parse_anchor_date(params.get("anchor_date"))
    top_n = int(params.get("top_n") or 8)
    # Default 65 sessions so SMA(50), RSI(14), ATR(14), and EMA(20) are genuinely warmed up!
    sessions = max(25, int(params.get("sessions") or 65))

    bhav_ladder = fetch_bhav_ladder(sessions=sessions, anchor_date=anchor, cache_dir=cache_dir)
    latest_dt = bhav_ladder[-1][0] if bhav_ladder else anchor
    aux = _fetch_auxiliary_feeds_parallel(latest_dt, cache_dir=cache_dir, include_udiff=True)
    bb_sells = fetch_bulk_block_net_sells(latest_dt, cache_dir=cache_dir)

    reg1_map = aux["reg1"][-1][1] if aux.get("reg1") else {}
    udiff_map = aux["fo_udiff"][-1][1] if aux.get("fo_udiff") else {}
    res = score_cross_sectional_setups(
        bhav_ladder=bhav_ladder,
        mtf_snapshots=aux.get("mtf", []),
        cvar_snapshots=aux.get("cvar", []),
        combineoi_snapshots=aux.get("combineoi", []),
        reg1_snapshot=reg1_map,
        fo_udiff_map=udiff_map,
        bulk_block_net_sells=bb_sells,
        top_n=top_n,
    )
    res.pop("_all_clean_cash_longs", None)
    if aux.get("ind_close"):
        ind_map = aux["ind_close"][-1][1]
        res["index_snapshot"] = {
            k: ind_map[k] for k in ("NIFTY 50", "NIFTY NEXT 50", "NIFTY 500", "INDIA VIX") if k in ind_map
        }
    return res


def run_best_bet(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Deterministic End-to-End "Single Cleanest Stock to Bet On" Pipeline (`best_bet`):
      1. Freezes 110+ trading sessions of split-adjusted cash history + all clearing,
         surveillance, 52W-high, F&O UDiFF option-wall, bulk/block, and index feeds.
      2. Fails closed (`NO_CLEAN_BET: DATA_INCOMPLETE` or `WEAK_MARKET_BREADTH`) when
         clearing data is incomplete or systemic breadth collapses (`% > SMA50 < 22%`).
      3. Vets up to 15 eligible `clean_cash_longs` finalists against NSE's live
         `/api/event-calendar` + `/api/corporate-announcements` (`voiceSummary`),
         auto-injects exact `CM_52_wk_High_low` 52W highs + UDiFF `CE`/`PE` option walls
         + NSE 6-slab ticks, and builds conservative two-tranche `plan_cnc_trade` plans.
      4. Enforces mandatory `rr_gate_passed` (`net_rr_worst_limit >= min_net_rr`) and
         selects the deterministic #1 setup (`ACTIONABLE_AT_PULLBACK_ZONE` vs
         `REST_PULLBACK_LIMIT`) alongside `runners_up` and a full `rejection_ledger`.
    """
    cache_dir = Path(params.get("cache_dir") or DEFAULT_CACHE_DIR)
    anchor = _parse_anchor_date(params.get("anchor_date"))
    sessions = max(65, int(params.get("sessions") or 110))
    capital_inr = params.get("capital_inr")
    portfolio_value_inr = params.get("portfolio_value_inr")
    allocation_pct = params.get("allocation_pct")
    min_net_rr = float(params.get("min_net_rr") if params.get("min_net_rr") is not None else 2.2)
    min_breadth_pct_sma50 = float(params.get("min_breadth_pct_sma50") if params.get("min_breadth_pct_sma50") is not None else 22.0)

    bhav_ladder = fetch_bhav_ladder(sessions=sessions, anchor_date=anchor, cache_dir=cache_dir)
    if not bhav_ladder:
        return {
            "verdict": "NO_CLEAN_BET",
            "reason_code": "BHAVCOPY_UNAVAILABLE",
            "best_bet": None,
            "runners_up": [],
            "rejection_ledger": [],
        }

    latest_dt = bhav_ladder[-1][0]
    aux = _fetch_auxiliary_feeds_parallel(latest_dt, cache_dir=cache_dir, include_udiff=True)
    bb_sells = fetch_bulk_block_net_sells(latest_dt, cache_dir=cache_dir)
    ev_cal = fetch_upcoming_event_calendar(days_ahead=5)

    reg1_map = aux["reg1"][-1][1] if aux.get("reg1") else {}
    udiff_map = aux["fo_udiff"][-1][1] if aux.get("fo_udiff") else {}
    hi52_map = aux["high52w"][-1][1] if aux.get("high52w") else {}
    ind_map = aux["ind_close"][-1][1] if aux.get("ind_close") else {}

    scored = score_cross_sectional_setups(
        bhav_ladder=bhav_ladder,
        mtf_snapshots=aux.get("mtf", []),
        cvar_snapshots=aux.get("cvar", []),
        combineoi_snapshots=aux.get("combineoi", []),
        reg1_snapshot=reg1_map,
        fo_udiff_map=udiff_map,
        bulk_block_net_sells=bb_sells,
        top_n=15,
    )

    dq = scored["data_quality"]
    breadth = scored["market_breadth"]
    idx_snap = {k: ind_map[k] for k in ("NIFTY 50", "NIFTY NEXT 50", "NIFTY 500") if k in ind_map}

    if not dq["mandatory_long_feeds_complete"]:
        return {
            "as_of_bhav_date": scored["as_of_bhav_date"],
            "verdict": "NO_CLEAN_BET",
            "reason_code": "DATA_INCOMPLETE",
            "data_quality": dq,
            "market_breadth": breadth,
            "index_snapshot": idx_snap,
            "best_bet": None,
            "runners_up": [],
            "rejection_ledger": [],
        }

    if breadth["liquid_eq_count"] >= 50 and breadth["pct_above_sma50"] < min_breadth_pct_sma50:
        return {
            "as_of_bhav_date": scored["as_of_bhav_date"],
            "verdict": "NO_CLEAN_BET",
            "reason_code": f"WEAK_MARKET_BREADTH ({breadth['pct_above_sma50']}% > SMA50 < {min_breadth_pct_sma50}%)",
            "data_quality": dq,
            "market_breadth": breadth,
            "index_snapshot": idx_snap,
            "best_bet": None,
            "runners_up": [],
            "bearish_watch_mtf_traps": scored["mtf_ban_trap_shorts"][:3],
            "bearish_watch_margin_shocks": scored["margin_shock_shorts"][:3],
            "rejection_ledger": [],
        }

    finalists = scored["_all_clean_cash_longs"][:15]
    vetted_candidates: List[Dict[str, Any]] = []
    rejection_ledger: List[Dict[str, Any]] = []

    # Fetch primary corporate announcements concurrently across all finalists
    ann_by_sym: Dict[str, Dict[str, Any]] = {}
    if finalists:
        with ThreadPoolExecutor(max_workers=min(6, len(finalists))) as pool:
            futs = {pool.submit(fetch_corporate_announcements, c["symbol"], 6): c["symbol"] for c in finalists}
            for fut in as_completed(futs):
                s = futs[fut]
                try:
                    ann_by_sym[s] = fut.result()
                except Exception:
                    ann_by_sym[s] = {"status": "unavailable", "items": [], "adverse_flags": [], "binary_flags": []}

    for cand in finalists:
        sym = cand["symbol"]
        ann = ann_by_sym.get(sym, {"status": "unavailable", "items": [], "adverse_flags": [], "binary_flags": []})
        cal_events = ev_cal.get("by_symbol", {}).get(sym, [])
        binary_cal = [e for e in cal_events if e.get("is_binary") == "true"]

        if ann.get("adverse_flags"):
            rejection_ledger.append(
                {"symbol": sym, "discovery_score": cand["score"], "rejected_by": f"ADVERSE_FILING: {', '.join(ann['adverse_flags'])}"}
            )
            continue

        upcoming_ev_desc = None
        if binary_cal:
            upcoming_ev_desc = f"{binary_cal[0]['date']} - {binary_cal[0]['purpose']}"
        elif ann.get("binary_flags"):
            upcoming_ev_desc = ann["binary_flags"][0]

        hi52 = hi52_map.get(sym, {}).get("high_52w") or cand["window_high"]
        ud = udiff_map.get(sym, {})
        cw = ud.get("call_wall") or {}
        pw = ud.get("put_wall") or {}
        tick = planner.infer_equity_tick(cand["prior_month_close"])

        plan = planner.plan_cnc_trade(
            {
                "symbol": sym,
                "is_fno_stock": cand["is_fno_stock"],
                "spot": cand["close"],
                "prior_month_close": cand["prior_month_close"],
                "tick_size": tick,
                "ema20": cand["ema20"],
                "sma50": cand["sma50"],
                "sma100": cand["sma100"],
                "rsi14": cand["rsi14"],
                "atr14": cand["atr14"],
                "high_52w": max(hi52, cand["close"]),
                "flag_low": cand["flag_box"][0],
                "flag_high": cand["flag_box"][1],
                "deliv_mult_10d": cand["deliv_mult_10d"],
                "mtf_status": cand["mtf_status"],
                "mtf_5d_delta_shares": cand["mtf_5d_delta_shares"],
                "mtf_exit_days": cand["mtf_exit_days"],
                "fut_oi_change_pct": max(cand["stf_oi_change_pct"], cand["futeq_oi_change_pct"]),
                "adhoc_margin_pct": cand["adhoc_margin_pct"],
                "total_margin_pct": cand["total_margin_pct"],
                "hard_surveillance_flags": [],
                "soft_surveillance_flags": cand["soft_flags"],
                "in_fno_ban": False,
                "upcoming_binary_event": upcoming_ev_desc,
                "net_bulk_block_sell_cr": cand["net_bulk_block_sell_cr"],
                "call_wall_strike": cw.get("strike"),
                "call_wall_oi": cw.get("oi"),
                "call_wall_ltp": cw.get("close_ltp"),
                "put_wall_strike": pw.get("strike"),
                "put_wall_oi": pw.get("oi"),
                "capital_inr": capital_inr,
                "portfolio_value_inr": portfolio_value_inr,
                "allocation_pct": allocation_pct,
                "min_net_rr": min_net_rr,
            }
        )

        if not plan["rr_gate_passed"] or plan["kite_order_templates"] is None:
            rejection_ledger.append(
                {
                    "symbol": sym,
                    "discovery_score": cand["score"],
                    "rejected_by": plan["entry_gate"],
                    "details": plan["reject_reasons"] or plan["caution_notes"],
                    "worst_limit_net_rr": plan["reward_to_risk"]["pullback_limit_net_rr_worst_limit"],
                }
            )
            continue

        # Composite Conviction Score: Microstructure (0..55) + Relative Strength (0..20) + Conservative Net-R:R (0..25)
        micro_pts = min(55.0, cand["score"] * 0.72)
        rs_pts = min(20.0, max(0.0, cand["return_20d_pct"]) * 0.8 + cand["clv"] * 6.0)
        rr_worst = plan["reward_to_risk"]["pullback_limit_net_rr_worst_limit"]
        rr_pts = min(25.0, rr_worst * 5.5)
        ann_penalty = 5.0 if ann.get("status") != "ok" else 0.0
        composite_score = round(micro_pts + rs_pts + rr_pts - ann_penalty, 2)

        readiness = (
            "ACTIONABLE_AT_PULLBACK_ZONE"
            if plan["entry_gate"] == "ACTIONABLE_AT_PULLBACK_ZONE"
            else "CONDITIONAL_REST_PULLBACK_LIMIT"
        )

        vetted_candidates.append(
            {
                "symbol": sym,
                "composite_conviction_score": composite_score,
                "execution_readiness": readiness,
                "discovery_metrics": cand,
                "announcements_status": ann.get("status"),
                "latest_announcements": ann.get("items", [])[:3],
                "cnc_trade_plan": plan,
            }
        )

    vetted_candidates.sort(key=lambda x: (-x["composite_conviction_score"], x["symbol"]))

    if not vetted_candidates:
        return {
            "as_of_bhav_date": scored["as_of_bhav_date"],
            "verdict": "NO_CLEAN_BET",
            "reason_code": "NO_CANDIDATE_PASSED_FULL_VETTING_AND_NET_RR",
            "data_quality": dq,
            "market_breadth": breadth,
            "index_snapshot": idx_snap,
            "best_bet": None,
            "runners_up": [],
            "bearish_watch_mtf_traps": scored["mtf_ban_trap_shorts"][:3],
            "bearish_watch_margin_shocks": scored["margin_shock_shorts"][:3],
            "rejection_ledger": rejection_ledger,
        }

    winner = vetted_candidates[0]
    return {
        "as_of_bhav_date": scored["as_of_bhav_date"],
        "verdict": "CLEAN_BET_FOUND",
        "winner_symbol": winner["symbol"],
        "winner_execution_readiness": winner["execution_readiness"],
        "data_quality": dq,
        "market_breadth": breadth,
        "index_snapshot": idx_snap,
        "best_bet": winner,
        "runners_up": vetted_candidates[1:4],
        "bearish_watch_mtf_traps": scored["mtf_ban_trap_shorts"][:3],
        "bearish_watch_margin_shocks": scored["margin_shock_shorts"][:3],
        "rejection_ledger": rejection_ledger,
    }


def run_single_stock_dossier(params: Dict[str, Any]) -> Dict[str, Any]:
    symbol = str(params["symbol"]).strip().upper()
    cache_dir = Path(params.get("cache_dir") or DEFAULT_CACHE_DIR)
    anchor = _parse_anchor_date(params.get("anchor_date"))
    sessions = max(65, int(params.get("sessions") or 110))

    # Filter symbols at parse time ONLY when cache already exists or single-stock fast path is requested
    sym_filter = {symbol} if bool(params.get("slim_memory", True)) else None
    bhav_ladder = fetch_bhav_ladder(
        sessions=sessions,
        anchor_date=anchor,
        cache_dir=cache_dir,
        symbols_filter=sym_filter,
    )
    ladder_dates = [d.isoformat() for d, _ in bhav_ladder]
    sym_bars = [day_map[symbol] for _, day_map in bhav_ladder if symbol in day_map]
    if not sym_bars:
        raise ValueError(f"Symbol '{symbol}' not found in recent EQ bhavcopy history.")

    latest_dt = bhav_ladder[-1][0]
    tech = compute_technicals(sym_bars, flag_window=int(params.get("flag_window") or 3), ladder_dates=ladder_dates)
    aux = _fetch_auxiliary_feeds_parallel(
        latest_dt,
        cache_dir=cache_dir,
        include_udiff=True,
        symbols_filter={symbol},
    )
    bb_sells = fetch_bulk_block_net_sells(latest_dt, cache_dir=cache_dir)
    ev_cal = fetch_upcoming_event_calendar(days_ahead=5) if params.get("include_announcements", True) else {"status": "skipped", "by_symbol": {}}
    ann_info = fetch_corporate_announcements(symbol, limit=8) if params.get("include_announcements", True) else {"status": "skipped", "items": [], "adverse_flags": [], "binary_flags": []}

    mtf_snaps = aux.get("mtf", [])
    cvar_snaps = aux.get("cvar", [])
    coi_snaps = aux.get("combineoi", [])
    reg1_snaps = aux.get("reg1", [])
    hi52_snaps = aux.get("high52w", [])
    udiff_snaps = aux.get("fo_udiff", [])

    mtf_now_map = mtf_snaps[-1][1] if mtf_snaps else {}
    mtf_old_map = mtf_snaps[0][1] if len(mtf_snaps) >= 2 else {}
    if symbol in mtf_now_map:
        mtf_status = "ELIGIBLE_PRESENT"
        m_cur = mtf_now_map[symbol]
        m_old = mtf_old_map.get(symbol, m_cur)
    elif symbol in mtf_old_map and mtf_old_map[symbol]["mtf_shares"] > 0:
        mtf_status = "DISAPPEARED_HALT_OR_RENAME"
        m_cur = {"mtf_shares": 0.0, "mtf_cr": 0.0}
        m_old = mtf_old_map[symbol]
    else:
        mtf_status = "NOT_IN_MTF_REPORT"
        m_cur = {"mtf_shares": 0.0, "mtf_cr": 0.0}
        m_old = {"mtf_shares": 0.0, "mtf_cr": 0.0}

    mtf_delta_shares = m_cur["mtf_shares"] - m_old["mtf_shares"]
    mtf_exit_days = m_cur["mtf_shares"] / tech["avg_10d_deliv_qty"] if tech["avg_10d_deliv_qty"] > 0 else 0.0

    cv_cur = cvar_snaps[-1][1].get(symbol) if cvar_snaps else None
    cv_old = cvar_snaps[-2][1].get(symbol, cv_cur) if (len(cvar_snaps) >= 2 and cv_cur) else cv_cur
    margin_known = cv_cur is not None

    fo_cur = coi_snaps[-1][1].get(symbol) if coi_snaps else None
    fo_old = coi_snaps[-2][1].get(symbol) if len(coi_snaps) >= 2 else None
    futeq_oi_chg_pct = 0.0
    if fo_cur and fo_old and fo_old["futeq_oi"] > 0:
        futeq_oi_chg_pct = ((fo_cur["futeq_oi"] - fo_old["futeq_oi"]) / fo_old["futeq_oi"]) * 100.0

    ud_cur = udiff_snaps[-1][1].get(symbol) if udiff_snaps else None
    hi52_cur = hi52_snaps[-1][1].get(symbol) if hi52_snaps else None
    reg_info = reg1_snaps[-1][1].get(symbol) if reg1_snaps else None
    reg1_known = reg_info is not None

    cal_events = ev_cal.get("by_symbol", {}).get(symbol, [])
    binary_cal = [e for e in cal_events if e.get("is_binary") == "true"]
    upcoming_binary = f"{binary_cal[0]['date']} - {binary_cal[0]['purpose']}" if binary_cal else (ann_info["binary_flags"][0] if ann_info.get("binary_flags") else None)

    true_52w_high = float(params["high_52w"]) if params.get("high_52w") is not None else (hi52_cur["high_52w"] if hi52_cur else tech["window_high"])
    cw_auto = (ud_cur or {}).get("call_wall") or {}
    pw_auto = (ud_cur or {}).get("put_wall") or {}

    dossier: Dict[str, Any] = {
        "symbol": symbol,
        "as_of_bhav_date": latest_dt.isoformat(),
        "adjusted_52w": hi52_cur or {"high_52w": tech["window_high"], "low_52w": tech["window_low"], "source": "window_fallback"},
        "technicals": tech,
        "mtf_leverage": {
            "status": mtf_status,
            "window_dates": [mtf_snaps[0][0].isoformat(), mtf_snaps[-1][0].isoformat()] if mtf_snaps else [],
            "current_mtf_shares": m_cur["mtf_shares"],
            "current_mtf_cr": m_cur["mtf_cr"],
            "mtf_5d_delta_shares": round(mtf_delta_shares, 0),
            "mtf_exit_days": round(mtf_exit_days, 2),
        },
        "clearing_margin_cvar1": {
            "as_of_date": cvar_snaps[-1][0].isoformat() if cvar_snaps else None,
            "margin_known": margin_known,
            "current": cv_cur,
            "adhoc_jump_pp": round(cv_cur["adhoc_margin_pct"] - cv_old["adhoc_margin_pct"], 2) if (cv_cur and cv_old) else None,
            "total_margin_jump_pp": round(cv_cur["total_margin_pct"] - cv_old["total_margin_pct"], 2) if (cv_cur and cv_old) else None,
        },
        "fno_derivatives": {
            "is_fno_stock": (fo_cur is not None) or (ud_cur is not None),
            "combineoi": fo_cur,
            "futeq_oi_change_pct": round(futeq_oi_chg_pct, 2),
            "udiff_fo": ud_cur,
        },
        "surveillance_reg1": reg_info if reg_info is not None else {"reg1_known": False, "hard_flags": [], "soft_flags": []},
        "bulk_block_net_sell_cr": bb_sells.get(symbol, 0.0),
        "upcoming_calendar_events": cal_events,
        "announcements_status": ann_info.get("status"),
        "recent_announcements": ann_info.get("items", []),
    }

    if params.get("build_cnc_plan", True):
        tick = float(params["tick_size"]) if params.get("tick_size") is not None else planner.infer_equity_tick(tech["prior_month_close"])
        stf_chg = ud_cur["stf_oi_change_pct"] if ud_cur is not None else futeq_oi_chg_pct
        plan_inputs = {
            "symbol": symbol,
            "position_side": params.get("position_side", "LONG"),
            "is_fno_stock": (fo_cur is not None) or (ud_cur is not None),
            "spot": float(params.get("live_spot") or tech["close"]),
            "prior_month_close": tech["prior_month_close"],
            "tick_size": tick,
            "ema20": tech["ema20"],
            "sma50": tech["sma50"],
            "sma100": tech["sma100"],
            "rsi14": tech["rsi14"],
            "atr14": tech["atr14"],
            "high_52w": true_52w_high,
            "flag_high": tech["flag_high"],
            "flag_low": tech["flag_low"],
            "margin_known": margin_known,
            "reg1_known": reg1_known,
            "mtf_status": mtf_status,
            "deliv_mult_10d": tech["deliv_mult_10d"],
            "mtf_5d_delta_shares": mtf_delta_shares,
            "mtf_exit_days": mtf_exit_days,
            "fut_oi_change_pct": max(stf_chg, futeq_oi_chg_pct),
            "adhoc_margin_pct": cv_cur["adhoc_margin_pct"] if cv_cur else 0.0,
            "total_margin_pct": cv_cur["total_margin_pct"] if cv_cur else 0.0,
            "hard_surveillance_flags": (reg_info["hard_flags"] if reg_info else []) + list(ann_info.get("adverse_flags") or []),
            "soft_surveillance_flags": reg_info.get("soft_flags", []) if reg_info else [],
            "in_fno_ban": bool(fo_cur["in_ban_next_day"]) if fo_cur else False,
            "upcoming_binary_event": upcoming_binary if params.get("block_on_binary_event", True) else None,
            "net_bulk_block_sell_cr": bb_sells.get(symbol, 0.0),
            "call_wall_strike": params.get("call_wall_strike") if params.get("call_wall_strike") is not None else cw_auto.get("strike"),
            "call_wall_oi": params.get("call_wall_oi") if params.get("call_wall_oi") is not None else cw_auto.get("oi"),
            "call_wall_ltp": params.get("call_wall_ltp") if params.get("call_wall_ltp") is not None else cw_auto.get("close_ltp"),
            "put_wall_strike": params.get("put_wall_strike") if params.get("put_wall_strike") is not None else pw_auto.get("strike"),
            "put_wall_oi": params.get("put_wall_oi") if params.get("put_wall_oi") is not None else pw_auto.get("oi"),
            "capital_inr": params.get("capital_inr"),
            "max_risk_inr": params.get("max_risk_inr"),
            "portfolio_value_inr": params.get("portfolio_value_inr"),
            "allocation_pct": params.get("allocation_pct"),
            "target_price": params.get("target_price"),
            "min_net_rr": params.get("min_net_rr"),
        }
        dossier["cnc_trade_plan"] = planner.plan_cnc_trade(plan_inputs)

    return dossier


def run_audit_holdings(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Audits portfolio holdings against `C_VAR1` (including `EQ`, `BE`, and `BZ` 100%-margin
    rows!), `REG1_IND` hard/soft flags, `mrg_trading` crowding, `combineoi` F&O ban status,
    unknown/unmatched ISIN/symbol rows, and unrealized tax-loss harvesting candidates.
    """
    cache_dir = Path(params.get("cache_dir") or DEFAULT_CACHE_DIR)
    anchor = _parse_anchor_date(params.get("anchor_date"))
    raw_holdings = params.get("holdings") or []

    aux = _fetch_auxiliary_feeds_parallel(anchor, cache_dir=cache_dir, include_udiff=False)
    cvar_snaps = aux.get("cvar", [])
    reg1_snaps = aux.get("reg1", [])
    mtf_snaps = aux.get("mtf", [])
    coi_snaps = aux.get("combineoi", [])

    cv_cur_map = cvar_snaps[-1][1] if cvar_snaps else {}
    cv_old_map = cvar_snaps[-2][1] if len(cvar_snaps) >= 2 else cv_cur_map
    reg_map = reg1_snaps[-1][1] if reg1_snaps else {}
    mtf_map = mtf_snaps[-1][1] if mtf_snaps else {}
    coi_map = coi_snaps[-1][1] if coi_snaps else {}

    flagged_governance: List[Dict[str, Any]] = []
    high_margin_100pct: List[Dict[str, Any]] = []
    margin_hikes: List[Dict[str, Any]] = []
    unmatched_symbols: List[str] = []
    tax_loss_candidates: List[Dict[str, Any]] = []
    clean_count = 0

    for item in raw_holdings:
        if isinstance(item, str):
            sym = item.strip().upper()
            pnl_inr = 0.0
            val_inr = 0.0
        else:
            sym = str(item.get("symbol") or item.get("tradingsymbol") or "").strip().upper()
            pnl_inr = _safe_float(item.get("pnl_inr") if "pnl_inr" in item else item.get("pnl"))
            val_inr = _safe_float(item.get("value_inr"))
        if not sym:
            continue

        reg = reg_map.get(sym)
        cv = cv_cur_map.get(sym)
        cv_prev = cv_old_map.get(sym, cv) if cv else None
        mtf = mtf_map.get(sym, {"mtf_cr": 0.0})
        fo = coi_map.get(sym)

        if reg is None and cv is None:
            unmatched_symbols.append(sym)
        elif reg and reg["hard_flags"]:
            flagged_governance.append(
                {"symbol": sym, "series": reg["series"], "hard_flags": reg["hard_flags"], "pnl_inr": pnl_inr}
            )
        else:
            clean_count += 1

        if cv is not None:
            jump_pp = (cv["total_margin_pct"] - cv_prev["total_margin_pct"]) if cv_prev else 0.0
            if cv["total_margin_pct"] >= 99.0:
                high_margin_100pct.append(
                    {
                        "symbol": sym,
                        "series": cv.get("series", "EQ"),
                        "total_margin_pct": cv["total_margin_pct"],
                        "adhoc_margin_pct": cv["adhoc_margin_pct"],
                        "note": "Zero pledge collateral value (100% VaR+AdHoc margin).",
                    }
                )
            elif jump_pp >= 8.0:
                margin_hikes.append(
                    {
                        "symbol": sym,
                        "prev_margin_pct": cv_prev["total_margin_pct"] if cv_prev else None,
                        "new_margin_pct": cv["total_margin_pct"],
                        "jump_pp": round(jump_pp, 2),
                        "mtf_cr": mtf["mtf_cr"],
                    }
                )

        if pnl_inr <= -5000.0:
            tax_loss_candidates.append(
                {
                    "symbol": sym,
                    "unrealized_loss_inr": round(pnl_inr, 2),
                    "value_inr": round(val_inr, 2),
                    "in_fno_ban": bool(fo["in_ban_next_day"]) if fo else False,
                }
            )

    tax_loss_candidates.sort(key=lambda x: x["unrealized_loss_inr"])
    return {
        "audited_count": len(raw_holdings),
        "verified_clean_governance_count": clean_count,
        "unmatched_or_etf_symbols": unmatched_symbols,
        "hard_surveillance_alerts": flagged_governance,
        "hundred_pct_margin_holdings": high_margin_100pct,
        "overnight_margin_hikes": margin_hikes,
        "tax_loss_harvest_candidates": tax_loss_candidates,
    }


def dispatch_cli(payload: Dict[str, Any]) -> Dict[str, Any]:
    mode = str(payload.get("mode", "best_bet")).strip().lower()
    params = payload.get("params", payload)
    if mode in ("best_bet", "cleanest", "top_pick"):
        return run_best_bet(params)
    if mode == "scan":
        return run_market_scan(params)
    if mode in ("stock", "dossier"):
        return run_single_stock_dossier(params)
    if mode in ("audit_holdings", "holdings"):
        return run_audit_holdings(params)
    raise ValueError(f"Unknown mode '{mode}'. Expected 'best_bet', 'scan', 'stock', or 'audit_holdings'.")


def main() -> None:
    raw = sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read()
    if not raw or not raw.strip():
        print("Usage: '{\"mode\":\"best_bet\",\"params\":{\"capital_inr\":150000}}' | python nse_archive_scanner.py", file=sys.stderr)
        sys.exit(1)
    payload = json.loads(raw)
    result = dispatch_cli(payload)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
