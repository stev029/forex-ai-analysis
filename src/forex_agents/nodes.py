"""Graph nodes: fetch -> trend -> validation -> critical -> decision."""
from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import Any

from .config import get_settings
from .autotf import as_text as autotf_text
from .autotf import choose as autotf_choose
from .autotf import is_auto
from .indicators import snapshot
from .llm import structured, used_model
from .market import get_provider, last_price, pip_size
from .news import INTERMARKET, intermarket_agent, macro_agent, parse_policy_rates, sentiment_agent
from .market_hours import STALE_AFTER_S, market_state
from .scalp import all_tfs, read as scalp_read
from .schemas import CriticalOut, DecisionOut, TrendOut, ValidationOut
from .state import AnalysisState
from .timeframes import PIP, cascade

log = logging.getLogger(__name__)

# Semua teks yang dilihat pengguna harus Bahasa Indonesia; kunci JSON tetap Inggris.
_LANG = (
    "\n\nTulis semua teks bebas (rationale, pattern, why, entry_trigger, reasons, vetoes) "
    "dalam Bahasa Indonesia yang ringkas. Kunci JSON dan nilai enum tetap Bahasa Inggris."
)

_TREND_SYS = """You are a senior FX top-down analyst. Judge ONLY the higher-timeframe trend.
Rules:
- Use the numeric snapshot given. Do not invent prices.
- EMA stack + swing structure decide bias. Momentum (RSI/MACD hist) decides strength.
- 'range' is a valid and common answer. Do not force a bias.
- rationale <= 60 words, must cite at least two concrete numbers from the snapshot."""

_VALID_SYS = """You are an FX price-action validator. The trend agent already gave a bias.
Decide whether the intermediate timeframe CONFIRMS or CONTRADICTS it, and in which phase.
Rules:
- agrees_with_trend=false when structure or momentum clearly fights the bias.
- invalidation_level = the price that, if broken, kills the trend thesis.
- Be strict: a pullback that respects structure is still agreement."""

_CRIT_SYS = """You are an FX liquidity/order-block mapper on the execution timeframe.
Produce the critical areas that price is reacting to right now.
Rules:
- zones: 1-4 entries, each {type, low, high, why}. type in
  [support, resistance, demand, supply, order_block, fvg, liquidity_sweep].
- Use recent swing highs/lows and round levels from the snapshot.
- nearest_support < last_price < nearest_resistance.
- entry_trigger must be observable price action, not a feeling."""

_DECISION_SYS = """You are the risk manager. You decide, you do not analyse.
Inputs: trend bias, validation verdict, critical zones, ATR, account rules.
Rules:
- Default to NO_TRADE. Trade only when trend and validation agree AND price sits at a critical zone.
- If ATR is tiny relative to the stop distance, or zones are far from price, veto.
- stop_loss must sit beyond the invalidation level; take_profit at the opposite zone.
- rr = |tp-entry| / |entry-sl|, must be >= min_rr else NO_TRADE.
- Every reason/veto must reference a number from the inputs."""


def _fmt(obj: Any) -> str:
    return json.dumps(obj, indent=2, default=str)


def _mem(state: AnalysisState) -> str:
    """Blok riwayat keputusan untuk disuntik ke prompt."""
    mem = state.get("memory") or {}
    text = str(mem.get("text") or "").strip()
    if not text:
        return ""
    return f"\nRiwayat keputusan sebelumnya (ingatan):\n{text}\n"


async def _fetch_df(provider: Any, symbol: str, tf: str, bars: int):
    """Ambil bar tanpa memblokir event loop.

    Provider yang punya `afetch` dipakai langsung; provider sinkron (yfinance)
    dipindah ke thread. Jalur `fetch()` TradingView sengaja tidak dipakai dari
    dalam loop bot karena membuat thread + loop sendiri, dan pola itu di proot
    memicu `OSError: [Errno 38] Function not implemented` / futex abort.
    """
    afetch = getattr(provider, "afetch", None)
    if afetch is not None:
        return await afetch(symbol, tf, bars)
    return await asyncio.to_thread(provider.fetch, symbol, tf, bars)


async def _quote(provider: Any, symbol: str) -> dict:
    aquote = getattr(provider, "aquote", None)
    if aquote is not None:
        return await aquote(symbol)
    return await asyncio.to_thread(provider.quote, symbol)


async def fetch_node(state: AnalysisState) -> dict:
    s = get_settings()
    auto = is_auto(state.get("base_tf"))
    tf_map = (
        {"trend": "", "validation": "", "critical": ""}
        if auto
        else cascade(state["base_tf"])
    )
    pip = pip_size(state["symbol"])
    snaps: dict[str, dict] = {}
    frames: dict[str, Any] = {}
    errors: list[str] = []
    trace: list[str] = []

    names = [s.market_provider]
    if s.market_fallback and s.market_fallback != s.market_provider:
        names.append(s.market_fallback)

    provider = None
    probe_tf = tf_map["critical"] or "m1"
    for name in names:
        try:
            candidate = get_provider(name)
            await _fetch_df(candidate, state["symbol"], probe_tf, 60)
        except Exception as exc:  # noqa: BLE001 - provider mati, coba berikutnya
            errors.append(f"provider {name}: {exc}")
            log.warning("provider %s tidak bisa dipakai: %s", name, exc)
            continue
        provider = candidate
        trace.append(f"provider: {name}")
        break

    if provider is None:
        return {
            "trend_tf": tf_map["trend"],
            "validation_tf": tf_map["validation"],
            "critical_tf": tf_map["critical"],
            "snapshots": {},
            "price": 0.0,
            "price_time": "",
            "price_lag_s": None,
            "quote": {},
            "market": market_state().as_dict(),
            "pip": pip,
            "errors": errors,
            "trace": trace + ["fetch: semua provider gagal"],
        }

    for role in (() if auto else ("trend", "validation", "critical")):
        tf = tf_map[role]
        try:
            df = await _fetch_df(provider, state["symbol"], tf, 300)
            frames[tf] = df
            snaps[tf] = snapshot(df, tf, pip=pip)
            trace.append(f"fetched {state['symbol']} {tf} ({len(df)} bars)")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"fetch {tf}: {exc}")
            log.exception("fetch failed for %s %s", state["symbol"], tf)

    if state.get("mode") == "scalp" or auto:
        for tf in all_tfs():
            if tf in snaps:
                continue
            try:
                df = await _fetch_df(provider, state["symbol"], tf, 300)
                frames[tf] = df
                snaps[tf] = snapshot(df, tf, pip=pip)
                trace.append(f"fetched {state['symbol']} {tf} ({len(df)} bars)")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"fetch {tf}: {exc}")
                log.warning("fetch scalping gagal %s %s: %s", state["symbol"], tf, exc)

    # Harga acuan = quote tick terbaru, bukan close bar terakhir (bisa tertinggal 1-10 menit).
    quote: dict = {}
    try:
        quote = await _quote(provider, state["symbol"])
    except Exception as exc:  # noqa: BLE001 - quote is best effort
        errors.append(f"quote: {exc}")
        log.warning("quote failed for %s: %s", state["symbol"], exc)

    bar_price = snaps.get(tf_map["critical"], {}).get("last_price") or (
        next(iter(snaps.values()))["last_price"] if snaps else 0.0
    )
    price = float(quote.get("price") or bar_price)
    price_time = str(
        quote.get("time")
        or snaps.get(tf_map["critical"], {}).get("last_bar_time")
        or ""
    )
    scalp_block: dict = {}
    if state.get("mode") == "scalp" and not auto:
        try:
            scalp_block = scalp_read(
                price,
                frames.get("m15"),
                frames.get("m30"),
                frames.get("m1"),
                pip,
            ).as_dict()
            trace.append(f"scalp: area_ideal={scalp_block['ideal']['ok']}")
        except Exception as exc:  # noqa: BLE001 - scalping tidak boleh mematikan cascade
            errors.append(f"scalp: {exc}")
            log.exception("scalp read failed for %s", state["symbol"])
    auto_block: dict = {}
    if auto:
        try:
            auto_block = autotf_choose(frames, price, pip)
            tf_map = {
                "trend": auto_block["trend_tf"],
                "validation": auto_block["validation_tf"],
                "critical": auto_block["critical_tf"],
            }
            trace.append(
                f"auto-tf: pilih {auto_block['primary']} "
                f"(ideal {','.join(auto_block['ideal']) or '-'})"
            )
            if not auto_block["primary"]:
                errors.append("auto-tf: tidak ada timeframe yang bisa diskor")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"auto-tf: {exc}")
            log.exception("auto-tf gagal untuk %s", state["symbol"])

    return {
        "trend_tf": tf_map["trend"],
        "validation_tf": tf_map["validation"],
        "critical_tf": tf_map["critical"],
        "snapshots": snaps,
        "price": price,
        "price_time": price_time,
        "price_lag_s": quote.get("lag_s"),
        "quote": quote,
        "market": market_state().as_dict(),
        "pip": pip,
        "scalp": scalp_block,
        "auto_tf": auto_block,
        "errors": errors,
        "trace": trace,
    }


async def trend_node(state: AnalysisState) -> dict:
    s = get_settings()
    snap = state["snapshots"].get(state["trend_tf"])
    if not snap:
        return {"trend": {"bias": "range", "strength": "weak", "key_levels": [],
                          "rationale": "tidak ada data"}, "errors": [f"tren {state['trend_tf']}: tidak ada data"]}
    prompt = (
        f"{_TREND_SYS}{_LANG}\n\nSymbol: {state['symbol']}\nTimeframe: {state['trend_tf']}\n"
        f"Snapshot:\n{_fmt(snap)}{_mem(state)}"
    )
    try:
        out: TrendOut = await structured(prompt, TrendOut, model=s.model_for("trend"),
                                          fallbacks=s.fallbacks_for("trend"))
        return {"trend": out.model_dump(),
                "trace": [f"trend {state['trend_tf']}: {out.bias}/{out.strength} "
                          f"via {used_model() or s.model_for('trend')}"]}
    except Exception as exc:  # noqa: BLE001
        return {"trend": {"bias": "range", "strength": "weak", "key_levels": [],
                          "rationale": f"agen gagal: {exc}"}, "errors": [f"tren: {exc}"]}


async def validation_node(state: AnalysisState) -> dict:
    s = get_settings()
    snap = state["snapshots"].get(state["validation_tf"])
    if not snap:
        return {"validation": {"agrees_with_trend": False, "phase": "consolidation",
                               "pattern": "n/a", "invalidation_level": state.get("price", 0.0),
                               "rationale": "tidak ada data"},
                "errors": [f"validasi {state['validation_tf']}: tidak ada data"]}
    prompt = (
        f"{_VALID_SYS}{_LANG}\n\nSymbol: {state['symbol']}\nTimeframe: {state['validation_tf']}\n"
        f"Trend verdict ({state['trend_tf']}):\n{_fmt(state.get('trend', {}))}\n"
        f"Snapshot:\n{_fmt(snap)}{_mem(state)}"
    )
    try:
        out: ValidationOut = await structured(prompt, ValidationOut,
                                              model=s.model_for("validation"),
                                              fallbacks=s.fallbacks_for("validation"))
        return {"validation": out.model_dump(),
                "trace": [f"validation {state['validation_tf']}: {out.phase} "
                          f"agree={out.agrees_with_trend} "
                          f"via {used_model() or s.model_for('validation')}"]}
    except Exception as exc:  # noqa: BLE001
        return {"validation": {"agrees_with_trend": False, "phase": "consolidation",
                               "pattern": "n/a", "invalidation_level": state.get("price", 0.0),
                               "rationale": f"agen gagal: {exc}"}, "errors": [f"validasi: {exc}"]}


async def critical_node(state: AnalysisState) -> dict:
    s = get_settings()
    snap = state["snapshots"].get(state["critical_tf"])
    if not snap:
        return {"critical": {"zones": [], "nearest_support": state.get("price", 0.0),
                             "nearest_resistance": state.get("price", 0.0),
                             "entry_trigger": "n/a", "rationale": "tidak ada data"},
                "errors": [f"area kritis {state['critical_tf']}: tidak ada data"]}
    prompt = (
        f"{_CRIT_SYS}{_LANG}\n\nSymbol: {state['symbol']}\nTimeframe: {state['critical_tf']}\n"
        f"Trend: {state.get('trend', {}).get('bias')}\n"
        f"Validation: {state.get('validation', {}).get('phase')}\n"
        f"Snapshot:\n{_fmt(snap)}{_mem(state)}"
    )
    try:
        out: CriticalOut = await structured(prompt, CriticalOut,
                                            model=s.model_for("critical"),
                                            fallbacks=s.fallbacks_for("critical"))
        return {"critical": out.model_dump(),
                "trace": [f"critical {state['critical_tf']}: {len(out.zones)} zones "
                          f"via {used_model() or s.model_for('critical')}"]}
    except Exception as exc:  # noqa: BLE001
        return {"critical": {"zones": [], "nearest_support": state.get("price", 0.0),
                             "nearest_resistance": state.get("price", 0.0),
                             "entry_trigger": "n/a", "rationale": f"agen gagal: {exc}"},
                "errors": [f"area kritis: {exc}"]}


async def news_node(state: AnalysisState) -> dict:
    """Ketiga agent berita berjalan paralel; kegagalan mana pun hanya jadi error, tidak memblokir cascade."""
    s = get_settings()
    if not s.news_enabled:
        return {"news": {}, "trace": ["news: nonaktif (NEWS_ENABLED=1 untuk mengaktifkan)"]}
    symbol = state["symbol"]
    errors: list[str] = []

    async def _frames() -> tuple[dict, float | None]:
        frames: dict[str, Any] = {}
        vix: float | None = None
        try:
            provider = get_provider(s.market_provider)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"news provider: {exc}")
            return frames, vix
        wanted = [symbol, *INTERMARKET]
        got = await asyncio.gather(
            *(_fetch_df(provider, sym, "h1", 120) for sym in wanted),
            return_exceptions=True,
        )
        for sym, res in zip(wanted, got, strict=True):
            if isinstance(res, BaseException):
                log.warning("news fetch %s gagal: %s", sym, res)
                continue
            frames[sym] = res
        try:
            vix_df = await _fetch_df(provider, "^VIX", "h1", 10)
            vix = last_price(vix_df)
        except Exception as exc:  # noqa: BLE001 - VIX best-effort
            log.warning("VIX fetch gagal: %s", exc)
        return frames, vix

    frames, vix = await _frames()
    rates = parse_policy_rates(s.policy_rates)
    results = await asyncio.gather(
        asyncio.to_thread(macro_agent, symbol, None, None, rates or None, s.news_calendar_url),
        asyncio.to_thread(sentiment_agent, symbol, None, vix, None),
        return_exceptions=True,
    )
    macro, sentiment = ({} if isinstance(r, BaseException) else r for r in results)
    for r in results:
        if isinstance(r, BaseException):
            errors.append(f"news: {r}")
    inter = intermarket_agent(symbol, frames)
    news = {"macro": macro, "sentiment": sentiment, "intermarket": inter}
    for sub in (macro, sentiment, inter):
        errors.extend(sub.get("errors") or [])
    trace = (
        f"news: {len(macro.get('events') or [])} rilis berdampak tinggi, "
        f"sentimen {sentiment.get('label') or '-'}, korelasi {inter.get('correlations') or {}}"
    )
    return {"news": news, "errors": errors, "trace": [trace]}


async def decision_node(state: AnalysisState) -> dict:
    s = get_settings()
    if not state.get("snapshots"):
        return {
            "decision": {"action": "NO_TRADE", "confidence": 0, "reasons": [],
                         "vetoes": ["tidak ada data pasar untuk timeframe mana pun"]},
            "advice": {},
            "vetoes": ["tidak ada data pasar untuk timeframe mana pun"],
            "trace": ["keputusan: NO_TRADE (tanpa data)"],
        }
    snap = state["snapshots"].get(state["critical_tf"], {})
    atr_pips = snap.get("atr_pips", 0.0)
    scalp = state.get("scalp") or {}
    auto_block = ""
    auto_tf = state.get("auto_tf") or {}
    if auto_tf.get("primary"):
        auto_block = (
            "\nMODE AUTO-TF. Timeframe entry dipilih sistem dari skor deterministik.\n"
            f"TF entry: {auto_tf.get('primary')} "
            f"(tren {auto_tf.get('trend_tf')}, validasi {auto_tf.get('validation_tf')})\n"
            f"TF ideal: {', '.join(auto_tf.get('ideal') or []) or 'belum ada'}\n"
            f"Peringkat:\n{autotf_text(auto_tf)}\n"
            "Aturan: pakai TF entry di atas untuk entry/SL/TP. Bila >= 2 TF ideal, "
            "sebutkan di reasons bahwa setup berlaku multi-timeframe. Bila tidak ada TF "
            "ideal, action wajib NO_TRADE.\n"
        )
    scalp_block = ""
    if state.get("mode") == "scalp" and scalp:
        scalp_block = (
            "\nMODE SCALPING. Konteks h1/h4/d1/w1 hanya latar, BUKAN acuan utama.\n"
            "Acuan utama = area potensial m15/m30. Entry hanya di m1/m5.\n"
            f"Data scalping (deterministik):\n{_fmt(scalp)}\n"
            "Aturan: entry hanya bila area ideal terbentuk (harga di area, area teruji, "
            "wick penolakan searah, kelelahan dorongan). Jika tidak, action wajib NO_TRADE.\n"
        )

    news = state.get("news") or {}
    news_block = ""
    if news:
        imminent = (news.get("macro") or {}).get("imminent") or []
        news_block = (
            "\nKonteks berita (deterministik; makro/sentimen/korelasi):\n"
            f"{_fmt(news)}\n"
            "Aturan: konteks berita hanya boleh menurunkan confidence atau menjadi alasan NO_TRADE; "
            "tidak boleh membalik bias teknikal. "
            + ("Ada rilis berdampak tinggi <30 menit lagi: action wajib NO_TRADE.\n" if imminent else "")
        )

    prompt = (
        f"{_DECISION_SYS}{_LANG}\n\nSymbol: {state['symbol']}\n"
        f"Execution TF: {state['critical_tf']}\nPrice: {state.get('price')}\n"
        f"ATR({state['critical_tf']}) = {atr_pips} pips\n"
        f"min_rr = {s.min_rr}\nmax_spread_pips = {s.max_spread_pips}\n"
        f"Trend:\n{_fmt(state.get('trend', {}))}\n"
        f"Validation:\n{_fmt(state.get('validation', {}))}\n"
        f"Critical:\n{_fmt(state.get('critical', {}))}{scalp_block}{auto_block}{news_block}{_mem(state)}"
    )
    try:
        out: DecisionOut = await structured(prompt, DecisionOut,
                                            model=s.model_for("decision"),
                                            fallbacks=s.fallbacks_for("decision"))
    except Exception as exc:  # noqa: BLE001
        return {"decision": {"action": "NO_TRADE", "confidence": 0, "reasons": [],
                             "vetoes": [f"agen keputusan gagal: {exc}"]},
                "advice": {}, "errors": [f"decision: {exc}"]}

    # deterministic guardrails on top of the LLM
    vetoes = list(out.vetoes)
    if out.action in ("BUY", "SELL"):
        bias = (state.get("trend") or {}).get("bias")
        if bias != ("bullish" if out.action == "BUY" else "bearish"):
            vetoes.append("arah entry tidak sejalan dengan tren")
        if (state.get("validation") or {}).get("agrees_with_trend") is not True:
            vetoes.append("validasi tidak sejalan dengan tren")
        try:
            atr_pips = float(atr_pips or 0)
        except (TypeError, ValueError):
            atr_pips = 0.0
        if not math.isfinite(atr_pips) or atr_pips <= 0:
            atr_pips = 0.0
            vetoes.append("ATR tidak tersedia atau tidak valid")
        price = state.get("price")
        zones = (state.get("critical") or {}).get("zones") or []
        def in_zone(zone: dict) -> bool:
            try:
                low, high, current = float(zone["low"]), float(zone["high"]), float(price)
                return all(math.isfinite(v) and v > 0 for v in (low, high, current)) and low <= current <= high
            except (KeyError, TypeError, ValueError):
                return False
        if not any(in_zone(z) for z in zones if isinstance(z, dict)):
            vetoes.append("harga tidak berada di area kritis")
        if not all(v is not None and math.isfinite(v) and v > 0 for v in
                   (out.entry, out.stop_loss, out.take_profit)):
            vetoes.append("rencana trade tidak lengkap atau harga tidak valid")
    if out.action in ("BUY", "SELL") and all(v is not None and math.isfinite(v) and v > 0 for v in (out.entry, out.stop_loss, out.take_profit)):
        risk = abs(out.entry - out.stop_loss)
        reward = abs(out.take_profit - out.entry)
        rr = round(reward / risk, 2) if risk else 0.0
        out.rr = rr
        pip = state.get("pip") or PIP
        if risk <= 0 or rr < s.min_rr:
            vetoes.append(f"RR {rr} di bawah min_rr {s.min_rr}")
        if risk / pip > max(atr_pips * 3, 1e-9):
            vetoes.append(f"jarak SL {round(risk / pip, 1)} pips melebihi 3x ATR {atr_pips}")
        side_ok = (out.action == "BUY" and out.stop_loss < out.entry < out.take_profit) or (
            out.action == "SELL" and out.take_profit < out.entry < out.stop_loss
        )
        if not side_ok:
            vetoes.append("SL/TP berada di sisi yang salah dari entry")
    elif out.action in ("BUY", "SELL"):
        vetoes.append("rencana trade tidak lengkap (entry/SL/TP kosong)")

    # Harga basi saat bursa buka = rencana trade tidak bisa dipercaya.
    lag = state.get("price_lag_s")
    market = state.get("market") or {}
    if (
        out.action in ("BUY", "SELL")
        and lag is not None
        and market.get("is_open")
        and int(lag) > STALE_AFTER_S
    ):
        vetoes.append(
            f"harga tertinggal {int(lag) // 60} menit padahal pasar buka "
            f"(batas {STALE_AFTER_S // 60} menit)"
        )

    # Rilis berdampak tinggi yang imminent: gerbang keras, sama seperti stale price.
    imminent_news = ((state.get("news") or {}).get("macro") or {}).get("imminent") or []
    if out.action in ("BUY", "SELL") and imminent_news:
        vetoes.append(f"rilis berdampak tinggi <30 mnt lagi: {', '.join(imminent_news)}")

    # Mode scalping: area ideal adalah gerbang keras, bukan saran.
    if state.get("mode") == "scalp" and out.action in ("BUY", "SELL"):
        ideal = (scalp.get("ideal") or {})
        if not ideal.get("ok"):
            missing = ", ".join(ideal.get("missing") or []) or "area ideal belum terbentuk"
            vetoes.append(f"scalping: area ideal belum terbentuk ({missing})")
        elif scalp.get("plan", {}).get("side") in ("buy", "sell"):
            side = scalp["plan"]["side"]
            if (side == "buy") != (out.action == "BUY"):
                vetoes.append(
                    f"scalping: area menuntut {side.upper()} tapi agen memilih {out.action}"
                )

    # Mode auto-TF: tidak ada TF yang lolos ambang = tidak ada alasan entry.
    if auto_tf.get("primary") and out.action in ("BUY", "SELL"):
        if not (auto_tf.get("ideal") or []):
            vetoes.append(
                f"auto-tf: tidak ada timeframe yang lolos ambang skor "
                f"{auto_tf.get('threshold')}"
            )

    if vetoes and out.action != "NO_TRADE":
        out.action = "NO_TRADE"
        out.confidence = min(out.confidence, 40)

    if out.action == "NO_TRADE":
        out.entry = out.stop_loss = out.take_profit = out.rr = None
    out.vetoes = vetoes
    return {"decision": out.model_dump(), "vetoes": vetoes, "advice": {},
            "trace": [f"decision: {out.action} conf={out.confidence} "
                      f"rr={out.rr} via {used_model() or s.model_for('decision')}"]}
