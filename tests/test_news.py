"""News agents tests. Semua fetch diinjeksi — tidak ada network."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from forex_agents import nodes
from forex_agents.news import (
    cot_position,
    filter_events,
    intermarket_agent,
    macro_agent,
    parse_headlines,
    parse_policy_rates,
    policy_differential,
    score_headlines,
    sentiment_agent,
)
from forex_agents.schemas import DecisionOut

NOW = datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc)


def _ev(title, ccy, when, impact="High"):
    return {"title": title, "currency": ccy, "impact": impact,
            "date": when.isoformat(), "forecast": "1.0", "previous": "0.9"}


def test_filter_events_keeps_only_relevant_high_impact():
    events = [
        _ev("NFP", "USD", NOW + timedelta(minutes=20)),
        _ev("CPI", "EUR", NOW + timedelta(hours=3)),
        _ev("FOMC", "USD", NOW + timedelta(days=3)),          # di luar jendela
        _ev("ECB speaks", "EUR", NOW + timedelta(minutes=10), impact="Low"),
        _ev("BOJ", "JPY", NOW + timedelta(minutes=5)),        # mata uang lain
    ]
    got = filter_events(events, "EURUSD", NOW)
    titles = [e["title"] for e in got]
    assert titles == ["NFP", "CPI"], titles
    assert got[0]["imminent"] is True and got[0]["in_minutes"] == 20
    assert got[1]["imminent"] is False


def test_macro_agent_with_injected_events_and_rates():
    out = macro_agent("EURUSD", events=[_ev("NFP", "USD", NOW + timedelta(minutes=10))],
                      now=NOW, rates={"USD": 5.0, "EUR": 2.0})
    assert out["imminent"] == ["NFP"]
    assert out["differential"]["differential"] == -3.0
    assert out["differential"]["bias"] == "mendukung mata uang kedua"
    assert out["errors"] == []


def test_policy_differential_and_rate_parsing():
    assert parse_policy_rates("USD:4.25,EUR:2.15,salah,BAD:x") == {"USD": 4.25, "EUR": 2.15}
    d = policy_differential("USDJPY", {"USD": 4.25, "JPY": 0.5})
    assert d["differential"] == 3.75 and d["base"] == "USD" and d["quote"] == "JPY"
    gold = policy_differential("XAUUSD", {"USD": 4.25})
    assert gold["base"] == "USD" and gold["differential"] is None  # tanpa quote, tidak dikarang


def test_score_headlines_bullish_and_risk_off():
    out = score_headlines([
        "EURUSD rallies, euro gains as bullish momentum builds",
        "Geopolitical tensions drive safe-haven demand",
    ])
    assert out["label"] == "bullish"
    assert out["risk_regime"] == "risk_off"
    assert out["pos_hits"] > out["neg_hits"]


def test_parse_headlines_rss():
    xml = b"<rss><channel><item><title>One</title></item><item><title>Two</title></item></channel></rss>"
    assert parse_headlines(xml) == ["One", "Two"]


def test_sentiment_agent_injected_no_network():
    cot = {"currency": "EUR", "net": 60}
    out = sentiment_agent("EURUSD", headlines=["Euro gains, bullish rally"],
                          vix=35.0, cot=cot)
    assert out["label"] == "bullish"
    assert out["vix_regime"] == "risk_off"
    assert out["cot"] is cot
    assert out["errors"] == []


def test_cot_position_from_rows():
    rows = [{"market_and_exchange_names": "EURO FX - CHICAGO MERCANTILE EXCHANGE",
             "noncomm_positions_long_all": "100", "noncomm_positions_short_all": "40",
             "reportdate_as_yyyy_mm_dd": "2026-12-08"}]
    got = cot_position("EURUSD", rows=rows)
    assert got == {"currency": "EUR", "market": "EURO FX - CHICAGO MERCANTILE EXCHANGE",
                   "net": 60, "long": 100, "short": 40, "date": "2026-12-08"}
    assert cot_position("EURUSD", rows=[]) is None
    gold_rows = [{"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.",
                  "noncomm_positions_long_all": "200", "noncomm_positions_short_all": "50",
                  "reportdate_as_yyyy_mm_dd": "2026-12-08"}]
    assert cot_position("XAUUSD", rows=gold_rows)["net"] == 150


def _frame(closes) -> pd.DataFrame:
    idx = pd.date_range("2026-12-01", periods=len(closes), freq="h", tz="UTC")
    return pd.DataFrame({"close": closes}, index=idx)


def test_intermarket_correlation():
    # Return berkorelasi penuh: US10Y searah, DXY berlawanan arah EURUSD.
    rets = [0.010, -0.004, 0.008, 0.002, -0.006, 0.012, -0.002, 0.005] * 8

    def from_rets(rs):
        level, out = 100.0, []
        for r in rs:
            level *= 1 + r
            out.append(level)
        return out

    frames = {"EURUSD": _frame(from_rets(rets)), "DXY": _frame(from_rets([-r for r in rets])),
              "^TNX": _frame(from_rets(rets))}
    out = intermarket_agent("EURUSD", frames)
    assert out["correlations"]["DXY"] == pytest.approx(-1.0, abs=0.01)
    assert out["correlations"]["US10Y"] == pytest.approx(1.0, abs=0.01)
    assert out["errors"] == []


@pytest.mark.asyncio
async def test_news_node_disabled_is_noop(monkeypatch):
    monkeypatch.setattr(nodes, "get_settings", lambda: SimpleNamespace(news_enabled=False))
    out = await nodes.news_node({"symbol": "EURUSD"})
    assert out["news"] == {}
    assert "nonaktif" in out["trace"][0]


@pytest.mark.asyncio
async def test_decision_vetoed_by_imminent_news(monkeypatch):
    async def fake(prompt, schema, retries=2, model=None, fallbacks=None):
        assert "Konteks berita" in prompt and "wajib NO_TRADE" in prompt
        return DecisionOut(action="BUY", confidence=70, entry=1.1000,
                           stop_loss=1.0995, take_profit=1.1020, reasons=["trend up"])

    monkeypatch.setattr(nodes, "structured", fake)
    state = {
        "symbol": "EURUSD", "base_tf": "m1", "trend_tf": "m15", "validation_tf": "m5",
        "critical_tf": "m1", "price": 1.1000, "pip": 0.0001,
        "snapshots": {"m1": {"atr_pips": 2.0}},
        "trend": {"bias": "bullish", "strength": "strong", "rationale": "ema stack"},
        "validation": {"agrees_with_trend": True, "phase": "continuation",
                       "pattern": "bull flag", "invalidation_level": 1.0985},
        "critical": {"zones": [], "nearest_support": 1.0990, "nearest_resistance": 1.1020,
                     "entry_trigger": "close above 1.1010"},
        "news": {"macro": {"imminent": ["NFP"]}},
        "errors": [], "trace": [],
    }
    out = await nodes.decision_node(state)
    assert out["decision"]["action"] == "NO_TRADE"
    assert any("NFP" in v for v in out["vetoes"])
