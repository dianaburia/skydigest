"""Weekly journal issue generation.

Collects the last 7 days of articles, papers, and space-weather aggregates,
builds a numbered source list, and asks Claude to write a magazine issue in
plain English as structured JSON. Every claim must cite source numbers, which
the HTML template (step 7b) later turns into links.
"""

import json
import logging
import re
import sys
from dataclasses import asdict, dataclass
from dataclasses import field as dataclasses_field
from datetime import date, datetime, timezone
from pathlib import Path

import anthropic
from jinja2 import Environment, FileSystemLoader

from observatory.config import get_settings
from observatory.infra.logging_setup import setup_logging
from observatory.rag.clustering import cluster_articles
from observatory.text import clean_text
from observatory.repository import (
    Article,
    Issue,
    Paper,
    SpaceWeatherSummary,
    get_space_weather_summary,
    insert_issue,
    list_recent_articles,
    list_recent_papers,
)

logger = logging.getLogger(__name__)

MODEL = "claude-sonnet-4-6"
MAX_TOKENS = 4096
SNIPPET_LEN = 400
MAX_ARTICLES = 150
MAX_PAPERS = 150

SYSTEM_PROMPT = """\
You are the editor of a popular astronomy magazine. You write for curious
readers with no scientific background: plain English, short sentences, no
jargon (or jargon explained in passing), a warm and slightly playful tone.
You never invent facts: every claim comes from the numbered sources you are
given, and you cite them by number. You respond with valid JSON only."""


CACHE_PATH = Path("output/issue-latest.json")


@dataclass
class AltSource:
    """Another outlet's copy of the same story (one cluster member)."""

    source: str
    title: str
    url: str


@dataclass
class NumberedSource:
    number: int
    kind: str  # 'article' | 'paper'
    source: str  # feed name, 'apod', or 'arxiv'
    title: str
    url: str
    snippet: str
    image_url: str | None = None
    also_covered_by: list[AltSource] = dataclasses_field(default_factory=list)


def _clean_text(raw: str | None, limit: int = SNIPPET_LEN) -> str:
    """Strip HTML and truncate for prompt snippets (shared impl in text.py)."""
    return clean_text(raw, limit=limit)


def _cluster_primary(cluster: list[Article]) -> Article:
    """The member with the most text represents the event (ties: first = newest)."""
    return max(cluster, key=lambda a: len(a.summary or a.content or ""))


def build_sources(
    article_clusters: list[list[Article]], papers: list[Paper]
) -> list[NumberedSource]:
    """Number all sources sequentially: article events first, then papers.

    Each cluster of same-story articles becomes ONE numbered source: the
    primary article carries the text, the rest ride along as
    `also_covered_by` and are rendered as extra links in the issue footer.
    """
    sources: list[NumberedSource] = []
    for cluster in article_clusters:
        primary = _cluster_primary(cluster)
        sources.append(
            NumberedSource(
                number=len(sources) + 1,
                kind="article",
                source=primary.source,
                title=primary.title,
                url=primary.url,
                snippet=_clean_text(primary.summary or primary.content),
                image_url=primary.image_url,
                also_covered_by=[
                    AltSource(source=a.source, title=a.title, url=a.url)
                    for a in cluster
                    if a is not primary
                ],
            )
        )
    for paper in papers:
        sources.append(
            NumberedSource(
                number=len(sources) + 1,
                kind="paper",
                source="arxiv",
                title=paper.title,
                url=paper.url,
                snippet=_clean_text(paper.abstract),
            )
        )
    return sources


def _format_sources_block(sources: list[NumberedSource]) -> str:
    lines = []
    for s in sources:
        covered = (
            f" [also covered by: {', '.join(a.source for a in s.also_covered_by)}]"
            if s.also_covered_by
            else ""
        )
        lines.append(f"[{s.number}] ({s.kind}/{s.source}) {s.title}{covered}\n    {s.snippet}")
    return "\n".join(lines)


def _format_space_weather_block(sw: SpaceWeatherSummary) -> str:
    def fmt(value: float | None, suffix: str = "") -> str:
        return f"{value:.1f}{suffix}" if value is not None else "no data"

    kp_line = f"- Max Kp index this week: {fmt(sw.max_kp)}"
    if sw.max_kp_at is not None:
        kp_line += f" (reached at {sw.max_kp_at:%Y-%m-%d %H:%M} UTC)"
    return "\n".join(
        [
            kp_line,
            f"- 3-hour intervals at storm level (Kp >= 5): {sw.storm_intervals}",
            f"- Solar wind speed: avg {fmt(sw.avg_sw_speed, ' km/s')},"
            f" max {fmt(sw.max_sw_speed, ' km/s')}",
            f"- Strongest southward IMF Bz: {fmt(sw.min_bz, ' nT')}"
            " (negative = magnetosphere 'opens', aurora chances rise)",
        ]
    )


def build_user_prompt(
    sources: list[NumberedSource], sw: SpaceWeatherSummary
) -> str:
    return f"""\
Here is everything collected this week.

=== NUMBERED SOURCES ===
{_format_sources_block(sources)}

=== SPACE WEATHER DATA (measured, not from sources) ===
{_format_space_weather_block(sw)}

=== TASK ===
Write this week's issue of the magazine. Respond with ONLY a JSON object,
no markdown fences, matching exactly this structure:

{{
  "title": "catchy issue title",
  "intro": "2-3 sentence welcome paragraph",
  "main_events": [
    {{"heading": "...", "text": "2-4 sentences", "source_ids": [1, 2]}}
  ],
  "arxiv_picks": [
    {{"heading": "...", "text": "2-4 sentences explaining the paper simply", "source_ids": [3]}}
  ],
  "space_weather_summary": "one paragraph based on the space weather data above",
  "photo_of_week": {{"source_id": 4, "caption": "1-2 sentences about the APOD image"}},
  "suggested_questions": ["short reader question", "..."]
}}

Rules:
- main_events: pick the 3-4 most important stories of the week. Duplicate
  reports are already merged: a source marked [also covered by: ...] is one
  event reported by several outlets — such wide coverage is a strong sign
  the story matters.
- arxiv_picks: pick 2-3 papers (kind=paper) that a general reader would find
  exciting, and explain each in plain words.
- photo_of_week: source_id must point to an APOD source (source=apod).
- suggested_questions: 8-10 short questions (under 90 characters each) that a
  curious reader might ask after reading this issue, answerable from the
  sources above. Vary the topics across the whole issue.
- Every source_id must exist in the numbered list above.
- Plain English, no jargon, friendly tone."""


def _extract_json(text: str) -> dict:
    """Parse the model response, tolerating optional markdown code fences."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


def generate_issue(days: int = 7, until: datetime | None = None) -> dict | None:
    """Generate this week's issue. Returns dict with 'issue' and 'sources', or None.

    ``until`` ends the window in the past instead of now — for regenerating
    an old issue after the data under it was fixed (e.g. a backfill).
    """
    articles = list_recent_articles(days, until)
    papers = list_recent_papers(days, until)
    sw = get_space_weather_summary(days, until)

    if len(articles) > MAX_ARTICLES:
        logger.warning("Capping articles %d -> %d", len(articles), MAX_ARTICLES)
        articles = articles[:MAX_ARTICLES]
    if len(papers) > MAX_PAPERS:
        logger.warning("Capping papers %d -> %d", len(papers), MAX_PAPERS)
        papers = papers[:MAX_PAPERS]

    if not articles and not papers:
        logger.error("Nothing to write about: no articles or papers in the last %d days", days)
        return None

    clusters = cluster_articles(articles)
    merged = len(articles) - len(clusters)
    sources = build_sources(clusters, papers)
    logger.info(
        "Generating issue from %d articles (%d events, %d duplicates merged) + %d papers",
        len(articles),
        len(clusters),
        merged,
        len(papers),
    )

    client = anthropic.Anthropic(api_key=get_settings().anthropic_api_key)
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": build_user_prompt(sources, sw)}],
        )
    except anthropic.APIError as e:
        logger.error("Anthropic API call failed: %s", e)
        return None

    raw = response.content[0].text
    try:
        issue = _extract_json(raw)
    except json.JSONDecodeError as e:
        logger.error("Model did not return valid JSON: %s\nFirst 500 chars: %s", e, raw[:500])
        return None

    logger.info(
        "Issue generated: %s (input tokens=%d, output tokens=%d)",
        issue.get("title", "<untitled>"),
        response.usage.input_tokens,
        response.usage.output_tokens,
    )
    return {"issue": issue, "sources": sources}


def _cited_sources(
    issue: dict, sources: dict[int, NumberedSource]
) -> list[NumberedSource]:
    """Collect the sources actually cited in the issue, sorted by number."""
    cited: set[int] = set()
    for block in issue["main_events"] + issue["arxiv_picks"]:
        cited.update(block["source_ids"])
    cited.add(issue["photo_of_week"]["source_id"])
    return [sources[n] for n in sorted(cited) if n in sources]


def render_html(result: dict, issue_day: date | None = None) -> str:
    """Render the issue to an HTML string (no file I/O). ``issue_day``: the
    date printed on the issue; None means today."""
    env = Environment(loader=FileSystemLoader("templates"), autoescape=True)
    template = env.get_template("journal.html")
    issue = result["issue"]
    sources = {s.number: s for s in result["sources"]}
    html = template.render(
        issue=issue,
        sources=sources,
        issue_date=(issue_day or date.today()).strftime("%B %d, %Y"),
        cited=_cited_sources(issue, sources),
    )
    return html


def save_html(result: dict, issue_day: date | None = None) -> str:
    """Render the issue, store it in the DB, and write the local HTML file.

    The DB row is what the web service serves (separate containers share no
    filesystem in the cloud); the output/ file remains as a local artifact.
    ``issue_day`` dates the issue (None = today); an existing issue on that
    date is overwritten. Returns the file path."""
    issue_day = issue_day or date.today()
    html = render_html(result, issue_day)
    insert_issue(
        Issue(
            issue_date=issue_day,
            title=result["issue"]["title"],
            html=html,
            # .get: tolerate a model response (or old cache) without questions
            suggested_questions=result["issue"].get("suggested_questions", []),
        )
    )
    Path("output").mkdir(exist_ok=True)
    path = Path("output") / f"issue-{issue_day.isoformat()}.html"
    path.write_text(html, encoding="utf-8")
    return str(path)


def _save_cache(result: dict) -> None:
    """Save the generated issue so --reuse can re-render without an API call."""
    CACHE_PATH.parent.mkdir(exist_ok=True)
    payload = {
        "issue": result["issue"],
        "sources": [asdict(s) for s in result["sources"]],
    }
    CACHE_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _load_cache() -> dict | None:
    """Load the last generated issue, or None if there is no cache yet."""
    if not CACHE_PATH.exists():
        return None
    payload = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    sources = []
    for d in payload["sources"]:
        alts = [AltSource(**a) for a in d.pop("also_covered_by", [])]
        sources.append(NumberedSource(**d, also_covered_by=alts))
    return {"issue": payload["issue"], "sources": sources}


def _parse_as_of(argv: list[str]) -> date | None:
    """Extract the day from ``--as-of YYYY-MM-DD``, or None when absent."""
    if "--as-of" not in argv:
        return None
    try:
        return date.fromisoformat(argv[argv.index("--as-of") + 1])
    except (IndexError, ValueError):
        raise SystemExit("Usage: --as-of YYYY-MM-DD")


def main() -> int:
    setup_logging()
    reuse = "--reuse" in sys.argv
    as_of = _parse_as_of(sys.argv)
    # Regenerate a past issue as if run at the end of that day (UTC): the
    # 7-day window ends there instead of now.
    until = (
        datetime(as_of.year, as_of.month, as_of.day, 23, 59, 59, tzinfo=timezone.utc)
        if as_of
        else None
    )
    if reuse:
        result = _load_cache()
        if result is None:
            print("No cached issue found. Run once without --reuse first.", file=sys.stderr)
            return 1
    else:
        result = generate_issue(until=until)
    if result is None:
        print("Failed to generate the issue (see errors above).", file=sys.stderr)
        return 1
    if not reuse:
        _save_cache(result)

    issue = result["issue"]
    sources = {s.number: s for s in result["sources"]}

    def cite(ids: list[int]) -> str:
        return " ".join(f"[{i}]" for i in ids)

    print()
    print("=" * 72)
    print(issue["title"].upper())
    print("=" * 72)
    print()
    print(issue["intro"])
    print()
    print("--- TOP STORIES OF THE WEEK ---")
    for event in issue["main_events"]:
        print(f"\n## {event['heading']} {cite(event['source_ids'])}")
        print(event["text"])
    print()
    print("--- ARXIV IN PLAIN WORDS ---")
    for pick in issue["arxiv_picks"]:
        print(f"\n## {pick['heading']} {cite(pick['source_ids'])}")
        print(pick["text"])
    print()
    print("--- SPACE WEATHER ---")
    print(issue["space_weather_summary"])
    print()
    print("--- PHOTO OF THE WEEK ---")
    photo = issue["photo_of_week"]
    print(f"{photo['caption']} {cite([photo['source_id']])}")
    print()
    print("--- SOURCES CITED ---")
    for s in _cited_sources(issue, sources):
        print(f"[{s.number}] {s.title}\n     {s.url}")

    path = save_html(result, as_of)
    print()
    print(f"HTML saved to: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
