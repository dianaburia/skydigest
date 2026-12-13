"""Tests for the APOD collector: page parsing and API-fallback logic.

Since late 2026 the NASA APOD API is unreliable (bogus metadata, then
multi-day 503 outages), so the science.nasa.gov page is the primary
source and the API only fills gaps. No network: HTTP and DB calls are
stubbed.
"""

from datetime import date

from observatory.ingest import apod
from observatory.ingest.apod import ApodPage, parse_apod_page

# Trimmed-down real markup from science.nasa.gov (December 2026). The post
# is anchored on the media-detail-hero__description paragraph; the page
# also carries look-alike headings and images from unrelated modules,
# which the parser must ignore.
PAGE_HTML = """
<h1 class="display-48 smd-embed-post__heading">Astronomy Picture of the Day</h1>
<div class="hds-module">
  <img src="https://assets.science.nasa.gov/dynamicimage/assets/science/missions/webb/science/unrelated.jpg">
</div>
<h2 class="display-48 margin-top-0">Carina Nebula &amp; Roman</h2>
<div class="media-detail-hero__media">
  <img src="https://assets.science.nasa.gov/dynamicimage/assets/science/cds/apod/apod/2026/december/Carina_Roman_2000.jpg?w=1280&amp;fit=clip">
</div>
<p class="p-md margin-0 media-detail-hero__description">Explanation:
  How do stars form and die? NASA&#8217;s new <a href="/roman">Roman Space
  Telescope</a> was designed to help answer this question.</p>
<p class="p-sm padding-y-1">December 8, 2026</p>
"""

# A video day: same structure, but the APOD asset is an .mp4, so there is
# no photo to extract.
VIDEO_PAGE_HTML = """
<h2 class="display-48 margin-top-0">Gaia Discovers Exoplanets</h2>
<div class="media-detail-hero__media">
  <source src="https://assets.science.nasa.gov/content/dam/science/cds/apod/apod/2026/december/transits_4K.mp4" type="video/mp4">
</div>
<p class="p-md margin-0 media-detail-hero__description">Explanation: Holiday lights across the Milky Way.</p>
<p class="p-sm padding-y-1">December 9, 2026</p>
"""

API_DATA = {
    "date": "2026-12-08",
    "title": "Carina Nebula Complex",
    "hdurl": "https://apod.nasa.gov/apod/image/2612/Carina_Roman_4096.jpg",
    "url": "https://apod.nasa.gov/apod/image/2612/Carina_Roman_1024.jpg",
    "media_type": "image",
    "explanation": "API explanation text.",
}

BROKEN_API_DATA = {
    "date": "2026-12-08",
    "title": "NASA Science",
    "hdurl": "https://science.nasa.gov/wp-content/themes/nasa-child/assets/images/nasa-logo@2x.png",
    "url": "https://science.nasa.gov/wp-content/themes/nasa-child/assets/images/nasa-logo@2x.png",
    "media_type": "image",
    "explanation": "What spooky nebula is this?",
}


def test_parse_apod_page_extracts_all_fields():
    parsed = parse_apod_page(PAGE_HTML)
    assert parsed.title == "Carina Nebula & Roman"
    assert parsed.image_url == (
        "https://assets.science.nasa.gov/dynamicimage/assets/science/cds/apod/apod/2026/december/Carina_Roman_2000.jpg"
    )
    assert parsed.page_date == date(2026, 12, 8)
    assert parsed.explanation == (
        "How do stars form and die? NASA’s new Roman Space Telescope "
        "was designed to help answer this question."
    )


def test_parse_apod_page_video_day_has_no_image():
    parsed = parse_apod_page(VIDEO_PAGE_HTML)
    assert parsed.image_url is None
    assert parsed.title == "Gaia Discovers Exoplanets"
    assert parsed.page_date == date(2026, 12, 9)


def test_parse_apod_page_unrelated_html_yields_nothing():
    assert parse_apod_page("<html><h2>Other site</h2></html>") == ApodPage()


class _Settings:
    nasa_api_key = "test-key"


def _run_fetch(monkeypatch, api_data, page_html):
    """Run fetch_apod with stubbed HTTP and DB; return the inserted Article."""
    captured = {}

    def fake_insert(article):
        captured["article"] = article
        return True

    monkeypatch.setattr(apod, "get_settings", lambda: _Settings())
    monkeypatch.setattr(apod, "get_json", lambda url, **kw: api_data)
    monkeypatch.setattr(apod, "get_text", lambda url, **kw: page_html)
    monkeypatch.setattr(apod, "insert_article", fake_insert)
    result = apod.fetch_apod()
    assert result is not None
    return captured["article"]


def test_fetch_works_with_api_completely_down(monkeypatch):
    # The December 2026 incident: the API 503s for days while the page is
    # fine — the article must be built from the page alone.
    article = _run_fetch(monkeypatch, None, PAGE_HTML)
    assert article.title == "Carina Nebula & Roman"
    assert "Carina_Roman_2000.jpg" in article.image_url
    assert article.summary.startswith("How do stars form and die?")
    assert article.url == "https://apod.nasa.gov/apod/ap261208.html"


def test_fetch_prefers_page_fields_over_broken_api(monkeypatch):
    article = _run_fetch(monkeypatch, BROKEN_API_DATA, PAGE_HTML)
    assert article.title == "Carina Nebula & Roman"
    assert "Carina_Roman_2000.jpg" in article.image_url
    # The classic dated URL, NOT the science.nasa.gov permalink: that one may
    # already be taken by the RSS collector, which would no-op this insert.
    assert article.url == "https://apod.nasa.gov/apod/ap261208.html"


def test_fetch_api_fills_gaps_the_page_did_not_yield(monkeypatch):
    # Page parse failed entirely (markup changed): the healthy API fields
    # still produce a complete article.
    article = _run_fetch(monkeypatch, API_DATA, "<html>redesigned</html>")
    assert article.title == "Carina Nebula Complex"
    assert article.image_url == API_DATA["hdurl"]
    assert article.summary == "API explanation text."
    assert article.url == "https://apod.nasa.gov/apod/ap261208.html"


def test_fetch_on_date_mismatch_page_wins(monkeypatch):
    # Around midnight the API may already be on the next day: the page is
    # the primary source, so its day and fields are kept and the API's are
    # dropped (no cross-day mixing).
    api_data = dict(API_DATA, date="2026-12-09")
    article = _run_fetch(monkeypatch, api_data, PAGE_HTML)
    assert article.url == "https://apod.nasa.gov/apod/ap261208.html"
    assert article.title == "Carina Nebula & Roman"
    assert article.summary.startswith("How do stars form and die?")


def test_fetch_broken_api_junk_filtered_when_page_unusable(monkeypatch):
    # No usable page + the API's known-broken values: junk title and logo
    # must be replaced by the dated fallback title and no image.
    article = _run_fetch(monkeypatch, BROKEN_API_DATA, "")
    assert article.title == "Astronomy Picture of the Day, 2026-12-08"
    assert article.image_url is None
    assert article.url == "https://apod.nasa.gov/apod/ap261208.html"
