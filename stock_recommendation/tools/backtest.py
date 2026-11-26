from __future__ import annotations

import pandas as pd


HOLDOUT_FRACTION = 0.30
ROUND_TRIP_COST = 0.001  # 5 bps fee + 5 bps slippage on each side.


def backtest_strategy(history: pd.DataFrame) -> dict:
    """Evaluate a fixed SMA strategy on a chronological holdout, not its fit data."""
    if history.empty or len(history) < 120 or "Close" not in history:
        return {"confidence": 0.0, "return_pct": 0.0, "win_rate": 0.0, "reason": "insufficient_history"}

    price_column = "Adj Close" if "Adj Close" in history else "Close"
    close = pd.to_numeric(history[price_column], errors="coerce").dropna()
    if len(close) < 120:
        return {"confidence": 0.0, "return_pct": 0.0, "win_rate": 0.0, "reason": "insufficient_history"}

    # Signals use information available at the prior close. The initial holdout
    # position is carried from the training window only when that signal exists.
    split_at = int(len(close) * (1.0 - HOLDOUT_FRACTION))
    if split_at < 50 or len(close) - split_at < 30:
        return {"confidence": 0.0, "return_pct": 0.0, "win_rate": 0.0, "reason": "insufficient_holdout"}
    sma20 = close.rolling(20, min_periods=20).mean()
    sma50 = close.rolling(50, min_periods=50).mean()
    target_position = (sma20 > sma50).astype(float).shift(1).fillna(0.0)

    daily_returns = close.pct_change().fillna(0.0)
    # Include the first holdout day's return only if the prior-close signal was
    # already known; charge turnover when the position changes.
    holdout_returns = daily_returns.iloc[split_at:].copy()
    holdout_positions = target_position.iloc[split_at:].copy()
    prior_position = float(target_position.iloc[split_at - 1])
    turnovers = holdout_positions.diff()
    turnovers.iloc[0] = float(holdout_positions.iloc[0]) - prior_position
    net_returns = holdout_positions * holdout_returns - turnovers.abs() * ROUND_TRIP_COST

    equity = (1.0 + net_returns).cumprod()
    total_return = float(equity.iloc[-1] - 1.0)
    drawdown = float((equity / equity.cummax() - 1.0).min())
    volatility = float(net_returns.std() * (252 ** 0.5))
    sharpe = float((net_returns.mean() * 252) / volatility) if volatility > 0 else 0.0
    benchmark_return = float((1.0 + holdout_returns).prod() - 1.0)
    # Count completed position intervals, not winning days. A sparse holdout
    # carries no reliable evidence and receives zero confidence.
    completed_returns: list[float] = []
    open_trade = None
    for idx, position in holdout_positions.items():
        if position and open_trade is None:
            open_trade = 1.0
        if open_trade is not None:
            open_trade *= 1.0 + float(holdout_returns.loc[idx])
        if not position and open_trade is not None:
            completed_returns.append(open_trade - 1.0)
            open_trade = None
    if open_trade is not None:
        completed_returns.append(open_trade - 1.0)
    trade_count = len(completed_returns)
    win_rate = float(sum(value > 0 for value in completed_returns) / len(completed_returns)) if completed_returns else 0.0

    # Confidence is a conservative evidence score, not a probability of profit.
    # Require outperformance and a modest holdout sample before it can add to a
    # recommendation; cap all inputs to avoid one extreme metric dominating.
    excess = total_return - benchmark_return
    confidence = 0.0
    if trade_count >= 3:
        confidence = (
            0.40 * max(0.0, min(1.0, excess / 0.20))
            + 0.30 * max(0.0, min(1.0, (sharpe + 0.5) / 2.0))
            + 0.30 * max(0.0, min(1.0, 1.0 + drawdown / 0.30))
        )
    return {
        "confidence": round(confidence, 4),
        "return_pct": round(total_return * 100.0, 2),
        "benchmark_return_pct": round(benchmark_return * 100.0, 2),
        "excess_return_pct": round(excess * 100.0, 2),
        "win_rate": round(win_rate, 4),
        "max_drawdown_pct": round(drawdown * 100.0, 2),
        "sharpe": round(sharpe, 4),
        "trades": trade_count,
        "sample": "chronological_holdout",
        "reason": (
            f"SMA20/SMA50 holdout return={total_return:.2%}, benchmark={benchmark_return:.2%}, "
            f"max_drawdown={drawdown:.2%}, trades={trade_count}; confidence is not a probability"
        ),
    }
