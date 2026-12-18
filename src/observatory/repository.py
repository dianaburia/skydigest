"""Repository layer: single source of truth for SQL against our tables.

Every module that reads or writes the database goes through functions here.
This keeps SQL in one place, makes typos loud (a missing keyword argument
raises TypeError at the call site rather than a silent bad insert), and
isolates a hypothetical future ORM swap to this single file — collectors
would not change.

Functions own their own connections; callers do not pass cursors.
"""

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime

from psycopg.types.json import Jsonb

from observatory.infra.db import get_conn


@dataclass
class Article:
    source: str
    url: str
    title: str
    summary: str | None = None
    content: str | None = None
    image_url: str | None = None
    published_at: datetime | None = None
    id: int | None = None  # assigned by the database; None until inserted


_INSERT_ARTICLE_SQL = """
    INSERT INTO articles (source, url, title, summary, content, image_url, published_at)
    VALUES (%(source)s, %(url)s, %(title)s, %(summary)s, %(content)s, %(image_url)s, %(published_at)s)
    ON CONFLICT (url) DO NOTHING
"""

_ARTICLE_COLUMNS = "source, url, title, summary, content, image_url, published_at, id"


def insert_articles(articles: list[Article]) -> int:
    """Insert a batch of articles atomically. Returns the count of new rows.

    Rows whose URL already exists are silently skipped (per the UNIQUE
    constraint on articles.url and ON CONFLICT DO NOTHING). All inserts
    share a single connection and transaction.
    """
    if not articles:
        return 0
    total = 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            for article in articles:
                cur.execute(_INSERT_ARTICLE_SQL, asdict(article))
                total += cur.rowcount
    return total


def insert_article(article: Article) -> bool:
    """Insert one article. Returns True if newly added, False on URL conflict."""
    return insert_articles([article]) == 1


@dataclass
class Paper:
    arxiv_id: str
    title: str
    abstract: str
    authors: list[str]
    categories: list[str]
    url: str
    published_at: datetime
    pdf_url: str | None = None
    updated_at: datetime | None = None


_INSERT_PAPER_SQL = """
    INSERT INTO papers (arxiv_id, title, abstract, authors, categories, url, pdf_url, published_at, updated_at)
    VALUES (%(arxiv_id)s, %(title)s, %(abstract)s, %(authors)s, %(categories)s, %(url)s, %(pdf_url)s, %(published_at)s, %(updated_at)s)
    ON CONFLICT (arxiv_id) DO NOTHING
"""


def insert_papers(papers: list[Paper]) -> int:
    """Insert a batch of papers atomically. Returns the count of new rows.

    Rows whose arxiv_id already exists are silently skipped (per the
    PRIMARY KEY on papers.arxiv_id and ON CONFLICT DO NOTHING).
    """
    if not papers:
        return 0
    total = 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            for paper in papers:
                cur.execute(_INSERT_PAPER_SQL, asdict(paper))
                total += cur.rowcount
    return total


def insert_paper(paper: Paper) -> bool:
    """Insert one paper. Returns True if newly added, False on arxiv_id conflict."""
    return insert_papers([paper]) == 1


def list_recent_articles(days: int = 7, until: datetime | None = None) -> list[Article]:
    """Return articles published (or, lacking a date, ingested) in the last N days.

    ``until`` moves the window's end back in time (for regenerating a past
    issue); None means now, with no upper bound — today's behavior.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_ARTICLE_COLUMNS}
                FROM articles
                WHERE COALESCE(published_at, created_at)
                      >= COALESCE(%(until)s, NOW()) - make_interval(days => %(days)s)
                  AND (%(until)s::timestamptz IS NULL
                       OR COALESCE(published_at, created_at) <= %(until)s)
                ORDER BY COALESCE(published_at, created_at) DESC
                """,
                {"days": days, "until": until},
            )
            return [Article(*row) for row in cur.fetchall()]


def list_recent_papers(days: int = 7, until: datetime | None = None) -> list[Paper]:
    """Return papers published in the last N days (ending at ``until``, or now)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT arxiv_id, title, abstract, authors, categories, url,
                       published_at, pdf_url, updated_at
                FROM papers
                WHERE published_at >= COALESCE(%(until)s, NOW()) - make_interval(days => %(days)s)
                  AND (%(until)s::timestamptz IS NULL OR published_at <= %(until)s)
                ORDER BY published_at DESC
                """,
                {"days": days, "until": until},
            )
            return [Paper(*row) for row in cur.fetchall()]


@dataclass
class SpaceWeatherMeasurement:
    ts: datetime
    metric: str  # one of: 'kp', 'sw_speed', 'sw_density', 'bz' (CHECK in schema)
    value: float


_INSERT_MEASUREMENT_SQL = """
    INSERT INTO space_weather (ts, metric, value)
    VALUES (%(ts)s, %(metric)s, %(value)s)
    ON CONFLICT (ts, metric) DO NOTHING
"""


@dataclass
class SpaceWeatherSummary:
    """Weekly aggregate of space-weather metrics for the journal."""

    max_kp: float | None
    max_kp_at: datetime | None
    storm_intervals: int  # count of 3-hour Kp readings >= 5 (storm level G1+)
    avg_sw_speed: float | None
    max_sw_speed: float | None
    min_bz: float | None


def get_space_weather_summary(
    days: int = 7, until: datetime | None = None
) -> SpaceWeatherSummary:
    """Aggregate the last N days of space-weather data for the journal.

    ``until`` moves the window's end back in time (for regenerating a past
    issue); None means now.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH window_data AS (
                    SELECT metric, value, ts FROM space_weather
                    WHERE ts >= COALESCE(%(until)s, NOW()) - make_interval(days => %(days)s)
                      AND (%(until)s::timestamptz IS NULL OR ts <= %(until)s)
                )
                SELECT
                    (SELECT max(value) FROM window_data WHERE metric = 'kp'),
                    (SELECT ts FROM window_data WHERE metric = 'kp'
                     ORDER BY value DESC, ts DESC LIMIT 1),
                    (SELECT count(*) FROM window_data
                     WHERE metric = 'kp' AND value >= 5),
                    (SELECT avg(value) FROM window_data WHERE metric = 'sw_speed'),
                    (SELECT max(value) FROM window_data WHERE metric = 'sw_speed'),
                    (SELECT min(value) FROM window_data WHERE metric = 'bz')
                """,
                {"days": days, "until": until},
            )
            row = cur.fetchone()
            return SpaceWeatherSummary(
                max_kp=row[0],
                max_kp_at=row[1],
                storm_intervals=row[2] or 0,
                avg_sw_speed=row[3],
                max_sw_speed=row[4],
                min_bz=row[5],
            )


def insert_measurements(measurements: list[SpaceWeatherMeasurement]) -> int:
    """Insert a batch of space-weather measurements atomically.

    Returns the count of newly inserted rows. Rows whose (ts, metric) pair
    already exists are silently skipped (per the primary key on the table
    and ON CONFLICT DO NOTHING).
    """
    if not measurements:
        return 0
    total = 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            for m in measurements:
                cur.execute(_INSERT_MEASUREMENT_SQL, asdict(m))
                total += cur.rowcount
    return total


@dataclass
class Chunk:
    doc_type: str  # 'article' | 'paper'
    doc_id: str  # str(articles.id) or papers.arxiv_id
    chunk_index: int
    content: str
    embedding: list[float]


_INSERT_CHUNK_SQL = """
    INSERT INTO chunks (doc_type, doc_id, chunk_index, content, embedding)
    VALUES (%(doc_type)s, %(doc_id)s, %(chunk_index)s, %(content)s, %(embedding)s)
    ON CONFLICT (doc_type, doc_id, chunk_index) DO NOTHING
"""


def insert_chunks(chunks: list[Chunk]) -> int:
    """Insert a batch of chunks atomically. Returns the count of new rows."""
    if not chunks:
        return 0
    total = 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            for chunk in chunks:
                params = asdict(chunk)
                # pgvector accepts a vector literal in its string form '[0.1, 0.2, ...]'
                params["embedding"] = str(chunk.embedding)
                cur.execute(_INSERT_CHUNK_SQL, params)
                total += cur.rowcount
    return total


def list_unindexed_articles() -> list[Article]:
    """Articles that do not have any chunks yet."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_ARTICLE_COLUMNS}
                FROM articles a
                WHERE NOT EXISTS (
                    SELECT 1 FROM chunks c
                    WHERE c.doc_type = 'article' AND c.doc_id = a.id::text
                )
                """
            )
            return [Article(*row) for row in cur.fetchall()]


def list_unindexed_papers() -> list[Paper]:
    """Papers that do not have any chunks yet."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT arxiv_id, title, abstract, authors, categories, url,
                       published_at, pdf_url, updated_at
                FROM papers p
                WHERE NOT EXISTS (
                    SELECT 1 FROM chunks c
                    WHERE c.doc_type = 'paper' AND c.doc_id = p.arxiv_id
                )
                """
            )
            return [Paper(*row) for row in cur.fetchall()]


@dataclass
class Issue:
    issue_date: date
    title: str
    html: str
    # Short reader questions about this issue; the chat rotates them as
    # placeholder suggestions. Empty for issues generated before the feature.
    suggested_questions: list[str] = field(default_factory=list)


@dataclass
class IssueSummary:
    issue_date: date
    title: str


def insert_issue(issue: Issue) -> None:
    """Store a rendered issue; rerunning generation the same day overwrites it."""
    params = asdict(issue)
    # psycopg needs an explicit wrapper to send a Python list as JSONB.
    params["suggested_questions"] = Jsonb(issue.suggested_questions)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO issues (issue_date, title, html, suggested_questions)
                VALUES (%(issue_date)s, %(title)s, %(html)s, %(suggested_questions)s)
                ON CONFLICT (issue_date) DO UPDATE
                    SET title = EXCLUDED.title,
                        html = EXCLUDED.html,
                        suggested_questions = EXCLUDED.suggested_questions
                """,
                params,
            )


def get_latest_issue() -> Issue | None:
    """The most recent issue, or None if nothing has been generated yet."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT issue_date, title, html, suggested_questions
                FROM issues ORDER BY issue_date DESC LIMIT 1
                """
            )
            row = cur.fetchone()
            return Issue(*row) if row else None


def get_latest_suggested_questions() -> list[str]:
    """Suggested reader questions of the most recent issue (may be empty)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT suggested_questions FROM issues ORDER BY issue_date DESC LIMIT 1"
            )
            row = cur.fetchone()
            return row[0] if row else []


def list_issues_without_questions() -> list[Issue]:
    """Issues that have no suggested questions yet (backfill targets)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT issue_date, title, html, suggested_questions
                FROM issues
                WHERE jsonb_array_length(suggested_questions) = 0
                ORDER BY issue_date
                """
            )
            return [Issue(*row) for row in cur.fetchall()]


def set_issue_suggested_questions(issue_date: date, questions: list[str]) -> None:
    """Attach suggested questions to an existing issue (backfill)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE issues SET suggested_questions = %s WHERE issue_date = %s",
                (Jsonb(questions), issue_date),
            )


def list_issues() -> list[IssueSummary]:
    """All issues, newest first, without the heavy html payload."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT issue_date, title FROM issues ORDER BY issue_date DESC"
            )
            return [IssueSummary(*row) for row in cur.fetchall()]


def get_issue(issue_date: date) -> Issue | None:
    """One issue by its date, or None if that date has no issue."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT issue_date, title, html, suggested_questions
                FROM issues WHERE issue_date = %s
                """,
                (issue_date,),
            )
            row = cur.fetchone()
            return Issue(*row) if row else None


@dataclass
class RetrievedChunk:
    doc_type: str  # 'article' | 'paper'
    doc_id: str
    content: str
    score: float  # cosine distance to the query: 0 = identical, lower is better
    title: str
    url: str


def search_chunks(embedding: list[float], limit: int = 8) -> list[RetrievedChunk]:
    """Return the chunks nearest to the given embedding by cosine distance,
    enriched with the owning document's title and url.

    The ORDER BY embedding <=> query + LIMIT shape is exactly what the HNSW
    index (vector_cosine_ops) accelerates: a graph walk instead of a scan.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.doc_type, c.doc_id, c.content,
                       c.embedding <=> %(q)s AS score,
                       COALESCE(a.title, p.title) AS title,
                       COALESCE(a.url, p.url) AS url
                FROM chunks c
                LEFT JOIN articles a ON c.doc_type = 'article' AND a.id::text = c.doc_id
                LEFT JOIN papers  p ON c.doc_type = 'paper'   AND p.arxiv_id = c.doc_id
                ORDER BY c.embedding <=> %(q)s
                LIMIT %(limit)s
                """,
                {"q": str(embedding), "limit": limit},
            )
            return [RetrievedChunk(*row) for row in cur.fetchall()]


@dataclass
class SpaceWeatherStat:
    """Latest value and window extremes for one space-weather metric."""

    metric: str  # 'kp' | 'sw_speed' | 'sw_density' | 'bz'
    latest: float
    latest_ts: datetime
    minimum: float
    maximum: float


def get_space_weather_stats(days: int = 7) -> list[SpaceWeatherStat]:
    """Per-metric summary of the last `days` of space weather.

    The agent's SQL route: questions about current conditions ("what was
    the Kp index this week?") are answered from these numbers directly —
    measurements are never indexed as text, so vector search can't see them.
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT metric,
                   (array_agg(value ORDER BY ts DESC))[1] AS latest,
                   (array_agg(ts    ORDER BY ts DESC))[1] AS latest_ts,
                   MIN(value) AS minimum,
                   MAX(value) AS maximum
            FROM space_weather
            WHERE ts >= NOW() - make_interval(days => %s)
            GROUP BY metric
            ORDER BY metric
            """,
            (days,),
        )
        return [SpaceWeatherStat(*row) for row in cur.fetchall()]


def get_article_embeddings(article_ids: list[int]) -> dict[int, list[float]]:
    """Stored embedding of each article's first chunk, keyed by article id.

    The indexer computes these hourly; reading them back lets the slim
    journal image cluster articles WITHOUT the 2 GB embedding model.
    Articles not indexed yet are simply absent from the result.
    """
    if not article_ids:
        return {}
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT doc_id::int, embedding::text
            FROM chunks
            WHERE doc_type = 'article' AND chunk_index = 0 AND doc_id = ANY(%s)
            """,
            ([str(i) for i in article_ids],),
        )
        return {row[0]: json.loads(row[1]) for row in cur.fetchall()}


def get_article_ids_by_url(urls: list[str]) -> dict[str, int]:
    """Map article urls to their ids (urls missing from the table are absent)."""
    if not urls:
        return {}
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT url, id FROM articles WHERE url = ANY(%s)", (urls,))
        return dict(cur.fetchall())


def doc_in_corpus(doc_type: str, ident: str) -> bool:
    """True if the document exists in this database.

    Articles are identified by url, papers by arxiv_id (stored ids may
    carry a version suffix like 2609.02406v1, so both spellings match).
    Used by the eval runner to skip questions whose gold documents are
    not in the corpus being evaluated, instead of scoring them as misses.
    """
    with get_conn() as conn, conn.cursor() as cur:
        if doc_type == "paper":
            cur.execute(
                "SELECT 1 FROM papers WHERE arxiv_id = %s OR arxiv_id LIKE %s LIMIT 1",
                (ident, ident + "v%"),
            )
        else:
            cur.execute("SELECT 1 FROM articles WHERE url = %s LIMIT 1", (ident,))
        return cur.fetchone() is not None


@dataclass
class AskedQuestion:
    """One real question sent to /ask, with what retrieval returned for it.

    Raw material for growing tests/eval_questions.json: questions are
    reviewed and labeled by a human later, never auto-promoted.
    """

    question: str
    retrieved: list[RetrievedChunk] = field(default_factory=list)


def insert_asked_question(asked: AskedQuestion) -> None:
    """Append one question to the asked_questions log."""
    payload = [
        {
            "doc_type": c.doc_type,
            "doc_id": c.doc_id,
            "url": c.url,
            "title": c.title,
            "score": c.score,
        }
        for c in asked.retrieved
    ]
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO asked_questions (question, retrieved) VALUES (%s, %s)",
            (asked.question, Jsonb(payload)),
        )
