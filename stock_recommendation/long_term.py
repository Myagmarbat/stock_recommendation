from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import yfinance as yf

from stock_recommendation.tools.fundamentals import calculate_fundamentals
from stock_recommendation.tools.market_data import get_price_history


DEFAULT_LONG_TERM_UNIVERSE = [
    "VTI",
    "VOO",
    "QQQM",
    "SCHD",
    "VXUS",
    "BND",
    "AAPL",
    "MSFT",
    "NVDA",
    "AMZN",
    "GOOGL",
]

INDEX_PROXIES = {
    "^GSPC": "VOO",
    "^SPX": "VOO",
    "^IXIC": "QQQM",
    "^NDX": "QQQM",
    "^DJI": "DIA",
    "^RUT": "IWM",
}


@dataclass
class LongTermRecommendation:
    symbol: str
    action: str
    score: float
    price: float
    asset_type: str
    reason: str
    risks: list[str]
    metrics: dict
    recommended_proxy: str | None = None


def _safe_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        out = float(value)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _max_drawdown(close: pd.Series) -> float:
    cumulative = close / close.iloc[0]
    return float((cumulative / cumulative.cummax() - 1.0).min())


def _asset_type(symbol: str, info: dict) -> str:
    if symbol.upper() in INDEX_PROXIES:
        return "index"
    quote_type = str(info.get("quoteType", "")).upper()
    if quote_type == "ETF" or info.get("fundFamily"):
        return "etf"
    if quote_type in {"INDEX", "MUTUALFUND"}:
        return quote_type.lower()
    return "stock"


def _get_info(symbol: str) -> dict:
    try:
        return yf.Ticker(symbol).info or {}
    except Exception:
        return {}


def recommend_long_term(symbol: str, period: str = "5y") -> LongTermRecommendation:
    normalized_symbol = symbol.strip().upper()
    info = _get_info(normalized_symbol)
    history = get_price_history(normalized_symbol, period=period)
    asset_type = _asset_type(normalized_symbol, info)
    proxy = INDEX_PROXIES.get(normalized_symbol)

    if history.empty or len(history) < 252:
        return LongTermRecommendation(
            symbol=normalized_symbol,
            action="watch",
            score=0.0,
            price=0.0,
            asset_type=asset_type,
            recommended_proxy=proxy,
            reason="insufficient long-term price history",
            risks=["insufficient_history"],
            metrics={"history_days": len(history)},
        )

    # Include dividends and splits in long-term performance and risk metrics.
    price_column = "Adj Close" if "Adj Close" in history.columns else "Close"
    close = history[price_column].dropna()
    price = float(close.iloc[-1])
    years = max(len(close) / 252.0, 1.0)
    annual_return = float((close.iloc[-1] / close.iloc[0]) ** (1.0 / years) - 1.0)
    annual_volatility = float(close.pct_change().dropna().std() * math.sqrt(252))
    drawdown = _max_drawdown(close)
    sma200 = float(close.rolling(200).mean().iloc[-1])
    total_assets = _safe_float(info.get("totalAssets"))
    avg_volume = _safe_float(history.get("Volume", pd.Series(dtype=float)).tail(60).mean())
    dividend_yield = _safe_float(info.get("dividendYield"))
    raw_expense_ratio = info.get("netExpenseRatio")
    if raw_expense_ratio is None:
        raw_expense_ratio = info.get("annualReportExpenseRatio")
    expense_ratio = _safe_float(raw_expense_ratio, -1.0)
    fundamental = calculate_fundamentals(info)

    return_score = _clamp((annual_return + 0.02) / 0.17)
    risk_score = _clamp((0.35 - annual_volatility) / 0.25)
    drawdown_score = _clamp((0.45 + drawdown) / 0.35)
    trend_score = 1.0 if price >= sma200 else 0.25
    liquidity_score = _clamp(avg_volume / 5_000_000)
    quality_score = _clamp(float(fundamental.get("score", 0.0)))

    if asset_type in {"etf", "index"}:
        asset_base_score = 0.85 if total_assets >= 1_000_000_000 or asset_type == "index" else 0.45
        cost_score = 0.5 if expense_ratio < 0 else _clamp((0.01 - expense_ratio) / 0.01)
        score = (
            0.28 * return_score
            + 0.22 * risk_score
            + 0.18 * drawdown_score
            + 0.12 * trend_score
            + 0.10 * liquidity_score
            + 0.07 * asset_base_score
            + 0.03 * cost_score
        )
    else:
        score = (
            0.30 * return_score
            + 0.20 * risk_score
            + 0.15 * drawdown_score
            + 0.15 * trend_score
            + 0.10 * liquidity_score
            + 0.10 * quality_score
        )

    risks = []
    if annual_volatility > 0.35:
        risks.append("high_volatility")
    if drawdown < -0.40:
        risks.append("large_historical_drawdown")
    if price < sma200:
        risks.append("below_200_day_average")
    if asset_type == "stock":
        risks.append("single_company_concentration")
    if asset_type == "index":
        risks.append("index_is_not_directly_purchasable")

    if score >= 0.68:
        action = "buy"
    elif score >= 0.50:
        action = "watch"
    else:
        action = "avoid"

    reason = (
        f"{period} cagr={annual_return:.2%}, volatility={annual_volatility:.2%}, "
        f"max_drawdown={drawdown:.2%}, price_vs_sma200={(price / sma200 - 1.0):.2%}"
    )
    return LongTermRecommendation(
        symbol=normalized_symbol,
        action=action,
        score=round(score, 4),
        price=round(price, 4),
        asset_type=asset_type,
        recommended_proxy=proxy,
        reason=reason,
        risks=risks,
        metrics={
            "period": period,
            "history_days": len(close),
            "annual_return": round(annual_return, 4),
            "annual_volatility": round(annual_volatility, 4),
            "max_drawdown": round(drawdown, 4),
            "sma200": round(sma200, 4),
            "avg_volume_60d": round(avg_volume, 2),
            "dividend_yield": round(dividend_yield, 4),
            "expense_ratio": round(expense_ratio, 4),
            "fundamental": fundamental,
        },
    )


def run_long_term_workflow(symbols: list[str] | None = None, period: str = "5y", top: int = 5) -> dict:
    universe = symbols or DEFAULT_LONG_TERM_UNIVERSE
    recommendations = [recommend_long_term(symbol, period=period) for symbol in universe]
    recommendations.sort(key=lambda rec: rec.score, reverse=True)
    return {
        "agent": "stock_recommendation",
        "workflow": "long_term_buy_recommendation",
        "disclaimer": "Educational deterministic screening only; not personalized financial advice.",
        "period": period,
        "recommendations": [rec.__dict__ for rec in recommendations[:top]],
        "all_results": [rec.__dict__ for rec in recommendations],
    }


def _print_text(result: dict) -> None:
    print("Long-term stock/ETF/index recommendations")
    print("Educational deterministic screening only; not personalized financial advice.")
    print()
    for rec in result["recommendations"]:
        proxy = f" proxy={rec['recommended_proxy']}" if rec.get("recommended_proxy") else ""
        print(f"{rec['symbol']} ({rec['asset_type']}){proxy}: {rec['action'].upper()} score={rec['score']:.2f} price={rec['price']:.2f}")
        print(f"  {rec['reason']}")
        if rec["risks"]:
            print(f"  risks: {', '.join(rec['risks'])}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Long-term stock/ETF/index buy recommendation workflow.")
    parser.add_argument("symbols", nargs="*", help="Symbols to evaluate. Defaults to a diversified stock/ETF universe.")
    parser.add_argument("--period", default="5y", help="Yahoo Finance history period, for example 3y, 5y, 10y, max.")
    parser.add_argument("--top", type=int, default=5, help="Number of top recommendations to show.")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of text.")
    parser.add_argument("--output", default="", help="Optional JSON output path.")
    args = parser.parse_args()

    result = run_long_term_workflow(symbols=args.symbols, period=args.period, top=args.top)
    text = json.dumps(result, indent=2)
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if args.json:
        print(text)
    else:
        _print_text(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
