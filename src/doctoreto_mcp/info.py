"""Health magazine (مجله سلامت دکترتو, WordPress) search."""

from __future__ import annotations

import asyncio
import re
from typing import Annotated, Any
from urllib.parse import unquote

from pydantic import Field

from .http import BLOG, ApiError, fetch
from .registry import tool
from .search import clip, fa, html_text


@tool("Health articles")
async def dt_health_articles(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=100,
            description="Persian disease, test or treatment, e.g. 'فشار خون'.",
        ),
    ],
    limit: Annotated[int, Field(ge=1, le=10, description="Max articles.")] = 5,
    text_chars: Annotated[int, Field(ge=0, le=8000, description="Article text characters each; 0 = summary only.")] = 0,
) -> dict[str, Any]:
    """Search Doctoreto's health magazine for background on a condition, test or treatment.

    Returns title, link, the date displayed by the magazine, and a summary. Set text_chars to read the articles.
    The displayed date can reflect an update. Not medical advice.
    """
    page = await fetch(BLOG, {"s": fa(query)}, html_page=True)
    articles = []
    for card in re.findall(r'<article\b[^>]*class="post-card\b[^"]*"[^>]*>(.*?)</article>', page, re.S):
        title = re.search(r'<h3 class="post-card__title[^"]*">\s*<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', card, re.S)
        if not title:
            continue
        url = title[1]
        if not url.startswith(BLOG) or not re.fullmatch(r"[\w\u200c-]+/", unquote(url[len(BLOG) :])):
            continue
        summary = re.search(r'<p class="post-card__excerpt[^"]*"[^>]*>(.*?)</p>', card, re.S)
        articles.append(
            {"title": html_text(title[2]), "url": url, "summary": clip(html_text(summary[1] if summary else ""), 300)}
        )
        if len(articles) == limit:
            break
    return {"articles": await asyncio.gather(*(_article(article, text_chars) for article in articles))}


async def _article(article: dict[str, Any], text_chars: int) -> dict[str, Any]:
    try:
        page = await fetch(article["url"], html_page=True)
    except ApiError:
        return article  # The public search card is still available.
    date = re.search(r'<div class="post-hero__date\b[^"]*">.*?<time datetime="(\d{4}-\d{2}-\d{2})', page, re.S)
    article["published"] = date[1] if date else None
    if text_chars:
        body = re.search(
            r'<div\b[^>]*class="entry-content\b[^"]*"[^>]*>(.*?)<footer class="wp-block-drto-post-footer\b', page, re.S
        )
        if body:
            text = re.sub(r"<(figure|script|style)\b[^>]*>.*?</\1>", "", body[1], flags=re.S)
            article["text"] = clip(html_text(text), text_chars)
    return article
