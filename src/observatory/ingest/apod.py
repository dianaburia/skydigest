"""Collector for NASA's Astronomy Picture of the Day (APOD).

Fetches today's APOD and upserts it into the articles table.
Idempotent: safe to run repeatedly, will not create duplicates.

Since NASA moved APOD to science.nasa.gov (October 2026), the official API
has been decaying: first it substituted generic site metadata for the real
fields (title "NASA Science", the NASA logo as the image), and since early
December 2026 it fails outright with 503s and timeouts for days at a time
while the APOD page itself stays up. The page is therefore the primary
source for everything — title, photo, explanation, and the day itself —
and the API is only consulted best-effort to fill whatever the page did
not yield (with the known-broken values filtered out).

Page anchors (markup as of December 2026): the day's post is the block
around the unique ``media-detail-hero__description`` paragraph, which
holds the explanation text. The title is the last ``display-48`` heading
before it, the date is printed right after it, and the photo is an asset
under ``.../cds/apod/apod/`` nearby (absent on video days).

The row's url stays the classic dated permalink (apod.nasa.gov/apod/apYYMMDD
.html): the RSS collector also ingests the new science.nasa.gov APOD pages,
so using their URL here would collide with that row (url is unique) and the
insert would silently no-op. Clustering later merges the two copies into one
event, with this row contributing the photo.
"""

import html
import logging
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from observatory.config import get_settings
from observatory.infra.http import get_json, get_text
from observatory.infra.logging_setup import setup_logging
from observatory.repository import Article, insert_article

logger = logging.getLogger(__name__)

APOD_ENDPOINT = "https://api.nasa.gov/planetary/apod"
APOD_PAGE = "https://science.nasa.gov/apod/"

# The API is optional enrichment now, so don't spend the full retry budget
# on it: when it is down (its usual state lately) two attempts are plenty.
_API_ATTEMPTS = 2

# Values the broken API substitutes for the real title and image.
_BROKEN_TITLE = "NASA Science"
_BROKEN_IMAGE_MARKER = "/nasa-logo"

# The post's explanation paragraph: the only element with this class on
# both the landing page and the dated article pages. Everything else is
# located relative to it, because the pages are full of unrelated modules
# (related articles, promos) whose headings and images look similar.
_DESCRIPTION_RE = re.compile(
    r'media-detail-hero__description[^>]*>(?P<body>.*?)</p>', re.S
)
# Candidate titles; the post's own is the LAST one before the description
# (the landing page has an earlier site-wide "Astronomy Picture of the Day"
# h1 with the same class).
_HEADING_RE = re.compile(r'<h[12] class="display-48[^"]*">([^<]+)</h[12]>')
# The day's photo lives under the APOD asset path; unrelated modules use
# other paths, so this alone tells the post's image apart. Video days have
# only an .mp4 under this path and yield no match. The query string only
# carries resize parameters, so it is dropped.
_IMAGE_RE = re.compile(
    r'https://assets\.science\.nasa\.gov/[^"\s?]*/cds/apod/apod/'
    r'[^"\s?]+\.(?:jpg|jpeg|png|gif)',
    re.I,
)
# The post's date, printed as e.g. "December 9, 2026" just after the
# description.
_DATE_RE = re.compile(r"([A-Z][a-z]+)\.?\s+(\d{1,2}),\s+(\d{4})")
# How far around the description anchor the post's own markup extends.
_BLOCK_BEFORE = 8000
_BLOCK_AFTER = 4000

_TAG_RE = re.compile(r"<[^>]+>")
_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


@dataclass
class ApodPage:
    """Fields scraped from the science.nasa.gov APOD page."""

    title: str | None = None
    image_url: str | None = None
    explanation: str | None = None
    page_date: date | None = None


def _clean_text(fragment: str) -> str:
    text = html.unescape(_TAG_RE.sub(" ", fragment))
    return re.sub(r"\s+", " ", text).strip()


def parse_apod_page(page_html: str) -> ApodPage:
    """Extract the day's title, photo URL, explanation, and date from HTML.

    Works on both the landing page and the dated article pages. Returns an
    empty ApodPage when the description anchor is missing (markup changed
    or unrelated HTML); individual fields stay None when not found.
    """
    anchor = _DESCRIPTION_RE.search(page_html)
    if anchor is None:
        return ApodPage()
    parsed = ApodPage()

    explanation = _clean_text(anchor.group("body"))
    explanation = re.sub(r"^Explanation:\s*", "", explanation)
    parsed.explanation = explanation or None

    headings = [
        m for m in _HEADING_RE.finditer(page_html) if m.start() < anchor.start()
    ]
    if headings:
        parsed.title = _clean_text(headings[-1].group(1)) or None

    block_start = max(0, anchor.start() - _BLOCK_BEFORE)
    if m := _IMAGE_RE.search(page_html, block_start, anchor.start()):
        parsed.image_url = m.group(0)

    if m := _DATE_RE.search(page_html, anchor.end(), anchor.end() + _BLOCK_AFTER):
        month = _MONTHS.get(m.group(1).lower())
        if month:
            parsed.page_date = date(int(m.group(3)), month, int(m.group(2)))

    return parsed


def _apod_page_url(day: date) -> str:
    """Build the classic APOD permalink URL for a given date."""
    return f"https://apod.nasa.gov/apod/ap{day.strftime('%y%m%d')}.html"


def _to_utc_midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def _api_day(data: dict[str, Any]) -> date | None:
    try:
        return date.fromisoformat(data["date"])
    except (KeyError, TypeError, ValueError):
        return None


def fetch_apod() -> dict[str, Any] | None:
    """Fetch today's APOD and insert it into the articles table.

    Returns a dict with the resolved fields and ``inserted`` (True if newly
    added, False if already present). Returns None only when neither the
    page nor the API yielded a date to pin the entry to.
    """
    settings = get_settings()
    page = parse_apod_page(get_text(APOD_PAGE) or "")
    data = (
        get_json(
            APOD_ENDPOINT,
            params={"api_key": settings.nasa_api_key},
            attempts=_API_ATTEMPTS,
        )
        or {}
    )
    api_day = _api_day(data)

    day = page.page_date or api_day
    if day is None:
        logger.error("Neither the APOD page nor the API yielded a date")
        return None
    if page.page_date is None:
        # The page could not be dated, so its fields cannot be trusted to
        # belong to the API's day: use the API alone.
        page = ApodPage()
    elif api_day is not None and api_day != day:
        # Around midnight the two sources can show different days; the page
        # is the primary source, so the API's fields are dropped.
        logger.warning(
            "APOD API says %s but the page shows %s; using page fields only",
            api_day,
            day,
        )
        data = {}

    api_title = data.get("title")
    if api_title == _BROKEN_TITLE:
        api_title = None
    title = page.title or api_title or f"Astronomy Picture of the Day, {day}"

    image_url = page.image_url
    if image_url is None and data.get("media_type") == "image":
        api_image = data.get("hdurl") or data.get("url")
        if api_image and _BROKEN_IMAGE_MARKER in api_image:
            api_image = None
        image_url = api_image

    summary = page.explanation or data.get("explanation")

    # Never the science.nasa.gov permalink: the RSS collector may already
    # hold that URL, and a url conflict would silently drop this insert.
    article_url = _apod_page_url(day)

    inserted = insert_article(
        Article(
            source="apod",
            url=article_url,
            title=title,
            summary=summary,
            image_url=image_url,
            published_at=_to_utc_midnight(day),
        )
    )

    logger.info("APOD %s: %s (inserted=%s)", day, title, inserted)
    return {
        "date": day,
        "title": title,
        "url": article_url,
        "image_url": image_url,
        "summary": summary,
        "inserted": inserted,
    }


def main() -> int:
    setup_logging()
    result = fetch_apod()
    if result is None:
        print("Failed to fetch APOD (see errors above).", file=sys.stderr)
        return 1

    summary = (result["summary"] or "").strip()
    preview = summary[:200] + ("..." if len(summary) > 200 else "")

    print()
    print(f"Date:    {result['date']}")
    print(f"Title:   {result['title']}")
    print(f"URL:     {result['url']}")
    print(f"Image:   {result['image_url'] or '—'}")
    print(f"Preview: {preview}")
    print()
    print(f"Inserted new row: {'yes' if result['inserted'] else 'no (already in DB)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
