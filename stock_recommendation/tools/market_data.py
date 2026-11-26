from __future__ import annotations

from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote_plus
from xml.etree import ElementTree

import pandas as pd
import requests
import yfinance as yf

from stock_recommendation.config import DEFAULT_UNIVERSE


@dataclass
class MarketData:
    symbol: str
    history: pd.DataFrame
    info: dict
    news: list[dict]
    reviews: list[dict]


def get_stable_universe() -> list[str]:
    return list(DEFAULT_UNIVERSE)


def get_price_history(symbol: str, period: str = "1y") -> pd.DataFrame:
    try:
        hist = yf.Ticker(symbol).history(period=period, interval="1d", auto_adjust=False)
        if hist.empty:
            return pd.DataFrame()
        return hist.dropna(subset=["Close"]).copy()
    except Exception:
        return pd.DataFrame()


def fetch_google_news(query: str, limit: int = 10) -> list[dict]:
    """Fetch recent public headlines from Google News RSS; return empty on outage."""
    url = (
        "https://news.google.com/rss/search?q="
        f"{quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
    )
    try:
        response = requests.get(url, timeout=6, headers={"User-Agent": "stock-recommendation/0.1"})
        response.raise_for_status()
        root = ElementTree.fromstring(response.content)
        items = []
        for item in root.findall("./channel/item")[:limit]:
            title = (item.findtext("title") or "").strip()
            if title:
                items.append({
                    "title": title,
                    "link": (item.findtext("link") or "").strip(),
                    "published": (item.findtext("pubDate") or "").strip(),
                    "source": "Google News RSS",
                })
        return items
    except (requests.RequestException, ElementTree.ParseError, ValueError):
        return []


def get_market_data(symbol: str) -> MarketData:
    ticker = yf.Ticker(symbol)
    try:
        info = ticker.info or {}
    except Exception:
        info = {}
    try:
        news = ticker.news or []
    except Exception:
        news = []
    company_name = str(info.get("shortName") or info.get("longName") or symbol).strip()
    # Both independent RSS searches share a deadline, avoiding two serial waits.
    with ThreadPoolExecutor(max_workers=2) as pool:
        news_future = pool.submit(fetch_google_news, f'"{company_name}" {symbol} company when:30d')
        reviews_future = pool.submit(
            fetch_google_news,
            f'"{company_name}" {symbol} (customer reviews OR product reviews) when:30d',
        )
        web_news = news_future.result()
        reviews = reviews_future.result()
    # Merge web headlines with yfinance's feed and deduplicate by title.
    seen = {str(item.get("title") or "").strip().lower() for item in news}
    for item in web_news:
        title = str(item.get("title") or "").strip()
        if title and title.lower() not in seen:
            news.append(item)
            seen.add(title.lower())
    return MarketData(
        symbol=symbol,
        history=get_price_history(symbol),
        info=info,
        news=news,
        reviews=reviews,
    )
