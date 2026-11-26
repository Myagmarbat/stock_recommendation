from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from itertools import product
from pathlib import Path
from typing import Any

import pandas as pd
import requests
import yfinance as yf

from stock_recommendation.config import DEFAULT_UNIVERSE, PROJECT_DIR


DEFAULT_OUTPUT_DIR = PROJECT_DIR / "data" / "backtests"
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"
DEFAULT_OLLAMA_MODEL = "llama3.2"


@dataclass(frozen=True)
class StrategyParams:
    sma_short: int
    sma_long: int
    rsi_min: int
    rsi_max: int
    stop_loss_pct: float


@dataclass
class BacktestResult:
    symbol: str
    params: StrategyParams
    total_return_pct: float
    buy_hold_return_pct: float
    annual_return_pct: float
    sharpe: float
    max_drawdown_pct: float
    win_rate: float
    exposure_pct: float
    trades: int
    score: float
    sample: str


def rsi_series(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, pd.NA)
    rsi = 100 - (100 / (1 + rs))
    # A one-way rally has RSI 100, while a flat series has neutral RSI 50.
    rsi = rsi.mask((loss == 0) & (gain > 0), 100.0)
    rsi = rsi.mask((gain == 0) & (loss > 0), 0.0)
    return rsi.fillna(50.0)


def fetch_history(symbol: str, period: str) -> pd.DataFrame:
    try:
        hist = yf.Ticker(symbol).history(period=period, interval="1d", auto_adjust=False)
    except Exception:
        return pd.DataFrame()
    if hist.empty:
        return hist
    hist = hist.copy()
    hist.index = pd.to_datetime(hist.index)
    return hist


def build_strategy_returns(
    close: pd.Series,
    params: StrategyParams,
    fee_bps: float = 5.0,
    slippage_bps: float = 5.0,
) -> tuple[pd.Series, pd.Series]:
    sma_short = close.rolling(params.sma_short).mean()
    sma_long = close.rolling(params.sma_long).mean()
    rsi14 = rsi_series(close)
    signal = ((sma_short > sma_long) & (rsi14 >= params.rsi_min) & (rsi14 <= params.rsi_max)).fillna(False)
    daily_ret = close.pct_change().fillna(0.0)
    side_cost = max(0.0, fee_bps + slippage_bps) / 10_000.0
    strategy_returns: list[float] = []
    positions: list[float] = []
    in_position = False
    entry_price = 0.0
    stopped_out = False

    for i, price in enumerate(close):
        # A signal observed at yesterday's close fills at today's close. The
        # resulting position first earns the next close-to-close return.
        prior_signal = bool(signal.iloc[i - 1]) if i > 0 else False
        current_signal = bool(signal.iloc[i])
        exposed_today = in_position
        ret = float(daily_ret.iloc[i]) if exposed_today else 0.0
        exited = False
        stopped_this_bar = False

        if in_position and params.stop_loss_pct > 0 and entry_price > 0:
            draw_from_entry = (float(price) / entry_price) - 1.0
            if draw_from_entry <= -params.stop_loss_pct:
                # With daily closes, model a close fill and preserve any gap loss.
                in_position = False
                stopped_out = True
                entry_price = 0.0
                exited = True
                stopped_this_bar = True
        elif in_position and not prior_signal:
            in_position = False
            entry_price = 0.0
            exited = True

        entered = False
        if stopped_out and not current_signal:
            stopped_out = False
        if not in_position and prior_signal and not stopped_out and not stopped_this_bar:
            in_position = True
            entry_price = float(price)
            entered = True

        # Charge costs on both sides of each completed or opened position.
        cost_events = int(exited) + int(entered)
        for _ in range(cost_events):
            ret = (1.0 + ret) * (1.0 - side_cost) - 1.0
        strategy_returns.append(ret)
        positions.append(1.0 if exposed_today else 0.0)

    return pd.Series(strategy_returns, index=close.index), pd.Series(positions, index=close.index)


def equity_metrics(
    symbol: str,
    hist: pd.DataFrame,
    params: StrategyParams,
    sample: str,
    metric_start: int = 0,
    metric_end: int | None = None,
    fee_bps: float = 5.0,
    slippage_bps: float = 5.0,
) -> BacktestResult | None:
    if hist.empty or len(hist) < max(params.sma_long + 20, 80):
        return None
    # Adjusted prices include distributions, so returns reflect total return.
    price_column = "Adj Close" if "Adj Close" in hist.columns else "Close"
    close = pd.to_numeric(hist[price_column], errors="coerce").dropna()
    if len(close) < max(params.sma_long + 20, 80):
        return None

    full_strat_ret, full_position = build_strategy_returns(close, params, fee_bps, slippage_bps)
    end = metric_end if metric_end is not None else len(close)
    sample_close = close.iloc[metric_start:end]
    strat_ret = full_strat_ret.iloc[metric_start:end]
    position = full_position.iloc[metric_start:end]
    if len(sample_close) < 20:
        return None

    equity = (1.0 + strat_ret).cumprod()
    buy_hold = sample_close / sample_close.iloc[0]
    total_return = float(equity.iloc[-1] - 1.0)
    buy_hold_return = float(buy_hold.iloc[-1] - 1.0)
    years = max(len(strat_ret) / 252.0, 0.01)
    annual_return = float((1.0 + total_return) ** (1.0 / years) - 1.0) if total_return > -1 else -1.0
    vol = float(strat_ret.std() * (252 ** 0.5))
    sharpe = float((strat_ret.mean() * 252) / vol) if vol > 0 else 0.0
    drawdown = equity / equity.cummax() - 1.0
    max_drawdown = float(drawdown.min())
    active_mask = position > 0
    active = strat_ret[active_mask]
    trade_ids = (position == 0).cumsum()[active_mask]
    trade_returns = (1.0 + active).groupby(trade_ids).prod() - 1.0
    win_rate = float((trade_returns > 0).mean()) if len(trade_returns) else 0.0
    exposure = float(position.mean())
    trades = int(len(trade_returns))
    score = annual_return + 0.20 * sharpe + 0.60 * max_drawdown + 0.10 * win_rate

    return BacktestResult(
        symbol=symbol,
        params=params,
        total_return_pct=round(total_return * 100, 4),
        buy_hold_return_pct=round(buy_hold_return * 100, 4),
        annual_return_pct=round(annual_return * 100, 4),
        sharpe=round(sharpe, 4),
        max_drawdown_pct=round(max_drawdown * 100, 4),
        win_rate=round(win_rate, 4),
        exposure_pct=round(exposure * 100, 4),
        trades=trades,
        score=round(score, 6),
        sample=sample,
    )


def parameter_grid() -> list[StrategyParams]:
    out: list[StrategyParams] = []
    for short, long, rsi_min, rsi_max, stop in product(
        [10, 20, 30],
        [50, 100, 150, 200],
        [0, 35, 45],
        [65, 75, 85],
        [0.0, 0.05, 0.08],
    ):
        if short < long and rsi_min < rsi_max:
            out.append(StrategyParams(short, long, rsi_min, rsi_max, stop))
    return out


def result_row(result: BacktestResult) -> dict[str, Any]:
    row = asdict(result)
    params = row.pop("params")
    return {**row, **params}


def split_history(hist: pd.DataFrame, train_pct: float) -> tuple[pd.DataFrame, pd.DataFrame]:
    split_at = int(len(hist) * train_pct)
    split_at = max(1, min(len(hist) - 1, split_at))
    return hist.iloc[:split_at].copy(), hist.iloc[split_at:].copy()


def optimize_symbols(
    symbols: list[str], period: str, train_pct: float, fee_bps: float = 5.0, slippage_bps: float = 5.0
) -> tuple[list[BacktestResult], dict[str, Any]]:
    grid = parameter_grid()
    all_results: list[BacktestResult] = []
    best_by_symbol: dict[str, dict[str, Any]] = {}
    for symbol in symbols:
        hist = fetch_history(symbol, period)
        if hist.empty:
            best_by_symbol[symbol] = {"symbol": symbol, "status": "no_history"}
            continue
        train_hist, test_hist = split_history(hist, train_pct)
        split_at = len(train_hist)
        train_results = [r for params in grid if (r := equity_metrics(symbol, hist, params, "train", 0, split_at, fee_bps, slippage_bps)) is not None]
        train_results.sort(key=lambda item: item.score, reverse=True)
        all_results.extend(train_results)
        if train_results:
            best_train = train_results[0]
            test_result = equity_metrics(symbol, hist, best_train.params, "test", split_at, len(hist), fee_bps, slippage_bps)
            full_result = equity_metrics(symbol, hist, best_train.params, "full", fee_bps=fee_bps, slippage_bps=slippage_bps)
            best_by_symbol[symbol] = {
                "symbol": symbol,
                "status": "ok",
                "train": result_row(best_train),
                "test": result_row(test_result) if test_result else {"status": "insufficient_test_history"},
                "full": result_row(full_result) if full_result else {"status": "insufficient_full_history"},
            }
        else:
            best_by_symbol[symbol] = {"symbol": symbol, "status": "insufficient_train_history"}
    all_results.sort(key=lambda item: item.score, reverse=True)
    summary = {
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S"),
        "period": period,
        "train_pct": train_pct,
        "fee_bps_per_side": fee_bps,
        "slippage_bps_per_side": slippage_bps,
        "symbols": symbols,
        "grid_size": len(grid),
        "best_by_symbol": best_by_symbol,
        "top_results": [result_row(item) for item in all_results[:20]],
    }
    return all_results, summary


def ask_ollama_for_optimization(summary: dict[str, Any], model: str, base_url: str, timeout: int) -> dict[str, Any]:
    prompt = (
        "You are a local strategy research assistant. Review this historical backtest grid search. "
        "Do not invent prices or performance. Return concise JSON with keys: observations, risks, "
        "recommended_parameter_changes, next_tests.\n\n"
        f"{json.dumps(summary, separators=(',', ':'))}"
    )
    try:
        response = requests.post(
            f"{base_url.rstrip('/')}/api/generate",
            json={"model": model, "prompt": prompt, "stream": False, "format": "json"},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return {"enabled": False, "status": f"ollama_unavailable:{exc}"}
    if not response.ok:
        return {"enabled": False, "status": f"ollama_http_{response.status_code}:{response.text[:300]}"}
    text = str(response.json().get("response", "")).strip()
    try:
        parsed = json.loads(text)
        return {"enabled": True, "status": "ok", "model": model, **parsed}
    except Exception:
        return {"enabled": True, "status": "unparsed", "model": model, "text": text[:2000]}


def write_outputs(output_dir: Path, results: list[BacktestResult], summary: dict[str, Any]) -> Path:
    run_dir = output_dir / summary["timestamp_utc"]
    run_dir.mkdir(parents=True, exist_ok=True)
    rows = [result_row(item) for item in results]
    pd.DataFrame(rows).to_csv(run_dir / "results.csv", index=False)
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    lines = ["# Backtest Optimization", ""]
    lines.append(f"- Period: `{summary['period']}`")
    lines.append(f"- Train split: `{summary['train_pct']:.0%}`")
    lines.append(f"- Symbols: `{', '.join(summary['symbols'])}`")
    lines.append(f"- Grid size: `{summary['grid_size']}`")
    lines.append(f"- Trading costs per side: fee `{summary['fee_bps_per_side']} bps`, slippage `{summary['slippage_bps_per_side']} bps`")
    lines.append("")
    lines.append("## Best Train/Test Results")
    for symbol, payload in summary["best_by_symbol"].items():
        if payload.get("status") != "ok":
            lines.append(f"- {symbol}: {payload.get('status')}")
            continue
        train = payload["train"]
        test = payload["test"]
        lines.append(
            f"- {symbol}: train annual={train['annual_return_pct']}% drawdown={train['max_drawdown_pct']}% "
            f"sharpe={train['sharpe']} | test annual={test.get('annual_return_pct')}% "
            f"drawdown={test.get('max_drawdown_pct')}% sharpe={test.get('sharpe')} "
            f"params=({train['sma_short']}/{train['sma_long']}, rsi {train['rsi_min']}-{train['rsi_max']}, stop {train['stop_loss_pct']})"
        )
    lines.append("")
    lines.append("## Top Train Results")
    for item in summary["top_results"][:10]:
        lines.append(
            f"- {item['symbol']} score={item['score']} annual={item['annual_return_pct']}% "
            f"drawdown={item['max_drawdown_pct']}% sharpe={item['sharpe']} "
            f"params=({item['sma_short']}/{item['sma_long']}, rsi {item['rsi_min']}-{item['rsi_max']}, stop {item['stop_loss_pct']})"
        )
    if summary.get("llm_optimizer"):
        lines.extend(["", "## Local LLM Optimizer", ""])
        lines.append("```json")
        lines.append(json.dumps(summary["llm_optimizer"], indent=2))
        lines.append("```")
    (run_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")
    latest_dir = output_dir / "latest"
    latest_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(latest_dir / "backtest_results.csv", index=False)
    (latest_dir / "backtest_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (latest_dir / "backtest_report.md").write_text("\n".join(lines), encoding="utf-8")
    return run_dir


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Historical backtest and local Ollama optimization for stock recommendations.")
    parser.add_argument("--symbols", nargs="+", default=DEFAULT_UNIVERSE, help="Symbols to backtest.")
    parser.add_argument("--period", default="5y", help="yfinance period, for example 1y, 2y, 5y, 10y.")
    parser.add_argument("--train-pct", type=float, default=0.7, help="Fraction of history used for parameter optimization; remainder is out-of-sample validation.")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--fee-bps", type=float, default=5.0, help="Fee in basis points per side.")
    parser.add_argument("--slippage-bps", type=float, default=5.0, help="Slippage in basis points per side.")
    parser.add_argument("--llm-optimize", action="store_true", help="Ask local Ollama to suggest next backtest improvements.")
    parser.add_argument("--ollama-base-url", default=DEFAULT_OLLAMA_BASE_URL)
    parser.add_argument("--ollama-model", default=DEFAULT_OLLAMA_MODEL)
    parser.add_argument("--timeout-seconds", type=int, default=120)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    symbols = [item.upper().strip() for item in args.symbols if item.strip()]
    train_pct = max(0.5, min(0.9, float(args.train_pct)))
    results, summary = optimize_symbols(
        symbols, args.period, train_pct, max(0.0, args.fee_bps), max(0.0, args.slippage_bps)
    )
    if args.llm_optimize:
        summary["llm_optimizer"] = ask_ollama_for_optimization(
            summary,
            model=args.ollama_model,
            base_url=args.ollama_base_url,
            timeout=args.timeout_seconds,
        )
    run_dir = write_outputs(args.output_dir, results, summary)
    print(f"Backtest completed. Results: {run_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
