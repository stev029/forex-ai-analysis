"""News agents: macro/calendar, sentiment, intermarket correlation.

Ketiga agent sengaja deterministik (tanpa LLM dan tanpa API key): sumber data
gratis = kalender Faireconomy (JSON), berita via Google News RSS, COT via
API publik CFTC (Socrata), dan korelasi dari provider market yang sudah ada.
Semua kegagalan fetch menghasilkan None/kosong — agent berita tidak boleh
mematikan cascade utama; keputusan tetap di tangan decision_node.
"""
from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd

log = logging.getLogger(__name__)

# Endpoint kalender default saat ini mati (404 sejak 2026) — set NEWS_CALENDAR_URL
# ke feed JSON berformat sama ([{title, currency, impact, date ISO, forecast, previous}]).
CALENDAR_URL = "https://nfs.faireconomy.media/ff-calendar-thisweek.json"
COT_URL = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"
_UA = {"User-Agent": "Mozilla/5.0 (forex-agents news) python-urllib"}

# Suku bunga kebijakan per mata uang (%). Perkiraan akhir 2025 — WAJIB
# diperbarui manual bila bank sentral bergerak; override lewat Settings.policy_rates.
POLICY_RATES: dict[str, float] = {
    "USD": 4.25, "EUR": 2.0, "GBP": 4.0, "JPY": 0.5,
    "AUD": 3.6, "NZD": 2.25, "CAD": 2.25, "CHF": 0.0,
}

# Nama market CFTC per mata uang/kode (untuk COT).
COT_MARKETS: dict[str, list[str]] = {
    "EUR": ["EURO FX"], "JPY": ["JAPANESE YEN"], "GBP": ["BRITISH POUND"],
    "AUD": ["AUSTRALIAN DOLLAR"], "CAD": ["CANADIAN DOLLAR"],
    "CHF": ["SWISS FRANC"], "NZD": ["NEW ZEALAND DOLLAR"], "USD": ["GOLD"],
}

# Aset pembanding untuk korelasi intermarket: simbol -> nama tampilan.
INTERMARKET: dict[str, str] = {"DXY": "DXY", "^TNX": "US10Y", "USOIL": "WTI"}


def currencies_of(symbol: str) -> set[str]:
    s = symbol.strip().upper().replace("/", "").replace(":", "")
    if len(s) == 6 and s.isalpha():
        return {s[:3], s[3:]}
    # XAUUSD/GOLD/BTCUSD/dll: risiko utamanya USD.
    return {"USD"}


def _http_get(url: str, timeout: float = 10.0) -> bytes:
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - URL dari konstanta/config
        return resp.read()


# ---------------------------------------------------------------- macro agent

def parse_policy_rates(raw: str) -> dict[str, float]:
    """'USD:4.25,EUR:2.15' -> dict; entri tidak valid dilewati."""
    out: dict[str, float] = {}
    for part in (raw or "").split(","):
        code, sep, val = part.partition(":")
        if sep and code.strip().isalpha() and val.strip():
            try:
                out[code.strip().upper()] = float(val)
            except ValueError:
                continue
    return out


def policy_differential(symbol: str, rates: dict[str, float] | None = None) -> dict[str, Any]:
    """Selisih suku bunga 2 mata uang simbol: positif = mata uang pertama diunggulkan."""
    rates = {**POLICY_RATES, **(rates or {})}
    s = symbol.strip().upper().replace("/", "")
    if s[:3] in ("XAU", "XAG"):  # logam mulia: bukan pair mata uang, acuannya USD
        base, quote = "USD", None
    elif len(s) == 6 and s.isalpha():
        base, quote = s[:3], s[3:]
    else:
        base, quote = currencies_of(symbol).pop(), None
    rb, rq = rates.get(base), rates.get(quote) if quote else None
    diff = round(rb - rq, 2) if rb is not None and rq is not None else None
    bias = None
    if diff is not None:
        bias = "mendukung mata uang pertama" if diff > 0.25 else (
            "mendukung mata uang kedua" if diff < -0.25 else "netral")
    return {"base": base, "quote": quote, "rate_base": rb, "rate_quote": rq,
            "differential": diff, "bias": bias}


def filter_events(events: list[dict], symbol: str, now: datetime,
                  window_h: float = 24.0, past_h: float = 2.0) -> list[dict]:
    """Rilis berdampak High pada mata uang simbol, dalam jendela [now-past, now+window]."""
    ccy = currencies_of(symbol)
    out: list[dict] = []
    for ev in events or []:
        if str(ev.get("impact", "")).lower() != "high":
            continue
        if str(ev.get("currency", "")).upper() not in ccy:
            continue
        try:
            at = datetime.fromisoformat(str(ev["date"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if now - timedelta(hours=past_h) <= at <= now + timedelta(hours=window_h):
            out.append({**ev, "in_minutes": round((at - now).total_seconds() / 60),
                        "imminent": abs((at - now).total_seconds()) <= 30 * 60})
    return sorted(out, key=lambda e: e["in_minutes"])


def macro_agent(symbol: str, events: list[dict] | None = None, now: datetime | None = None,
                rates: dict[str, float] | None = None, calendar_url: str = "") -> dict[str, Any]:
    """Agent 1: rilis berdampak tinggi + selisih suku bunga. `events=None` = fetch."""
    now = now or datetime.now(timezone.utc)
    errors: list[str] = []
    if events is None:
        try:
            events = json.loads(_http_get(calendar_url or CALENDAR_URL))
        except Exception as exc:  # noqa: BLE001 - kalender best-effort
            errors.append(f"kalender: {exc}")
            events = []
    upcoming = filter_events(events, symbol, now)
    return {
        "differential": policy_differential(symbol, rates),
        "events": upcoming,
        "imminent": [e["title"] for e in upcoming if e.get("imminent")],
        "errors": errors,
    }


# ------------------------------------------------------------ sentiment agent

_POS = ("rally", "rallies", "surge", "gains", "bullish", "higher", "rebound",
        "beats expectations", "strong", "breaks above", "climbs", "soars")
_NEG = ("falls", "fall", "drops", "plunge", "bearish", "sell-off", "sells off",
        "weak", "misses", "fears", "slumps", "declines", "tumbles", "slips")
_RISK_OFF = ("risk-off", "safe haven", "safe-haven", "volatility spikes",
             "geopolitical tensions", "sanctions", "war jitters")
_RISK_ON = ("risk-on", "stocks rally", "equities climb", "risk appetite")


def score_headlines(headlines: list[str]) -> dict[str, Any]:
    text = " ".join(headlines).lower()
    pos = sum(text.count(w) for w in _POS)
    neg = sum(text.count(w) for w in _NEG)
    score = round((pos - neg) / (pos + neg), 3) if pos + neg else 0.0
    label = ("bullish" if score > 0.2 else "bearish" if score < -0.2 else "netral")
    regime = ("risk_off" if any(w in text for w in _RISK_OFF)
              else "risk_on" if any(w in text for w in _RISK_ON) else "netral")
    return {"score": score, "label": label, "risk_regime": regime,
            "headlines": list(headlines)[:8], "pos_hits": pos, "neg_hits": neg}


def parse_headlines(xml_bytes: bytes, limit: int = 10) -> list[str]:
    root = ET.fromstring(xml_bytes)
    return [(it.findtext("title") or "").strip()
            for it in root.iter("item") if (it.findtext("title") or "").strip()][:limit]


def fetch_headlines(symbol: str) -> list[str]:
    q = urllib.parse.quote(f"{symbol.replace('/', '')} forex")
    url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
    return parse_headlines(_http_get(url))


def vix_regime(vix: float | None) -> str | None:
    if vix is None:
        return None
    return "risk_off" if vix >= 30 else "cautious" if vix >= 20 else "risk_on"


def cot_position(symbol: str, rows: list[dict] | None = None) -> dict[str, Any] | None:
    """Posisi non-komersial (net long/short) mata uang pertama simbol dari COT.

    `rows=None` = fetch dari API publik CFTC; kegagalan apa pun -> None.
    """
    s = symbol.strip().upper().replace("/", "")
    ccy = "USD" if s[:3] in ("XAU", "XAG") else (
        s[:3] if len(s) == 6 and s.isalpha() else "USD")
    names = COT_MARKETS.get(ccy, [])
    if rows is None:
        try:
            rows = json.loads(_http_get(f"{COT_URL}?$limit=500", timeout=25.0))
        except Exception as exc:  # noqa: BLE001
            log.warning("COT fetch gagal: %s", exc)
            return None
    for row in rows or []:
        market = str(row.get("market_and_exchange_names", "")).upper()
        if any(n in market for n in names):
            try:
                lng = float(row.get("noncomm_positions_long_all", 0))
                sht = float(row.get("noncomm_positions_short_all", 0))
            except (TypeError, ValueError):
                return None
            return {"currency": ccy, "market": market,
                    "net": int(lng - sht), "long": int(lng), "short": int(sht),
                    "date": row.get("reportdate_as_yyyy_mm_dd")}
    return None


def sentiment_agent(symbol: str, headlines: list[str] | None = None,
                    vix: float | None = None, cot: dict[str, Any] | None = None) -> dict[str, Any]:
    """Agent 2: sentimen berita + regime VIX + posisi COT. None = fetch (best-effort)."""
    errors: list[str] = []
    if headlines is None:
        try:
            headlines = fetch_headlines(symbol)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"berita: {exc}")
            headlines = []
    scored = score_headlines(headlines)
    if cot is None:
        cot = cot_position(symbol)
    return {**scored, "vix": vix, "vix_regime": vix_regime(vix), "cot": cot,
            "errors": errors}


# ---------------------------------------------------------- intermarket agent

def _ret_corr(a: pd.Series, b: pd.Series, bars: int) -> float | None:
    joined = pd.concat([a, b], axis=1, join="inner").dropna().tail(bars)
    if len(joined) < 20:
        return None
    rets = joined.pct_change().dropna()
    if rets.iloc[:, 0].std() == 0 or rets.iloc[:, 1].std() == 0:
        return None
    return round(float(rets.iloc[:, 0].corr(rets.iloc[:, 1])), 3)


def intermarket_agent(symbol: str, frames: dict[str, pd.DataFrame],
                      bars: int = 120) -> dict[str, Any]:
    """Agent 3: korelasi return simbol vs DXY/US10Y/minyak dari frame yang sudah diambil.

    `frames` berisi frame simbol (kunci = symbol asli) + frame pembanding.
    """
    own = frames.get(symbol)
    out: dict[str, Any] = {}
    if own is None or "close" not in getattr(own, "columns", []):
        return {"correlations": out, "errors": [f"frame {symbol} tidak tersedia"]}
    for key, label in INTERMARKET.items():
        other = frames.get(key)
        if other is None or "close" not in getattr(other, "columns", []):
            continue
        out[label] = _ret_corr(own["close"], other["close"], bars)
    return {"correlations": out, "errors": []}
