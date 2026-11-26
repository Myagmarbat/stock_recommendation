from __future__ import annotations


POSITIVE = {"beat", "growth", "raise", "raised", "strong", "upgrade", "profit", "record", "approval", "buyback"}
NEGATIVE = {"miss", "weak", "cut", "cuts", "downgrade", "lawsuit", "probe", "decline", "warning", "bankruptcy"}


def _score_items(items: list[dict], limit: int) -> tuple[float, list[str], list[dict]]:
    headlines = []
    sources = []
    for item in items[:limit]:
        title = str(item.get("title") or "").strip()
        if title:
            headlines.append(title)
            sources.append({
                "title": title,
                "source": item.get("source") or item.get("publisher") or "",
                "published": item.get("published") or item.get("providerPublishTime") or "",
                "url": item.get("link") or item.get("url") or "",
            })
    raw = 0
    for title in headlines:
        low = title.lower()
        raw += sum(1 for word in POSITIVE if word in low)
        raw -= sum(1 for word in NEGATIVE if word in low)
    score = max(-1.0, min(1.0, raw / max(3, len(headlines)))) if headlines else 0.0
    return round(score, 4), headlines, sources


def get_news_summary(news_items: list[dict], reviews: list[dict] | None = None, limit: int = 8) -> dict:
    headlines_score, headlines, news_sources = _score_items(news_items, limit)
    reviews_score, review_headlines, review_sources = _score_items(reviews or [], limit)
    if not headlines and not review_headlines:
        return {
            "score": 0.0,
            "headlines": [],
            "review_headlines": [],
            "sources": [],
            "review_sources": [],
            "summary": "No recent news or review coverage found.",
        }
    # News carries more weight; reviews add a smaller customer-sentiment signal.
    weights = (0.75 if headlines else 0.0, 0.25 if review_headlines else 0.0)
    weight_total = sum(weights)
    score = max(
        -1.0,
        min(1.0, (weights[0] * headlines_score + weights[1] * reviews_score) / weight_total),
    )
    return {
        "score": round(score, 4),
        "headlines": headlines,
        "review_headlines": review_headlines,
        "sources": news_sources,
        "review_sources": review_sources,
        "news_score": headlines_score,
        "review_score": reviews_score,
        "summary": "; ".join(headlines[:3]),
    }

