import httpx
import pytest
from conftest import params

from doctoreto_mcp.search import html_text

pytestmark = pytest.mark.anyio

ARTICLE = "/blog/pill-feet-edema/"


def page(body):
    return lambda request: httpx.Response(200, text=body, headers={"Content-Type": "text/html"})


@pytest.mark.parametrize("text_chars", [0, 120])
async def test_dt_health_articles(client, api, text_chars):
    api["/blog/"] = page(
        '<article class="post-card"><h3 class="post-card__title"><a href="https://example.com/blog/other/">'
        "Off-site</a></h3></article>"
        f'<article class="post-card"><h3 class="post-card__title"><a href="https://doctoreto.com{ARTICLE}">'
        "بهترین قرص برای ورم پا کدام است؟</a></h3>"
        '<p class="post-card__excerpt">A &amp; B</p></article>'
    )
    api[ARTICLE] = page(
        '<div class="post-hero__date wp-block-post-date"><time datetime="2026-10-05T13:00:00+00:00">date</time></div>'
        '<div class="entry-content wp-block-post-content"><figure><p>Podcast</p></figure>'
        '<p>Article body</p></div><footer class="wp-block-drto-post-footer">Unrelated footer</footer>'
    )
    data = (
        await client.call_tool("dt_health_articles", {"query": "فشار خون", "limit": 1, "text_chars": text_chars})
    ).structured_content
    assert api.calls[0].url.host == "doctoreto.com"
    assert params(api.calls[0]) == {"s": ["فشار خون"]}
    assert [r.url.path for r in api.calls] == ["/blog/", ARTICLE]
    a = data["articles"][0]
    assert a["title"] == "بهترین قرص برای ورم پا کدام است؟" and a["published"] == "2026-10-05"
    assert a["url"] == "https://doctoreto.com" + ARTICLE and a["summary"] == "A & B"
    assert a.get("text") == ("Article body" if text_chars else None)


async def test_dt_health_articles_no_results(client, api):
    api["/blog/"] = page("<main><p>هیچ نتیجه‌ای یافت نشد.</p></main>")
    data = (await client.call_tool("dt_health_articles", {"query": "zz"})).structured_content
    assert data == {"articles": []}
    assert len(api.calls) == 1


def test_html_text():
    assert html_text("<p>a&amp;b</p><p>c<br/>d&nbsp;e</p>") == "a&b\nc\nd e"
