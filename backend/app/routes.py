# app/routes.py
# CHANGELOG:
# - REMOVED ProxyFix import and appcontext_pushed signal that re-wrapped the app.
# - Left everything else intact. We already normalize scheme/host safely in __init__.py.

import sqlite3
import logging
from flask import Blueprint, request, abort, jsonify, render_template, send_from_directory, url_for, redirect
import json
from pathlib import Path, PurePosixPath
# CHANGED: urlencode for the /chapter?... fallback target in chapter_content_page.
from urllib.parse import urlencode, quote
import os
from dotenv import load_dotenv
from markupsafe import escape
import re
import textwrap
import time  # CHANGED: query_log row timestamps
from typing import List, Dict, Tuple
import unicodedata  # NFKC normalization for reflow & highlight
from werkzeug.exceptions import NotFound

from scripts.search import search
from scripts.utils import apply_filters
import nltk

# text search helpers
# CHANGED (2026-07-15): + search_near — new proximity tier between exact and all-words
from scripts.text_search import search_phrase, search_near, search_all_words, search_any_words, STOPWORDS
# NEW (2026-12-13): Savitri Book / Canto / Line references (reader labels,
# search-result labels, /savitri/<book>/<canto>/<line> share links).
from app import savitri_lines

# NLTK data path (unchanged)
nltk.data.path.append('/Users/vbamba/nltk_data')

# ───────────────────────────────
#  App configuration
# ───────────────────────────────
main = Blueprint('main', __name__)

# env + paths
load_dotenv()
BASE_DIR = Path(__file__).resolve().parent.parent
app_logger = logging.getLogger('main')
app_logger.info(f"Base Dir='{BASE_DIR}'")

faiss_index_path   = BASE_DIR / os.getenv('FAISS_INDEX_PATH')
metadata_path      = BASE_DIR / os.getenv('METADATA_PATH')
book_mapping_path  = BASE_DIR / os.getenv('BOOK_MAPPING_PATH')
OUT_BASE           = BASE_DIR / os.getenv('OUT_CHAPTERS_DIR', 'data/out_chapters')
BACKEND_CHAPTER_URL = os.getenv('BACKEND_CHAPTER_URL', '')
DB_PATH = BASE_DIR / os.getenv('CHAPTERS_DB', 'db/chapters.db')
# CHANGED: query_log.db lives next to chapters.db but is a separate SQLite
# file so analytics writes never touch the FTS5 index. Auto-created on
# first request; lives under backend/db/ which is .gitignored.
QUERY_LOG_PATH = BASE_DIR / os.getenv('QUERY_LOG_DB', 'db/query_log.db')
BUILD_VERSION = os.getenv('BUILD_VERSION', 'dev')  # cache-busting for template assets
PDF_DIRECTORY = BASE_DIR / os.getenv('PDF_DIRECTORY', 'pdf')

# CHANGED (2026-08-01): slug → slug redirect map for /read/ URLs that a
# chapters.db rebuild retired. Chapter slugs carry a positional `-2`…`-9` dedup
# suffix, so a re-split can move or delete the URL that held a given passage —
# 404 previously-indexable URLs died in the 2026-06-25 rebuild alone. Those URLs
# are in Google's index and in other people's links; without this map they are
# hard 404s. Regenerate after every rebuild with
# backend/scripts/helpers/build_slug_redirects.py.
SLUG_REDIRECTS_PATH = BASE_DIR / 'app' / 'data' / 'slug_redirects.json'
try:
    SLUG_REDIRECTS: Dict[str, str] = json.loads(
        SLUG_REDIRECTS_PATH.read_text(encoding='utf-8'))
except FileNotFoundError:
    SLUG_REDIRECTS = {}
    app_logger.warning("No slug redirect map at %s — retired /read/ URLs will 404",
                       SLUG_REDIRECTS_PATH)
except (ValueError, OSError) as exc:
    # A malformed map must not take the whole site down; log loudly and serve
    # without redirects (the pre-2026-08 behavior).
    SLUG_REDIRECTS = {}
    app_logger.error("Could not load slug redirect map %s: %s", SLUG_REDIRECTS_PATH, exc)
else:
    app_logger.info("Loaded %d slug redirects from %s",
                    len(SLUG_REDIRECTS), SLUG_REDIRECTS_PATH)

# CHANGED (2026-08-02): secondary → primary map for texts printed in more than
# one volume ("The Divine Body" in both Essays in Philosophy and Yoga and The
# Supramental Manifestation; poems in Collected Poems, Lyrical Poems and The
# Future Poetry; the 11 November 1923 talk twice in Purani's Evening Talks).
# Each copy self-canonicalised, so Google clustered them and chose a
# representative itself — reported as "Duplicate, Google chose different
# canonical than user". Pages listed here point their canonical at the primary
# and drop out of sitemap.xml, which should only list canonical URLs.
# Regenerate with backend/scripts/helpers/build_canonical_overrides.py; the file
# is meant to be hand-editable, since which volume owns a text is an editorial
# call the script can only approximate.
CANONICAL_OVERRIDES_PATH = BASE_DIR / 'app' / 'data' / 'canonical_overrides.json'
try:
    CANONICAL_OVERRIDES: Dict[str, str] = json.loads(
        CANONICAL_OVERRIDES_PATH.read_text(encoding='utf-8'))
except FileNotFoundError:
    CANONICAL_OVERRIDES = {}
except (ValueError, OSError) as exc:
    CANONICAL_OVERRIDES = {}
    app_logger.error("Could not load canonical overrides %s: %s",
                     CANONICAL_OVERRIDES_PATH, exc)
else:
    app_logger.info("Loaded %d canonical overrides from %s",
                    len(CANONICAL_OVERRIDES), CANONICAL_OVERRIDES_PATH)

# CHANGED (2026-08-01): a chapter with less text than this is a fragmentation
# artifact, not a page — 449 of them exist in the current build, some as short as
# a single word. They get <meta name="robots" content="noindex"> and are left out
# of sitemap.xml: hundreds of near-empty pages sharing one template read as
# duplicates of each other to Google, which then picks one canonical for the
# whole set. Measured in plain-text characters (markup stripped).
MIN_INDEXABLE_CHARS = 200
_TAG_RX = re.compile(r'<[^>]+>')   # italic markup etc. — stripped before measuring text
_WS_RX = re.compile(r'\s+')

# CHANGED (2026-08-01): `non_content` alone must not decide indexability. The
# splitter sets it heuristically to catch TOC / Publisher's Note front matter,
# and it misfires on chapters whose text reads list-like — verse references,
# philological root indexes, diary entries. 385 rows carry the flag; 227 hold
# over 1,000 characters and 42 over 20,000, among them Record of Yoga entries of
# 216,000 characters and Isha Upanishad's "Part II — Karmayoga: the Ideal".
# Those are real chapters, and 14VedicAndPhilologicalStudies had 16 of its 45
# freshly-split chapters flagged this way.
#
# Front matter is short by nature, so the flag is only trusted below this
# length. Erring this way leaves a low-value TOC page indexable; erring the
# other way hides an entire chapter.
FRONT_MATTER_MAX_CHARS = 3000


def _is_indexable(plain_len: int, non_content: bool) -> bool:
    """
    Single source of truth for "should this chapter page be in the index".
    sitemap.xml and the noindex tag both derive from it so they cannot disagree —
    listing a noindex page in the sitemap is a contradictory signal to crawlers.
    """
    if plain_len < MIN_INDEXABLE_CHARS:
        return False                      # fragmentation artifact, not a page
    if non_content and plain_len < FRONT_MATTER_MAX_CHARS:
        return False                      # genuine front matter
    return True


# ──────────────────────────────────────────────────────────────────────
# Query logging — lightweight per-request append for /query_stats CLI
# ──────────────────────────────────────────────────────────────────────
# CHANGED: search endpoints append one row per request to query_log.db so
# backend/scripts/helpers/query_stats.py can produce top-queries and
# zero-result reports without scraping nginx logs. Best-effort: any error
# during logging is warned and swallowed so analytics never breaks search.

def _ensure_query_log_schema() -> None:
    """Create the query_log table + indexes if missing. Idempotent."""
    conn = sqlite3.connect(str(QUERY_LOG_PATH))
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS query_log (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                ts           INTEGER NOT NULL,
                endpoint     TEXT    NOT NULL,
                query        TEXT    NOT NULL,
                result_count INTEGER NOT NULL,
                mode         TEXT,
                filters      TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS query_log_ts_idx ON query_log(ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS query_log_query_idx ON query_log(query)")
        conn.commit()
    finally:
        conn.close()


def _log_query(endpoint: str, query: str, result_count: int,
               mode: str = '', filters: dict = None) -> None:
    """Append one row to query_log. Swallows all errors."""
    try:
        conn = sqlite3.connect(str(QUERY_LOG_PATH))
        try:
            conn.execute(
                "INSERT INTO query_log (ts, endpoint, query, result_count, mode, filters)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (int(time.time()), endpoint, query, result_count, mode,
                 json.dumps(filters) if filters else ''),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        # CHANGED: never let logging failure break search. Warn so we know
        # if the file is unwritable, but the request still returns 200.
        app_logger.warning("query_log write failed: %s", exc)


try:
    _ensure_query_log_schema()
except Exception as exc:
    app_logger.warning("Could not init query_log schema: %s", exc)


# CHANGED: browser-viewable stats endpoint backing query_log.db. Mirrors the
# CLI in backend/scripts/helpers/query_stats.py so we don't need SSH+sqlite
# to spot-check traffic. Gated by ADMIN_TOKEN env var because the log
# contains user queries (not public).
@main.route('/api/admin/query_stats', methods=['GET'])
def query_stats_api():
    expected = os.getenv('ADMIN_TOKEN', '').strip()
    if not expected:
        # Why: refuse to serve if no token is configured — fail closed, not
        # open. Operator must set ADMIN_TOKEN in the gunicorn unit / .env.
        abort(503, description='ADMIN_TOKEN not configured on server')
    supplied = (request.args.get('token')
                or request.headers.get('X-Admin-Token', '')).strip()
    if supplied != expected:
        abort(403)

    try:
        days = max(1, min(365, int(request.args.get('days', 7))))
    except ValueError:
        days = 7
    try:
        top = max(1, min(100, int(request.args.get('top', 20))))
    except ValueError:
        top = 20
    fmt = request.args.get('format', 'html').lower()

    cutoff = int(time.time()) - days * 86400
    conn = sqlite3.connect(str(QUERY_LOG_PATH))
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM query_log WHERE ts >= ?", (cutoff,)
        ).fetchone()[0]
        all_time, first_ts = conn.execute(
            "SELECT COUNT(*), MIN(ts) FROM query_log"
        ).fetchone()
        by_endpoint = conn.execute(
            "SELECT endpoint, COUNT(*) FROM query_log WHERE ts >= ?"
            " GROUP BY endpoint ORDER BY 2 DESC", (cutoff,)
        ).fetchall()
        by_mode = conn.execute(
            "SELECT endpoint, COALESCE(mode,''), COUNT(*) FROM query_log"
            " WHERE ts >= ? GROUP BY endpoint, mode ORDER BY endpoint, 3 DESC",
            (cutoff,)
        ).fetchall()
        top_queries = conn.execute(
            "SELECT query, COUNT(*) AS n, ROUND(AVG(result_count),1)"
            "  FROM query_log WHERE ts >= ? GROUP BY query"
            "  ORDER BY n DESC LIMIT ?", (cutoff, top)
        ).fetchall()
        zero_queries = conn.execute(
            "SELECT query, COUNT(*) AS n FROM query_log"
            "  WHERE ts >= ? AND result_count = 0 GROUP BY query"
            "  ORDER BY n DESC LIMIT ?", (cutoff, top)
        ).fetchall()
        recent = conn.execute(
            "SELECT ts, endpoint, query, result_count, COALESCE(mode,'')"
            "  FROM query_log ORDER BY id DESC LIMIT 50"
        ).fetchall()
    finally:
        conn.close()

    if fmt == 'json':
        return jsonify({
            'all_time': all_time, 'first_ts': first_ts,
            'window_days': days, 'window_count': total,
            'by_endpoint': by_endpoint, 'by_mode': by_mode,
            'top_queries': top_queries, 'zero_queries': zero_queries,
            'recent': recent,
        })

    # Minimal HTML — no template needed.
    from datetime import datetime, timezone

    def _fmt_ts(ts):
        return datetime.fromtimestamp(ts, tz=timezone.utc) \
            .astimezone().strftime('%Y-%m-%d %H:%M')

    first_str = _fmt_ts(first_ts).split(' ')[0] if first_ts else '—'

    def _row(cells):
        return '<tr>' + ''.join(f'<td>{escape(str(c))}</td>' for c in cells) + '</tr>'

    parts = [
        '<!doctype html><meta charset="utf-8"><title>query stats</title>',
        '<style>body{font-family:system-ui,sans-serif;max-width:900px;'
        'margin:2em auto;padding:0 1em;color:#222}'
        'h1{font-size:1.3em}h2{font-size:1.05em;margin-top:1.8em;'
        'border-bottom:1px solid #ddd;padding-bottom:.3em}'
        'table{border-collapse:collapse;width:100%;font-size:.92em}'
        'td,th{padding:.3em .6em;border-bottom:1px solid #eee;text-align:left;'
        'vertical-align:top}td:first-child{white-space:nowrap}'
        '.num{text-align:right;font-variant-numeric:tabular-nums}'
        'form{margin:1em 0;font-size:.9em}.kpi{font-size:1.6em;font-weight:600}'
        '.muted{color:#666;font-size:.9em}</style>',
        f'<h1>Search query stats</h1>',
        f'<div class="kpi">{all_time:,} <span class="muted">all-time queries '
        f'(since {first_str})</span></div>',
        f'<div class="kpi">{total:,} <span class="muted">in last {days} day(s)'
        f'</span></div>',
        '<form method="get">'
        f'<input type="hidden" name="token" value="{escape(supplied)}">'
        f'days <input name="days" value="{days}" size="4"> '
        f'top <input name="top" value="{top}" size="4"> '
        '<button>refresh</button> '
        f'<a href="?token={escape(supplied)}&days={days}&top={top}&format=json">json</a>'
        '</form>',
        '<h2>By endpoint</h2><table>',
        ''.join(_row([e, f'{n:,}']) for e, n in by_endpoint),
        '</table>',
        '<h2>By mode</h2><table>',
        ''.join(_row([e, m or '—', f'{n:,}']) for e, m, n in by_mode),
        '</table>',
        f'<h2>Top {top} queries</h2><table>',
        ''.join(_row([n, f'avg={avg}', q]) for q, n, avg in top_queries),
        '</table>',
        f'<h2>Top {top} zero-result queries</h2><table>',
        (''.join(_row([n, q]) for q, n in zero_queries)
         or '<tr><td class="muted">none</td></tr>'),
        '</table>',
        '<h2>Recent 50</h2><table>',
        ''.join(_row([_fmt_ts(ts), endpoint, mode, rc, q])
                for ts, endpoint, q, rc, mode in recent),
        '</table>',
    ]
    return ''.join(parts)


def _get_int_env(name: str, default: int, minimum: int) -> int:
    raw_value = os.getenv(name)
    try:
        value = int(raw_value) if raw_value is not None else default
    except ValueError:
        app_logger.warning("Invalid integer for %s=%r; using %s", name, raw_value, default)
        value = default
    return max(minimum, value)

MAX_QUERY_LENGTH = _get_int_env('API_MAX_QUERY_LENGTH', 500, 1)
SEARCH_MAX_TOP_K = _get_int_env('SEARCH_MAX_TOP_K', 100, 1)
TEXT_SEARCH_MAX_LIMIT = _get_int_env('TEXT_SEARCH_MAX_LIMIT', 200, 1)
DEFAULT_SEARCH_TOP_K = min(100, SEARCH_MAX_TOP_K)
DEFAULT_TEXT_SEARCH_LIMIT = min(10, TEXT_SEARCH_MAX_LIMIT)
ALLOWED_SEARCH_TYPES = {'all', 'exact', 'all_words', 'semantic'}
ALLOWED_TEXT_SEARCH_MODES = {'all', 'exact', 'all_words'}

# ──────────────────────────────────────────────────────────────────────
# Reflow configuration (env-driven)
# ──────────────────────────────────────────────────────────────────────
REFLOW_MODE = os.getenv('REFLOW_MODE', 'auto').lower()
_allow_raw  = os.getenv('REFLOW_ALLOW_RE', '')
# CHANGED (2026-04-20): was r'(?i)\bSavitri\b'. Word boundaries do not exist
# between a digit and a letter, so the old default silently failed to match
# book folder '33-34Savitri' — reflow then joined verse lines into prose
# paragraphs. Plain (?i)Savitri catches all Savitri folders.
# CHANGED (2026-05-17): bare (?i)Savitri also matched 'Letters-on-Savitri',
# which IS prose (with embedded verse quotes) and must be reflowed; without
# reflow the file was text-wrapped at width=100 and ChapterPage joined those
# wrapped chunks with <br/>, producing double line breaks and splitting our
# verse-recovery <br/> markers (see scripts/helpers/recover_letters_verse_breaks.py).
# Match only the actual Savitri verse folder by name.
_deny_raw   = os.getenv('REFLOW_DENY_RE', r'(?i)33-34Savitri')
# CHANGED (2026-08-09): new REFLOW_FORCE_RE — a book-folder allowlist that is
# consulted BEFORE the poetry heuristic, so it can rescue prose that
# _looks_like_poetry() false-positives on. REFLOW_ALLOW_RE cannot do this: it
# is only reached after the poetry check has already returned False.
# Needed for New-Correspondences-of-the-Mother, whose letters are prose but
# trip the heuristic — the print edition sets the Mother's replies on a narrow
# measure (short_ratio 0.68) and separates each letter/reply/date/asterisk
# with a blank line (stanza_density 0.39). With reflow off, ChapterPage joins
# the server's textwrap(100) chunks with <br/>, pinning breaks that match
# neither the PDF nor the viewport.
# Deliberately a separate knob rather than reordering ALLOW above the poetry
# check: that reorder flips 508 sections across 38 books (mostly short Agenda
# and Evening Talks sections that the heuristic misreads as verse purely
# because they are short). That is a real but distinct bug — fixing it needs
# its own pass with sampling, not a side effect of this one. This knob changes
# 14 sections, all in the two books named.
# CHANGED (2026-08-13): added (?i)Agenda. The Agenda volumes are conversation
# transcripts and are already in REFLOW_ALLOW_RE (i.e. the config already
# declares them prose), but 415 of their 3,020 sections were still rendering
# unreflowed because _looks_like_poetry() misfires on them in two ways:
#   - 2-line sections, which cannot fail the test (one <=55-char line gives
#     short_ratio 1.00 vs the 0.60 threshold; one trailing blank gives
#     stanza_density 0.33 vs the 0.10 threshold);
#   - dialogue-heavy sections where one- and two-word lines (speech fragments
#     and stage directions, several at 85-90% of all lines) outnumber real
#     prose lines, so short_ratio clears 0.60 on extraction noise.
# In both cases the line breaks are artifacts, not verse, so joining them is
# a repair. This takes Agenda from 86.3% to 100% self-consistent.
# Deliberately NOT forced here: Companion-to-Hymns-to-the-Mystic-Fire (19
# sections), Nolini-On-Savitri and Seer-Poets. Those carry real Vedic/poetic
# verse whose line breaks are meaningful, and reflow would destroy them. They
# need per-book review, not a blanket force.
# CHANGED (2026-11-20): added (?i)Questions-and-Answers-1929-31. Its 10
# Dhammapada commentary sections (The Flowers, The Fool, …, The Brahmin) open
# with the verse text, which the splitter joined into ~1,000-char lines. Those
# push the auto heuristic's avg_len over 100 (The Fool: 120; 56 without them),
# so the whole section — including Mother's prose commentary — rendered with
# the PDF's hard line breaks and merged paragraphs. No section in this book is
# real verse, so forcing reflow is safe.
# CHANGED (2026-11-21): widened to (?i)Questions-and-Answers (all of CWM
# Vols 3–9). Vol 9 had the same failure in 5 sections (27 Mar 1957, 3 Apr
# 1957, 12 Mar 1958, 18 Jun 1958, 5 Nov 1958): each opens with a long Sri
# Aurobindo quote joined into 1,500+ char lines. Every other section in
# Vols 4–9 already reflowed, so the wider pattern changes only those 5.
# CHANGED (2026-11-21): added (?i)Prayers-and-Meditations (CWM Vol 1). 162 of
# its 316 sections tripped _looks_like_poetry() — the prayers are short and
# blank-line separated — so prose prayers kept the PDF's line breaks. The
# trailing "Oh, …!" invocation lines still stay separate (each ends a
# sentence). NOT forced: On Education, Words of the Mother I–III, Words of
# Long Ago, Some/More Answers — reflow would glue their ALL-CAPS titles onto
# the following text (see BACKLOG "E — ALL-CAPS titles glued").
_force_raw  = os.getenv('REFLOW_FORCE_RE', r'(?i)New-Correspondences,(?i)Agenda,(?i)Questions-and-Answers,(?i)Prayers-and-Meditations')

def _compile_list(patterns_raw: str):
    pats = []
    for part in (patterns_raw or '').split(','):
        part = part.strip()
        if not part:
            continue
        try:
            if not part.startswith('(?i)'):
                part = '(?i)' + part
            pats.append(re.compile(part))
        except re.error as e:
            app_logger.warning("Invalid regex in REFLOW_*_RE: %r (%s)", part, e)
    return pats

REFLOW_ALLOW_PATTERNS = _compile_list(_allow_raw)
REFLOW_DENY_PATTERNS  = _compile_list(_deny_raw)
# CHANGED (2026-08-09): compile the new force list (see _force_raw above).
REFLOW_FORCE_PATTERNS = _compile_list(_force_raw)

app_logger.info("Reflow mode=%s allow=%s deny=%s force=%s", REFLOW_MODE, _allow_raw or '-', _deny_raw or '-', _force_raw or '-')
app_logger.info(f"Faiss Index Path='{faiss_index_path}'")

for pth, name in [(faiss_index_path, "FAISS index"),
                  (metadata_path, "metadata"),
                  (book_mapping_path, "book mapping")]:
    if not pth.exists():
        app_logger.error(f"{name} file not found at '{pth}'")
        raise FileNotFoundError(f"{name} file not found at '{pth}'")

# CHANGED (2026-07-11): PDF subfolders now come from an explicit "folder" tag
# in book_mapping.json instead of being derived from the author field. The
# author field is now a human-readable display name (e.g. "Kishor Gandhi"),
# which no longer matches the on-disk subfolder slug (kishore-gandhi), so
# deriving paths from it broke Disciples PDF links. Loaded once at startup;
# the mapping only changes alongside a rebuild + restart.
# CHANGED (2026-12-25): the author names shown to readers come from the same
# file, so correcting a name needs only a restart, not a chapters.db rebuild
# (the database's author column keeps the name as of the last rebuild).
try:
    with open(book_mapping_path, 'r', encoding='utf-8') as _f:
        _book_mapping = json.load(_f)
    _PDF_FOLDER_BY_FILE = {
        fname: info['folder']
        for fname, info in _book_mapping.items()
        if info.get('folder')
    }
    _AUTHOR_BY_FILE = {
        fname: info['author']
        for fname, info in _book_mapping.items()
        if info.get('author')
    }
except Exception as _e:
    app_logger.error("Could not load book mapping: %s", _e)
    _PDF_FOLDER_BY_FILE = {}
    _AUTHOR_BY_FILE = {}

# NEW (2026-12-25): author line for the reading page. Only disciples' books
# need one (elsewhere the author is Sri Aurobindo or the Mother), and "Various"
# tells the reader nothing.
def _byline(collection: str, pdf_fname: str) -> str:
    author = _AUTHOR_BY_FILE.get(pdf_fname, '')
    return author if collection == 'disciples' and author != 'Various' else ''

def _pdf_rel_path(collection_folder: str, pdf_fname: str) -> str:
    """Path under pdf/ for a source PDF: <collection>[/<folder tag>]/<file>."""
    sub = _PDF_FOLDER_BY_FILE.get(pdf_fname, '')
    if sub:
        return f"{collection_folder}/{sub}/{pdf_fname}"
    return f"{collection_folder}/{pdf_fname}"

def _validate_query_arg(arg_name: str = 'query'):
    query = request.args.get(arg_name, '').strip()
    if not query:
        return None, 'query parameter is required'
    if len(query) > MAX_QUERY_LENGTH:
        return None, f'query must be at most {MAX_QUERY_LENGTH} characters'
    return query, None

def _parse_bounded_int_arg(arg_name: str, default: int, minimum: int, maximum: int):
    raw_value = request.args.get(arg_name)
    if raw_value in (None, ''):
        return default, None
    try:
        value = int(raw_value)
    except ValueError:
        return None, f'{arg_name} must be an integer between {minimum} and {maximum}'
    if value < minimum or value > maximum:
        return None, f'{arg_name} must be between {minimum} and {maximum}'
    return value, None

def _normalize_pdf_request_path(filename: str):
    candidate = PurePosixPath(filename)
    if not filename or candidate.is_absolute() or candidate.suffix.lower() != '.pdf':
        return None
    parts = candidate.parts
    if not parts or any(part in {'', '.', '..'} for part in parts):
        return None
    return candidate.as_posix()

@main.route('/api/pdfs/<path:filename>', methods=['GET'])
def serve_pdf(filename):
    safe_filename = _normalize_pdf_request_path(filename)
    if safe_filename is None:
        app_logger.warning("Rejected PDF request for invalid path %r", filename)
        return jsonify({'error': 'File not found.'}), 404

    app_logger.info("Serving PDF %r from %s", safe_filename, PDF_DIRECTORY)
    try:
        return send_from_directory(PDF_DIRECTORY, safe_filename, as_attachment=False)
    except (FileNotFoundError, NotFound):
        app_logger.error("PDF not found: %r", safe_filename)
        return jsonify({'error': 'File not found.'}), 404

# ──────────────────────────────────────────────────────────────────────
# PDF deep-link: open the PDF on the page the search hit is actually on
# ──────────────────────────────────────────────────────────────────────
# CHANGED (2026-07-31): the "PDF" button on a search result linked to the
# chapter's start_page, so on a long chapter the reader landed pages away from
# the text they searched for. Reported case: "still the union comes about" sits
# on PDF page 509 of The Secret of the Veda, but the link opened page 485 — the
# chapter's first page, 24 pages earlier. Measured across the corpus: 40% of
# chapters are a single page (always correct, which is why this hid in casual
# use), but 60% span more, 25% span >5 pages and 3% span >20.
#
# Resolved on demand rather than precomputed: the chapter's page range is
# already in chapters.db, so only those pages are scanned (~90ms for a 44-page
# chapter) and nothing is spent until the reader clicks through. Precomputing
# would mean shipping a second copy of the corpus text; the PDFs are already on
# disk here. PyMuPDF is imported lazily and EVERY failure path falls back to
# start_page, so if the library is missing the button behaves exactly as before.
_PDF_PAGE_SCAN_LIMIT = 250   # guard against a pathological chapter range

def _norm_pdf_text(s: str) -> str:
    """Fold PDF text and the query into one comparable form. Dropping every
    non-alphanumeric character also absorbs the three things that otherwise
    break matching in these TeX-set PDFs: line-break hyphenation ("un-\\nion"),
    ligatures (ﬁ vs fi), and stranded combining accents."""
    s = unicodedata.normalize('NFKD', s or '')
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]', '', s.lower())

def _resolve_pdf_match_page(pdf_abs_path, start_page, end_page, query):
    """Best 1-based PDF page for `query` within [start_page, end_page].

    Falls back to start_page whenever the text can't be located, so the result
    is never worse than the old behaviour.
    """
    needle = _norm_pdf_text(query)
    if not needle:
        return start_page
    try:
        import fitz  # PyMuPDF — optional at runtime; absent => old behaviour
    except Exception:
        app_logger.info("PDF page resolve skipped: PyMuPDF unavailable")
        return start_page

    doc = None
    try:
        doc = fitz.open(pdf_abs_path)
        first = max(0, int(start_page) - 1)
        last_req = int(end_page or start_page) - 1
        last = min(doc.page_count - 1, max(first, last_req))
        last = min(last, first + _PDF_PAGE_SCAN_LIMIT - 1)
        if first > last:
            return start_page

        pages = []
        for i in range(first, last + 1):
            try:
                pages.append(_norm_pdf_text(doc.load_page(i).get_text()))
            except Exception:
                pages.append('')

        # 1) whole phrase on one page — the common case
        for off, text in enumerate(pages):
            if needle in text:
                return first + off + 1

        # 2) phrase straddling a page break: land on the page it starts on
        for off in range(len(pages) - 1):
            if needle in pages[off] + pages[off + 1]:
                return first + off + 1

        # 3) terms not contiguous (search_type=all/any, or an FTS stem match):
        #    pick the page carrying the most distinct query terms.
        terms = set()
        for word in re.findall(r"[^\W\d_]+", query, flags=re.UNICODE):
            t = _norm_pdf_text(word)
            if len(t) >= 4 and t not in _PDF_MATCH_STOPWORDS:
                terms.add(t)
        if terms:
            best_off, best_score = None, 0
            for off, text in enumerate(pages):
                score = sum(1 for t in terms if t in text)
                if score > best_score:
                    best_off, best_score = off, score
            # require a real signal, not one incidental word
            if best_off is not None and best_score >= max(2, (len(terms) + 1) // 2):
                return first + best_off + 1

        return start_page
    except Exception as exc:
        app_logger.warning("PDF page resolve failed for %s: %s", pdf_abs_path, exc)
        return start_page
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass

_PDF_MATCH_STOPWORDS = {_norm_pdf_text(w) for w in STOPWORDS} if STOPWORDS else set()


@main.route('/api/pdf_page', methods=['GET'])
def pdf_page():
    """Redirect to the PDF viewer at the page where `query` actually occurs
    within the given chapter, instead of the chapter's first page."""
    collection = request.args.get('collection_folder', '').strip()
    book_folder = request.args.get('book_folder', '').strip()
    section_filename = request.args.get('section_filename', '').strip()
    query = request.args.get('query', '')[:MAX_QUERY_LENGTH]

    if not (collection and book_folder and section_filename):
        return jsonify({'error': 'collection_folder, book_folder and section_filename are required'}), 400

    conn = sqlite3.connect(str(DB_PATH))
    try:
        row = conn.execute(
            """SELECT pdf_file, start_page, end_page FROM chapters
                WHERE collection_folder = ? AND book_folder = ? AND section_filename = ?
                LIMIT 1""",
            (collection, book_folder, section_filename)
        ).fetchone()
    finally:
        conn.close()

    if not row or not row[0]:
        return jsonify({'error': 'chapter not found'}), 404
    pdf_file, start_page, end_page = row

    def _as_int(v, default=None):
        try:
            return int(str(v).strip())
        except (TypeError, ValueError):
            return default

    start_page = _as_int(start_page)
    if start_page is None:
        return jsonify({'error': 'chapter has no page reference'}), 404
    end_page = _as_int(end_page, start_page)

    rel = _pdf_rel_path(collection, pdf_file)
    safe_rel = _normalize_pdf_request_path(rel)
    if safe_rel is None:
        return jsonify({'error': 'File not found.'}), 404

    page = start_page
    abs_path = PDF_DIRECTORY / safe_rel
    if os.path.exists(abs_path):
        page = _resolve_pdf_match_page(abs_path, start_page, end_page, query)
    else:
        app_logger.warning("PDF missing on disk, using start_page: %s", abs_path)

    pdf_url = url_for('main.serve_pdf', filename=safe_rel)
    return redirect(f"/viewer?file={quote(pdf_url, safe='')}&page={page}", code=302)


@main.route('/api/filters', methods=['GET'])
def get_filters():
    app_logger.info("Fetching filters")
    try:
        with open(book_mapping_path, 'r', encoding='utf-8') as f:
            book_mapping = json.load(f)
    except Exception as e:
        app_logger.error(f"Error loading book mapping: {e}")
        return jsonify({"error": "Internal Server Error"}), 500

    # CHANGED (2026-12-25): offer only books that are in chapters.db. The mapping
    # also lists books not yet on the site, and choosing one found nothing.
    conn = sqlite3.connect(str(DB_PATH))
    try:
        on_site = {r[0] for r in conn.execute("SELECT DISTINCT pdf_file FROM chapters")}
    finally:
        conn.close()
    book_mapping = {f: info for f, info in book_mapping.items() if f in on_site}

    # CHANGED (2026-07-11): added Compilations (and Agenda, which was
    # previously unlisted and sorted last implicitly) to the shelf order.
    group_order = ["CWSA", "CWM", "Agenda", "Compilations", "Disciples"]
    groups = sorted(
        {info['group'] for info in book_mapping.values()},
        key=lambda g: group_order.index(g) if g in group_order else len(group_order)
    )
    book_titles_by_group = {
        grp: sorted([info['book_title']
                     for info in book_mapping.values()
                     if info['group'] == grp])
        for grp in groups
    }
    all_books_sorted = [t for grp in groups for t in book_titles_by_group[grp]]

    app_logger.info("Filters fetched successfully")
    return jsonify({
        "authors": sorted({info['author'] for info in book_mapping.values()}),
        "groups": groups,
        "book_titles": all_books_sorted,
        "book_titles_by_group": book_titles_by_group,
        # NEW (2026-12-25): title -> author, disciples' books only, so the
        # book filter can show who wrote each one.
        "book_bylines": {info['book_title']: _byline('disciples', fname)
                         for fname, info in book_mapping.items()
                         if info['group'] == 'Disciples' and _byline('disciples', fname)},
    })

@main.route('/api/search', methods=['GET'])
def search_api():
    query, error = _validate_query_arg()
    if error:
        return jsonify({"error": error}), 400

    top_k, error = _parse_bounded_int_arg('top_k', DEFAULT_SEARCH_TOP_K, 1, SEARCH_MAX_TOP_K)
    if error:
        return jsonify({"error": error}), 400

    search_type = request.args.get('search_type', 'all').lower()
    if search_type not in ALLOWED_SEARCH_TYPES:
        allowed = ', '.join(sorted(ALLOWED_SEARCH_TYPES))
        return jsonify({"error": f"search_type must be one of: {allowed}"}), 400

    filters = {
        'author': request.args.get('author', ''),
        'group': request.args.get('group', ''),
        'book_title': request.args.get('book_title', '')
    }
    filters = {k: v for k, v in filters.items() if v}

    app_logger.info(
        "Received search request: query=%r filters=%s top_k=%s search_type=%s",
        query,
        filters,
        top_k,
        search_type,
    )

    try:
        results = search(
            query=query,
            index_path=str(faiss_index_path),
            metadata_path=str(metadata_path),
            top_k=top_k,
            filters=filters,
            search_type=search_type
        )
    except Exception as e:
        app_logger.error(f"Error during semantic search: {e}", exc_info=True)
        return jsonify({"error": "Internal Server Error"}), 500

    group_counts = {}
    for r in results:
        grp = r.get('group', 'Unknown')
        group_counts[grp] = group_counts.get(grp, 0) + 1

    # CHANGED: log query for /query_stats CLI. Endpoint label is
    # 'semantic_search' to distinguish from the FTS path on /api/text_search.
    _log_query('semantic_search', query, len(results),
               mode=search_type, filters=filters)
    return jsonify({"results": results, "group_counts": group_counts}), 200

@main.route('/api/text_search', methods=['GET'])
def text_search_api():
    q, error = _validate_query_arg()
    if error:
        return jsonify({'error': error}), 400

    mode = request.args.get('mode', 'all').lower()
    if mode not in ALLOWED_TEXT_SEARCH_MODES:
        allowed = ', '.join(sorted(ALLOWED_TEXT_SEARCH_MODES))
        return jsonify({'error': f'mode must be one of: {allowed}'}), 400

    limit, error = _parse_bounded_int_arg('limit', DEFAULT_TEXT_SEARCH_LIMIT, 1, TEXT_SEARCH_MAX_LIMIT)
    if error:
        return jsonify({'error': error}), 400

    filters = {
        'author': request.args.get('author', ''),
        'group': request.args.get('group', ''),
        'book_title': request.args.get('book_title', ''),
    }
    filters = {k: v for k, v in filters.items() if v}

    try:
        exact = search_phrase(q, limit, filters)
        if mode == 'exact' or len(exact) >= limit:
            buckets = [exact]
        else:
            # CHANGED (2026-07-15): proximity tier between exact and all-words.
            # Rescues near-quotes (all tokens in a small window, one word
            # allowed wrong via drop-one NEAR). Skipped for mode=all_words,
            # whose contract is "every word present" — drop-one would break it.
            near = search_near(q, limit, filters) if mode == 'all' else []
            raw_words = q.split()
            words_wo_sw = [w for w in raw_words if w.lower() not in STOPWORDS] or raw_words
            if len(exact) + len(near) >= limit:
                buckets = [exact, near]
            else:
                allw = search_all_words(words_wo_sw, limit, filters)
                merged_tmp = exact + near + allw
                if len(merged_tmp) >= limit or mode == 'all_words':
                    buckets = [exact, near, allw]
                else:
                    anyw = search_any_words(words_wo_sw, limit, filters)
                    buckets = [exact, near, allw, anyw]

        seen = set()
        merged: List[Dict] = []
        for bucket in buckets:
            for r in bucket:
                key = f"{r.get('file_path', r.get('pdf_file'))}|{r['section_filename']}"
                if key not in seen:
                    merged.append(r)
                    seen.add(key)
                    if len(merged) >= limit:
                        break
            if len(merged) >= limit:
                break

        enriched = []
        for r in merged:
            pdf_fname = r.get('file_path', r.get('pdf_file'))
            # CHANGED (2026-07-11): subfolder comes from the mapping's
            # "folder" tag (_pdf_rel_path) instead of the author field,
            # which is now a display name that no longer matches disk.
            combined_path = _pdf_rel_path(r['collection_folder'], pdf_fname)
            r['pdf_url'] = url_for('main.serve_pdf', filename=combined_path)
            # NEW (2026-12-25): author line for disciples' books, '' otherwise.
            r['byline'] = _byline(r['collection_folder'], pdf_fname)

            r['chapter_url'] = BACKEND_CHAPTER_URL + url_for(
                'main.chapter_content_page',
                collection_folder=r['collection_folder'],
                book_folder=r['book_folder'],
                section_filename=r['section_filename'],
                query=q,
                result_type=r.get('result_type', 'all'),
            )
            # NEW (b.4): slug-based URL when both slugs are populated. Legacy
            # rows or books with empty slugs keep chapter_url only; the frontend
            # falls back cleanly.
            if r.get('slug') and r.get('book_slug'):
                r['chapter_slug_url'] = BACKEND_CHAPTER_URL + url_for(
                    'main.chapter_by_slug_page',
                    collection=r['collection_folder'],
                    book_slug=r['book_slug'],
                    slug=r['slug'],
                    query=q,
                    result_type=r.get('result_type', 'all'),
                )
            # NEW (2026-12-13): "Book One, Canto One, Line 15" on Savitri hits —
            # the line holding the snippet's first highlighted match. Omitted
            # when the canto or the line can't be resolved.
            if r['collection_folder'] == savitri_lines.COLLECTION:
                sref = savitri_lines.canto_index(str(DB_PATH), str(OUT_BASE))[0].get(
                    (r['book_folder'], r['section_filename']))
                line_no = sref and savitri_lines.line_for_snippet(sref['path'], r.get('snippet') or '')
                if line_no:
                    r['savitri_ref'] = {
                        'label': f"{sref['label']}, Line {line_no}",
                        'url': f"/savitri/{sref['book']}/{sref['canto']}/{line_no}",
                    }
            enriched.append(r)

        group_counts = {}
        for r in enriched:
            grp = r.get('group', 'Unknown') or 'Unknown'
            group_counts[grp] = group_counts.get(grp, 0) + 1

        # CHANGED: log query for /query_stats CLI. Logged here (after the
        # response shape is known) so result_count reflects what the user
        # actually saw, not the pre-dedupe candidate buckets.
        _log_query('text_search', q, len(enriched),
                   mode=mode, filters=filters)
        return jsonify({
            'query': q,
            'mode': mode,
            'results': enriched,
            'group_counts': group_counts,
        }), 200

    except Exception as exc:
        app_logger.exception("Error during text search: %s", exc)
        return jsonify({'error': 'Internal Server Error'}), 500


# ──────────────────────────────────────────────────────────────────────
# Generic prose reflow utilities (+ poetry detection)
# ──────────────────────────────────────────────────────────────────────

_end_punct_rx = re.compile(r'[.!?…]["”)\]]*\s*$')
# CHANGED (2026-07-12): also de-hyphenate when the soft hyphen sits just inside
# a closing italic tag ("...neces-</i>" + "<i>sarily..." -> "...neces</i><i>sarily...").
# Italic content (Sanskrit terms, quoted titles, disciple questions) that breaks
# across a line was never de-hyphenated because the </i> hid the trailing hyphen
# from this reflow join, leaving visible "word- word" artifacts corpus-wide. The
# optional group keeps the </i> so the italic run stays closed.
_soft_hyphen_split_rx = re.compile(r'([A-Za-z])-\s*(</i>)?\s*$')

# CHANGED (2026-09-19): the splitter's merge_lines() de-hyphenates a wrapped
# word by pulling ONLY the alphabetic fragment up to the previous line and
# leaving the rest where it was — so "X made a mis-/take, for which" becomes
# "X made a mistake" + ", for which". The residue line now starts with
# punctuation, and the space-join below rendered it as "a mistake , for which".
# ~13k paragraphs across 105 books. Join with no space when the continuation
# opens with punctuation that can never follow one.
#   - straight " is deliberately narrower than the curly quotes: Record of
#     Yoga's expense ledgers use it as a ditto mark ('Meals 0-7-0 " Breakfast'),
#     so it only counts when another punctuation mark follows immediately.
#   - '-' + a letter is the real-compound case ("psycho" + "-spiritual").
_orphan_punct_rx = re.compile(
    r'^(?:'
    r'[,;:.!?]'                            # bare clause / sentence punctuation
    r'|[)\]\}]'                            # closing bracket
    r'|"(?=[,;:.!?)\]])'                   # straight quote ONLY when punct follows
    r'|[”’](?=[\s,;:.!?)\]]|$)'            # curly close quote: unambiguous
    r'|-(?=[A-Za-z])'                      # continuation of a compound
    r')'
)

# CHANGED (2026-09-19): _end_punct_rx alone cannot see a sentence end that sits
# behind a closing inline tag or a stage direction, so reflow never broke the
# paragraph there. That glued speaker turns together ("...from <i>Ends and
# Means?</i> SRI AUROBINDO: No, it is from...") and swallowed section headings
# that follow a "(Laughter)" ("...fine houses." (<i>Laughter</i>) AFTERNOON").
# ~2.1k blocks, mostly the Nirodbaran talks, Sahana Devi and the Anilbaran
# conversations. Peel trailing tags/parentheticals off a copy, then re-test.
_trail_tag_rx   = re.compile(r'(?:\s*</?[a-zA-Z][^>]*>)+\s*$')
_trail_paren_rx = re.compile(r'\s*\((?:<[^>]*>|[^()<>])*\)\s*$')

def _ends_sentence(s: str) -> bool:
    """_end_punct_rx, but blind to trailing inline tags and stage directions."""
    t = s.rstrip()
    if _end_punct_rx.search(t):
        return True
    for _ in range(3):          # e.g. "...</i>) (<i>Laughter</i>)" needs 2 passes
        prev = t
        t = _trail_tag_rx.sub('', t)
        t = _trail_paren_rx.sub('', t)
        if t == prev:
            break
    return bool(_end_punct_rx.search(t))

# CHANGED: detect standalone "Month Day, Year" lines (e.g. "October 5, 1963")
# so chapter blocks that contain a date header inline — typical of Mother's
# Agenda where the splitter cuts at page boundaries and folds multiple dates
# into one section — can be rendered with the date promoted to a bold heading
# on its own line, instead of being collapsed into the following paragraph by
# prose reflow. Anchored to ^...$ so dates appearing mid-sentence inside prose
# are never matched.
# CHANGED (2026-07-12): also match the CWSA letters format "9 April 1933"
# (Day Month Year, no comma). Letters volumes date each letter this way; when
# a date line opens a raw block (date + subsection heading + next letter with
# no blank lines between), the old US-only regex missed it, the subheading
# detector then never ran (it only checks a block's first line, and a digit
# fails its uppercase gate), and reflow glued date + heading + letter opening
# into one paragraph — ~839 blocks across the letters volumes.
_inline_date_rx = re.compile(
    r'^\s*(?:'
    r'(?:January|February|March|April|May|June|July|August|September|October|November|December)'
    r'\s+\d{1,2}(?:st|nd|rd|th)?,\s+\d{4}'
    r'|'
    r'\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)'
    r'\s+\d{4}'
    r')\s*$',
    re.IGNORECASE,
)

def _split_block_on_dates(lines: List[str]) -> List[Tuple[str, List[str]]]:
    """
    Split a single raw block's lines on standalone date headings. Returns a
    list of ('lines'|'date_heading', sub_lines) tuples. Date headings preserve
    only the date text (one entry per sub-list). Empty leading/trailing chunks
    are dropped so callers don't have to filter.
    """
    out: List[Tuple[str, List[str]]] = []
    buf: List[str] = []
    for ln in lines:
        if _inline_date_rx.match(ln):
            if any(x.strip() for x in buf):
                out.append(('lines', buf))
            buf = []
            out.append(('date_heading', [ln.strip()]))
        else:
            buf.append(ln)
    if any(x.strip() for x in buf):
        out.append(('lines', buf))
    return out

# CHANGED (2026-05-25): detect subsection headings — short title-case lines like
# "The Teaching of the Gita" / "Apparent Contradictions in the Gita" that the
# source .txt files emit on their own line with only a single newline before
# the following paragraph. Without this, raw_blocks (split on blank lines)
# keeps heading+paragraph in one block, and reflow then joins them mid-sentence
# because the heading has no terminal punctuation. Same shape as
# _split_block_on_dates so the renderer treats them as siblings.
_subheading_tag_rx = re.compile(r'</?[a-z][^>]*>')

def _looks_like_subheading(line: str, next_line: str) -> bool:
    s = _subheading_tag_rx.sub('', line).strip()
    nxt = _subheading_tag_rx.sub('', next_line).strip()
    if not s or not nxt:
        return False
    if len(s) > 70:
        return False
    # Headings are noun phrases — no terminal sentence punctuation, and no
    # internal `;` or `:` (those mark prose continuations). Commas are OK
    # ("The Gita, the Divine Mother and the Purushottama").
    if s[-1] in '.?!,:;':
        return False
    if ';' in s or ':' in s:
        return False
    if not s[0].isupper():
        return False
    # Next line must start a new sentence — guards against false positives on
    # wrapped prose lines where the wrap point happens to leave a fragment.
    if not nxt[0].isupper():
        return False
    words = [w for w in re.split(r'\s+', s) if w]
    if len(words) < 2 or len(words) > 12:
        return False
    cap = sum(1 for w in words if w[0].isupper())
    return cap >= max(2, len(words) // 2)

def _split_block_on_subheadings(lines: List[str]) -> List[Tuple[str, List[str]]]:
    """
    Split a block's lines so that a subsection heading at the top of the block
    is emitted as its own ('subheading', [text]) tuple, with the remainder as
    ('lines', [...]). Only checks the first non-blank line per block: real
    subheadings always appear at block boundaries in this corpus, and limiting
    the scan avoids matching prose fragments mid-paragraph.
    """
    # Find first non-blank line
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines) - 1:
        return [('lines', lines)]
    if _looks_like_subheading(lines[i], lines[i + 1]):
        heading = lines[i].strip()
        rest = lines[i + 1:]
        return [('subheading', [heading]), ('lines', rest)]
    return [('lines', lines)]

def _matches_any(patterns: List[re.Pattern], text: str) -> bool:
    t = text or ""
    for pat in patterns:
        if pat.search(t):
            return True
    return False

# CHANGED (2026-12-01): the splitter now joins italic verse quotes with inline
# " <br/>" (split_pdf.py _verse_breaks) so prose reflow can't flatten them. In
# the NON-reflow path each source line is textwrap'd and the pieces are joined
# with <br/> by ChapterPage, so a long line carrying its own <br/>s would get
# extra breaks wherever textwrap cut. Splitting on the marker first turns each
# verse line into its own wrapped line instead.
_BR_SPLIT_RE = re.compile(r'\s*<br\s*/?>\s*')

def _looks_like_poetry(lines: List[str]) -> bool:
    """
    Heuristic poetry detector to avoid reflowing verse:
      - many short lines (<= 55 chars)
      - frequent stanza breaks (blank lines)
    """
    sample = [ln.rstrip() for ln in lines[:200]]
    if not sample:
        return False
    nonblank = [ln for ln in sample if ln.strip()]
    if not nonblank:
        return False

    short = [ln for ln in nonblank if len(ln) <= 55]
    short_ratio = len(short) / max(1, len(nonblank))
    blanks = sum(1 for ln in sample if not ln.strip())
    stanza_density = blanks / max(1, len(sample))
    return (short_ratio >= 0.60) and (stanza_density >= 0.10)

# NEW (2026-12-25): books that are mostly verse, with the share of lines that must
# start with a capital. The plays are stricter because that volume has stories too.
_VERSE_BOOKS = [(re.compile(r'CollectedPoems|Lyrical-Poems', re.I), 0.3),
                (re.compile(r'CollectedPlays', re.I), 0.5)]

def _has_verse_capitals(book_folder: str, raw_text: str) -> bool:
    """
    Second verse test: in verse nearly every line starts with a capital letter;
    in wrapped prose only a few do. _looks_like_poetry() needs short lines AND
    blank lines, so it missed poems with few stanza breaks (The Island Sun,
    Urvasie) or long lines (Ilion), and they were run together as prose.
    The verse books get a lower bar, because their long lines wrap in print and
    the second half starts in lower case; their prose notes are left as prose.
    """
    lines = [_TAG_RX.sub('', ln).strip() for ln in raw_text.splitlines()[:200]]
    lines = [ln for ln in lines if ln]
    if len(lines) < 5:
        return False
    firsts = [next((ch for ch in ln if ch.isalpha()), '') for ln in lines]
    capitals = sum(1 for ch in firsts if ch.isupper()) / len(lines)
    for book_re, min_capitals in _VERSE_BOOKS:
        if book_re.search(book_folder or ''):
            is_note = re.search(r'\bnotes?\b', ' '.join(lines[:2]), re.I)
            return capitals >= min_capitals and not is_note
    return capitals > 0.8   # not >=: two interviews in India the Mother sit at 0.80

def _should_reflow(collection_folder: str, book_folder: str, raw_text: str) -> bool:
    """
    Decide if we should apply prose reflow based on:
      - REFLOW_MODE
      - allow/deny regexes (match against collection or book folder)
      - automatic poetry detection (never reflow poems)
    """
    coll = collection_folder or ""
    book = book_folder or ""
    combined = f"{coll} / {book}"

    if _matches_any(REFLOW_DENY_PATTERNS, combined):
        app_logger.debug("Reflow: DENY matched for %s", combined)
        return False

    # CHANGED (2026-08-09): FORCE beats the poetry heuristic (but not DENY, so
    # an explicit deny still wins). This is the only way to reflow a book the
    # heuristic misclassifies as verse — REFLOW_ALLOW_RE is checked further
    # down, after the poetry check has already bailed out. See _force_raw.
    if _matches_any(REFLOW_FORCE_PATTERNS, combined):
        app_logger.debug("Reflow: FORCE matched for %s", combined)
        return True

    if _looks_like_poetry(raw_text.splitlines()):
        app_logger.debug("Reflow: looks like poetry, skip for %s", combined)
        return False

    # CHANGED (2026-12-25): see _has_verse_capitals
    if _has_verse_capitals(book, raw_text):
        app_logger.debug("Reflow: lines start with capitals, skip for %s", combined)
        return False

    mode = REFLOW_MODE
    if mode == 'allowlist':
        allow = _matches_any(REFLOW_ALLOW_PATTERNS, combined)
        app_logger.debug("Reflow mode=allowlist allow=%s for %s", allow, combined)
        return allow
    elif mode == 'all':
        app_logger.debug("Reflow mode=all (poetry already filtered), allow for %s", combined)
        return True
    else:
        # CHANGED (2026-05-23): in auto mode, treat REFLOW_ALLOW_RE as a
        # force-include override rather than a whitelist. Previously, once
        # any allow pattern was set, auto degenerated into allowlist-only
        # behavior — books not explicitly listed (e.g. Q&A 1953) fell back
        # to no-reflow even when the heuristic would have green-lit them.
        # Now: allow short-circuits to True; everything else runs through
        # the heuristic.
        if REFLOW_ALLOW_PATTERNS and _matches_any(REFLOW_ALLOW_PATTERNS, combined):
            app_logger.debug("Reflow mode=auto allow override matched for %s", combined)
            return True
        lines = [ln.rstrip() for ln in raw_text.splitlines()[:300] if ln.strip()]
        if not lines:
            return False
        avg_len = sum(len(ln) for ln in lines) / len(lines)
        no_punct = sum(1 for ln in lines if not _end_punct_rx.search(ln))
        no_punct_ratio = no_punct / len(lines)
        allow = (avg_len <= 100) and (no_punct_ratio >= 0.45)
        app_logger.debug("Reflow mode=auto avg_len=%.1f no_punct_ratio=%.2f allow=%s for %s",
                         avg_len, no_punct_ratio, allow, combined)
        return allow

def _reflow_lines_for_prose(lines: List[str], width: int) -> List[str]:
    """
    Merge hard-wrapped lines from OCR/PDF into flowing paragraphs.
    - preserve blank-line paragraph breaks
    - join lines that end mid-sentence
    - remove hyphenation at line wraps: 'word-' + 'next' -> 'wordnext'
    - NFKC normalize every line (preserves italics tags like <i>..</i>)
    Returns a list of wrapped lines for the template JSON structure.
    """
    norm_lines = [unicodedata.normalize('NFKC', ln.rstrip()) for ln in lines]

    paragraphs: List[str] = []
    buf = ""

    for ln in norm_lines + [""]:
        if not ln.strip():
            if buf.strip():
                paragraphs.append(buf.strip())
                buf = ""
            continue

        # CHANGED (2026-05-23): standalone "*" marks the boundary between
        # letters in the Letters-on-Yoga compilations (and any other letter
        # collection). Without this, reflow joins "*" into the next letter's
        # first paragraph because "*" doesn't end in sentence-final punct —
        # the renderer then misses the asterism case and the visual break
        # collapses. Treat "*" like a paragraph boundary so it survives as
        # its own block downstream.
        if ln.strip() == '*':
            if buf.strip():
                paragraphs.append(buf.strip())
                buf = ""
            paragraphs.append('*')
            continue

        if not buf:
            buf = ln.strip()
            continue

        m = _soft_hyphen_split_rx.search(buf)
        if m:
            # CHANGED (2026-07-12): preserve a trailing </i> (group 2) when
            # stripping the soft hyphen, so an italic run isn't left unclosed.
            buf = _soft_hyphen_split_rx.sub(lambda mm: mm.group(1) + (mm.group(2) or ''), buf) + ln.lstrip()
        else:
            nxt = ln.lstrip()
            # CHANGED (2026-09-19): _ends_sentence() replaces the bare
            # _end_punct_rx test so a sentence hidden behind "</i>" or a
            # "(Laughter)" still ends the paragraph. See _ends_sentence.
            if _ends_sentence(buf):
                paragraphs.append(buf.strip())
                buf = nxt
            # CHANGED (2026-09-19): orphaned punctuation left behind by the
            # splitter's de-hyphenation joins with NO space. Deliberately
            # checked AFTER the sentence-end test: the Agenda marks elided
            # passages with a leading "...", and testing this first glued
            # "them nightmares!" + "... Unbelievable." into one paragraph.
            elif _orphan_punct_rx.match(nxt):
                buf = buf.rstrip() + nxt
            else:
                buf = (buf.rstrip() + " " + nxt).replace("  ", " ")

    out_lines: List[str] = []
    for p in paragraphs:
        words = p.split(" ")
        cur = []
        cur_len = 0
        for w in words:
            wlen = len(w)
            if cur_len == 0:
                cur = [w]; cur_len = wlen
            elif cur_len + 1 + wlen <= width:
                cur.append(w); cur_len += 1 + wlen
            else:
                out_lines.append(" ".join(cur))
                cur = [w]; cur_len = wlen
        if cur:
            out_lines.append(" ".join(cur))
        out_lines.append("")

    if out_lines and out_lines[-1] == "":
        out_lines.pop()

    return out_lines

# ──────────────────────────────────────────────────────────────────────
# Server-rendered chapter (HTML) with reflow + FORCE flag
# ──────────────────────────────────────────────────────────────────────

# NEW (2026-08-01): <title> construction for chapter pages.
# ─────────────────────────────────────────────────────────────────────────────
# The page title used to be the first ~2 lines of the chapter body, which runs
# the chapter name straight into the opening prose ("January 29, 1969 What do
# you have to tell me? Me, I") and, on books whose running header survived
# extraction, is the same masthead on every page — all 33 Karmayogin chapters
# titled themselves "KARMAYOGIN A WEEKLY REVIEW of National Religion…".
# Identical titles across pages are one of the signals that got these URLs
# clustered as duplicates in Search Console.
#
# section_filename carries the TOC title the splitter assigned, which is the
# name a reader would recognise — but underscored, so its punctuation is gone.
# So: trim the body heading to where the TOC title ends (keeping the body's
# real punctuation), and fall back to the TOC title when the body heading isn't
# the chapter name at all.

def _toc_title_from_filename(section_filename: str) -> str:
    """'section_04_Karmayogin_No__1__19th_June_1909.txt' → 'Karmayogin No 1 19th June 1909'."""
    stem = re.sub(r'\.txt$', '', section_filename or '')
    stem = re.sub(r'^section_\d+_', '', stem)
    return _WS_RX.sub(' ', stem.replace('_', ' ')).strip()


def _trim_heading_to_toc(heading: str, toc_title: str) -> str:
    """
    The prefix of `heading` that spells out `toc_title`, compared on letters and
    digits only so underscore-flattened punctuation still matches. Returns '' when
    the heading doesn't start with the TOC title — the caller then prefers the TOC
    title, which is the running-header case.
    """
    key = re.sub(r'[^a-z0-9]', '', (toc_title or '').lower())
    if not key:
        return ''
    seen = 0
    for i, ch in enumerate(heading):
        if not ch.isalnum():
            continue
        if ch.lower() != key[seen]:
            return ''
        seen += 1
        if seen == len(key):
            # Drop trailing separators left behind by the cut ("1969 —" → "1969").
            return heading[:i + 1].strip().rstrip(' ,;:-—–')
    return ''


# NEW (2026-12-14): join a heading's printed lines for <title> (BACKLOG.md § F).
# Google showed "Chapter One The Mind and Other Levels of Being": the line
# break between label and name became a bare space. Only two cases are
# punctuated, because most other breaks are one title wrapped onto two lines
# ("Indira Gandhi's / Tribute to the Mother"), where a colon would garble it:
#   - after a label line ("Chapter One", "APPENDIX II", "Act I", "I") → ": "
#   - before a closing date ("1872–1893", "Circa 1912")              → ", "
# Everything else gets the plain space it had before.
_NUMBER_WORDS = ('one two three four five six seven eight nine ten eleven twelve thirteen '
                 'fourteen fifteen sixteen seventeen eighteen nineteen twenty').split()
# Label words and number words in any case; Roman numerals in capitals only,
# so a word like "Civil" is never taken for one.
_HEADING_LABEL_RX = re.compile(
    r'^(?:((?i:chapter|section|part|book|act|scene|appendix|canto|introduction|epilogue|prologue))'
    r'(?: (\d+|[IVXLC]+|(?i:' + '|'.join(_NUMBER_WORDS) + r')))?|[IVXLC]+)\.?$')
_LETTER_SPACED_RX = re.compile(r'^(?:[A-Z] ){3,}[A-Z]\b')   # "C H A P T E R 1"
_DATE_LINE_RX = re.compile(r'^(?:\d{4}\b|Circa \d)')
# "...October" / "1926" is one date: a plain space, no comma.
_ENDS_IN_MONTH_RX = re.compile(r'(?:January|February|March|April|May|June|July|August|'
                               r'September|October|November|December)$')


def _heading_label(line: str) -> str:
    """'APPENDIX II' → 'Appendix II', 'Chapter I.' → 'Chapter I'; '' if not a label."""
    line = _LETTER_SPACED_RX.sub(lambda m: m.group(0).replace(' ', ''), line)
    m = _HEADING_LABEL_RX.match(line)
    if not m:
        return ''
    if not m.group(1):
        return line.rstrip('.')                 # bare Roman numeral
    words = line.rstrip('.').split()
    words[0] = words[0].capitalize()
    if len(words) > 1 and words[1].lower() in _NUMBER_WORDS:
        words[1] = words[1].capitalize()
    return ' '.join(words)


def _join_heading_lines(heading: str) -> str:
    """'Chapter One\\nThe Mind…' → 'Chapter One: The Mind…' (see above)."""
    lines = [_WS_RX.sub(' ', l).strip() for l in (heading or '').split('\n')]
    lines = [l for l in lines if l]
    if not lines:
        return ''
    if len(lines) == 1:
        return lines[0]
    out = _heading_label(lines[0]) or lines[0]
    for prev, line in zip(lines, lines[1:]):
        label = _heading_label(prev)
        if label and not _DATE_LINE_RX.match(line):
            out += ': ' + (_heading_label(line) or line)
        elif _DATE_LINE_RX.match(line) and not prev.endswith(',') and not _ENDS_IN_MONTH_RX.search(prev):
            out += ', ' + line
        else:
            out += ' ' + line
    return out


def _seo_heading(section_filename: str, chap_heading: str, sibling_filenames: List[str],
                 body_start: str = '') -> str:
    """
    The chapter name for <title>, disambiguated within its book.

    `body_start` is the opening of the chapter's plain text and is tried first,
    because on journal-style books the date is its own block and so is missing
    from chap_heading — trimming "January 29, 1969 What do you have to tell me?"
    keeps the comma that the underscored filename lost.

    An ordinal is appended when siblings share a TOC title (five Agenda letters
    all filed under "Undated 1956"), numbered by position so it matches the
    slug's own `-2`, `-3` suffixes. Collisions are detected on TOC titles rather
    than final titles because sibling *content* isn't loaded here — and that's
    sound: every title produced below either is the TOC title or starts with it,
    so two pages can only collide if their TOC titles do.
    """
    toc = _toc_title_from_filename(section_filename)
    plain_heading = _WS_RX.sub(' ', _TAG_RX.sub('', chap_heading or '')).strip()
    # CHANGED (2026-12-14): body_start now keeps its line breaks, and
    # _join_heading_lines punctuates them (BACKLOG.md § F).
    title = (_join_heading_lines(_trim_heading_to_toc(body_start, toc))
             or _trim_heading_to_toc(plain_heading, toc)
             or toc
             or plain_heading)

    same_toc = [fn for fn in sibling_filenames
                if _toc_title_from_filename(fn).lower() == toc.lower()] if toc else []
    if len(same_toc) > 1 and section_filename in same_toc:
        position = same_toc.index(section_filename) + 1
        if position > 1:
            title = f"{title} ({position})"
    return title


# NEW (2026-12-14): Savitri page titles. Its headings are printed on two lines
# ("Canto Two" / "The Adoration of the Divine Mother", "BOOK ONE" / "The Book
# of Beginnings"), and _seo_heading joins them with a bare space, so Google
# showed "Canto Two The Adoration of the Divine Mother" — with no book, though
# every book has a Canto Two. Cantos take the reader's own reference label;
# book and part pages get a colon and normal capitals.
# CHANGED (2026-12-14): ':?' and either case — _join_heading_lines now hands
# these over already punctuated ("Canto Two: The…", "Part One: BOOKS I–III").
_SAVITRI_CANTO_TITLE_RX = re.compile(r'^(?:Canto [A-Z][a-z]+|Epilogue):? (.+)$')
# Not "Book One - The Book of…" (the /books/ list's file-name form): already fine.
_SAVITRI_PART_TITLE_RX = re.compile(r'^(BOOK|PART|Book|Part) ([A-Za-z]+):? ([^-].*)$')


def _savitri_title(title: str, sref) -> str:
    """'Canto Two The Adoration…' → 'Book Three, Canto Two: The Adoration…'
    (sref = the canto's savitri_lines ref); 'BOOK ONE The Book of Beginnings'
    → 'Book One: The Book of Beginnings'; anything else unchanged."""
    if sref:
        m = _SAVITRI_CANTO_TITLE_RX.match(title)
        return f"{sref['label']}: {m.group(1)}" if m else title
    m = _SAVITRI_PART_TITLE_RX.match(title)
    if m:
        kind, num, rest = m.groups()
        return f"{kind.title()} {num.title()}: {re.sub(r'^BOOKS ', 'Books ', rest)}"
    return title


# NEW (b.4): shared chapter.html render helper
# ─────────────────────────────────────────────────────────────────────────────
# Both the legacy `/api/chapter_content?...` route and the new slug-based
# `/read/<collection>/<book_slug>/<slug>` route render the same chapter.html
# template. Any change to block-building, reflow, or nav-computation goes here
# once — not in two places.
def _render_chapter_template(collection: str, book: str, section: str):
    base = OUT_BASE / collection
    candidate = next((p for p in base.rglob(section) if p.parent.name == book), None)
    if not candidate or not candidate.exists():
        abort(404, "Section not found")

    raw = candidate.read_text(encoding='utf-8')

    # NEW (2026-08-01): the chapter as plain text, captured here because later
    # block-building work reuses local names. Feeds two SEO decisions further
    # down: how long the chapter is (indexable or a fragment) and where its
    # punctuated chapter name ends.
    chapter_text = _WS_RX.sub(' ', _TAG_RX.sub('', raw)).strip()

    # force_reflow override (unchanged behavior)
    force_flag = request.args.get('force_reflow', '').strip()
    if force_flag == '1':
        do_reflow = True
        app_logger.debug("Reflow OVERRIDE: force_reflow=1 → ON for %s / %s / %s",
                         collection, book, section)
    elif force_flag == '0':
        do_reflow = False
        app_logger.debug("Reflow OVERRIDE: force_reflow=0 → OFF for %s / %s / %s",
                         collection, book, section)
    else:
        do_reflow = _should_reflow(collection, book, raw)
        app_logger.debug("Reflow DECISION: do_reflow=%s for %s / %s / %s (mode=%s)",
                         do_reflow, collection, book, section, REFLOW_MODE)

    # NEW (2026-12-13): Savitri canto? Same lookup as get_chapter (the SPA's
    # /api/chapter), so crawlers see what readers see: no false subheadings
    # (I.4 "Who are overseers of Fate and Chance and Will" was a bold
    # heading) and a canto heading that names the book (below).
    sref = None
    if collection == savitri_lines.COLLECTION and not do_reflow:
        sref = savitri_lines.canto_index(str(DB_PATH), str(OUT_BASE))[0].get((book, section))
    # NEW (2026-12-14): every Savitri canto, whatever the reflow, for the
    # canonical URL and Previous/Next links (/savitri/<book>/<canto>).
    savitri_cantos = (savitri_lines.canto_index(str(DB_PATH), str(OUT_BASE))[0]
                      if collection == savitri_lines.COLLECTION else {})

    # Build blocks
    blocks = []
    raw_blocks = re.split(r'\n\s*\n+', raw)

    for blk in raw_blocks:
        if not blk.strip():
            continue

        # CHANGED: pre-split each raw block on standalone date headings so
        # Agenda-style "October 5, 1963" lines get their own date_heading
        # block instead of being merged into the following paragraph by reflow.
        for kind, sub_lines in _split_block_on_dates(blk.splitlines()):
            if kind == 'date_heading':
                blocks.append({'type': 'date_heading', 'text': sub_lines[0]})
                continue

            # CHANGED (2026-05-25): also split out subsection headings (see
            # _split_block_on_subheadings). Runs after date-splitting so an
            # Agenda block that contains both a date and a subheading still
            # routes each to its own block type.
            # CHANGED (2026-12-13): not for Savitri cantos — see `sref` above.
            sub_blocks = [('lines', sub_lines)] if sref else _split_block_on_subheadings(sub_lines)
            for kind2, sub_lines2 in sub_blocks:
                if kind2 == 'subheading':
                    blocks.append({'type': 'subheading', 'text': sub_lines2[0]})
                    continue

                lines = sub_lines2

                if do_reflow:
                    reflowed = _reflow_lines_for_prose(lines, width=90)
                    if not reflowed:
                        continue
                    if all(line.strip() == '*' for line in reflowed if line.strip()):
                        blocks.append({'type': 'hr'})
                    else:
                        para: List[str] = []
                        for line in reflowed + [""]:
                            if not line.strip():
                                if para:
                                    blocks.append({'type': 'lines', 'lines': para})
                                    para = []
                            else:
                                para.append(line)
                else:
                    if all(line.strip() == '*' for line in lines):
                        blocks.append({'type': 'hr'})
                    else:
                        wrapped = []
                        for line in lines:
                            nline = unicodedata.normalize('NFKC', line)  # normalize for highlight robustness
                            # CHANGED (2026-12-01): split on the splitter's inline
                            # verse breaks first, so textwrap can't cut beside a
                            # <br/> and add a second break (see _BR_SPLIT_RE).
                            for part in _BR_SPLIT_RE.split(nline):
                                wrapped.extend(textwrap.wrap(part, width=120) or [''])
                        blocks.append({'type': 'lines', 'lines': wrapped})

    # Heading from first non-hr block
    chap_heading = ""
    for b in blocks:
        if b['type'] == 'lines' and b['lines']:
            chap_heading = " ".join(b['lines'][:2])
            break

    # NEW (2026-12-13): the canto's first heading line ("Canto Two") becomes
    # "Book Three, Canto Two", as in the reader (savitriRefs.js savitriHtml) —
    # the source text never names the book. Done after chap_heading so the
    # <title> and meta description are unchanged.
    if sref:
        savitri_lines.number_blocks(blocks, raw)
        first = next((b for b in blocks if b['type'] == 'lines' and b['lines']), None)
        if first and not first['nums'][0]:
            first['lines'][0] = f"<i>{sref['label']}</i>"

    # DB lookups for nav + title
    # CHANGED (b.4 nav fix): also select slug + book_slug so the template can
    # build canonical /read/<coll>/<book_slug>/<slug> prev/next links. The old
    # template emitted relative `?collection_folder=...` URLs which broke on
    # the /read/<...> path (querystring replacement on a path-param URL).
    # CHANGED (b.5): also select parent_toc_title so the chapter header can
    # render a "from <parent>" breadcrumb on Pass-3 journal sub-sections.
    conn = sqlite3.connect(str(DB_PATH))
    # CHANGED: also pull non_content so prev/next nav can skip TOC / Publisher's
    # Note sections (non_content=1). Without this, [Previous Chapter] from the
    # first real chapter would land on the front-matter TOC, which has no
    # clickable entries — a dead end for the reader.
    cursor = conn.execute(
        """
        SELECT section_filename, slug, book_slug, book_title, parent_toc_title, non_content,
               pdf_file  -- CHANGED (2026-12-25): to look up the author
        FROM chapters
        WHERE collection_folder = ? AND book_folder = ?
        ORDER BY CAST(chapter AS INTEGER)
        """,
        (collection, book)
    )
    rows = cursor.fetchall()
    conn.close()

    sections      = [r[0] for r in rows]
    section_slugs = [r[1] or '' for r in rows]
    book_slug     = next((r[2] for r in rows if r[2]), '')  # first non-empty
    fallback_title = re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', re.sub(r'^\d+', '', book)).title()
    book_title = rows[0][3] if rows and rows[0][3] else fallback_title

    # CHANGED: helper to walk past non_content sections when computing prev/next.
    # We keep the full `sections` list (so direct URLs to a TOC page still
    # render — bookmarks shouldn't break) but only return a content-only target
    # for navigation. Step direction = -1 for prev, +1 for next.
    def _step_to_content(start_idx: int, step: int):
        i = start_idx + step
        while 0 <= i < len(rows) and rows[i][5]:  # rows[i][5] = non_content
            i += step
        return i if 0 <= i < len(rows) else None

    try:
        idx = sections.index(section)
    except ValueError:
        prev_section = next_section = None
        prev_slug    = next_slug    = ''
        # NEW (b.5): unknown section → no breadcrumb
        parent_toc_title = ''
    else:
        prev_idx = _step_to_content(idx, -1)  # CHANGED: skip non_content
        next_idx = _step_to_content(idx, +1)  # CHANGED: skip non_content
        prev_section = sections[prev_idx] if prev_idx is not None else None
        next_section = sections[next_idx] if next_idx is not None else None
        prev_slug    = section_slugs[prev_idx] if prev_idx is not None else ''
        next_slug    = section_slugs[next_idx] if next_idx is not None else ''
        # NEW (b.5): breadcrumb for the *current* section; empty for TOC-level
        # entries and legacy rows predating Pass 3.
        parent_toc_title = rows[idx][4] or ''

    query       = request.args.get('query', '').strip()
    result_type = request.args.get('result_type', '').strip()

    # CHANGED (2026-05-23): build per-page meta description + canonical URL
    # so social-link previews and search engines see chapter-specific data
    # instead of the same generic homepage title for every URL. The
    # description is derived from the first prose block; stripping HTML
    # tags and clamping to ~155 chars (Google snippet length).
    meta_description = ''
    _chap_norm = re.sub(r'\s+', ' ', (chap_heading or '')).strip().lower()
    for b in blocks:
        if b.get('type') != 'lines' or not b.get('lines'):
            continue
        # CHANGED (2026-08-01): was `raw`, which shadowed the chapter text read
        # from disk at the top of this function. Harmless while nothing used
        # `raw` afterwards, but the indexability check below needs the whole
        # chapter's length, and silently got one block's instead.
        block_text = ' '.join(b['lines'])
        block_text = re.sub(r'<[^>]+>', '', block_text)   # drop <i> etc.
        block_text = re.sub(r'\s+', ' ', block_text).strip()
        # CHANGED: skip the chapter-heading block (block 0 is usually the
        # title verbatim) and any block too short to function as a snippet.
        # Without this filter the description echoed the title, which is
        # redundant for Google's SERP and wastes the meta-description slot.
        if block_text.lower() == _chap_norm or len(block_text) < 60:
            continue
        meta_description = (block_text[:152] + '…') if len(block_text) > 155 else block_text
        break
    # CHANGED: build canonical URL from the resolved (idx, slug) pair when
    # the section was found in `sections`; on a 404-ish fallback leave empty
    # so the template suppresses the <link rel="canonical"> tag rather than
    # pointing crawlers at a self-referential bad URL.
    try:
        _section_slug = rows[idx][1] if 0 <= idx < len(rows) else ''
    except (NameError, IndexError):
        _section_slug = ''
    canonical_url = (
        f"https://ask.collectedworksofsriaurobindo.com"
        f"/read/{collection}/{book_slug or book}/{_section_slug}"
    ) if _section_slug else ''

    # CHANGED (2026-08-02): when this text is also printed in another volume,
    # point the canonical at the copy we picked as primary instead of at
    # ourselves, so Google isn't left to choose.
    if _section_slug:
        _primary = CANONICAL_OVERRIDES.get(
            f"{collection}/{book_slug or book}/{_section_slug}")
        if _primary:
            canonical_url = f"{SITEMAP_BASE_URL}/read/{_primary}"
    # NEW (2026-12-14): a Savitri canto's main address is /savitri/<book>/<canto>.
    _canto = savitri_cantos.get((book, section))
    if _canto:
        canonical_url = f"{SITEMAP_BASE_URL}{savitri_lines.canto_path(_canto)}"

    # CHANGED (2026-08-01): decide whether this page should be indexed at all.
    # _is_indexable covers fragments and (short) front matter; on top of that, a
    # page with no resolvable canonical gets noindex too — if we won't point
    # crawlers at a URL, we shouldn't invite indexing of it either.
    # It stays "follow" throughout: the nav links out of these pages are still
    # worth crawling, we just don't want the page itself in the index.
    _plain_len = len(chapter_text)
    try:
        _non_content = bool(rows[idx][5]) if 0 <= idx < len(rows) else False
    except (NameError, IndexError):
        _non_content = False
    noindex = not _is_indexable(_plain_len, _non_content) or not canonical_url

    # CHANGED (2026-08-01): chapter name for <title>, trimmed to the TOC title
    # and disambiguated against siblings. `sections` is already the full ordered
    # list of section_filenames for this book, so no extra query.
    seo_heading = _seo_heading(
        section, chap_heading, sections,
        # Opening of the chapter text, where the punctuated chapter name lives.
        # CHANGED (2026-12-14): with its line breaks kept (tags and runs of
        # spaces still dropped), so the heading's printed lines can be joined
        # with the right punctuation — see _join_heading_lines.
        body_start=re.sub(r'[ \t]+', ' ', _TAG_RX.sub('', raw)).strip()[:300],
    )
    # NEW (2026-12-14): "Book Three, Canto Two: …" — see _savitri_title.
    if collection == savitri_lines.COLLECTION and book_slug == savitri_lines.BOOK_SLUG:
        seo_heading = _savitri_title(seo_heading, sref)

    return render_template(
        'chapter.html',
        title=book_title,
        # NEW (2026-12-25): disciples' books only, '' otherwise — see _byline
        author=_byline(collection, rows[0][6]) if rows else '',
        chap_heading=chap_heading,
        blocks=blocks,
        collection_folder=collection,
        book_folder=book,
        prev_section=prev_section,
        next_section=next_section,
        # NEW (b.4 nav fix): slug-aware nav. Template prefers these when set.
        book_slug=book_slug,
        prev_slug=prev_slug,
        next_slug=next_slug,
        # NEW (2026-12-14): /savitri/<book>/<canto> when the neighbour is a
        # Savitri canto, so crawlers follow links to the main address.
        prev_canto_path=(savitri_lines.canto_path(savitri_cantos[(book, prev_section)])
                         if (book, prev_section) in savitri_cantos else ''),
        next_canto_path=(savitri_lines.canto_path(savitri_cantos[(book, next_section)])
                         if (book, next_section) in savitri_cantos else ''),
        # NEW (b.5): non-empty only for Pass-3 journal sub-sections
        parent_toc_title=parent_toc_title,
        query=query,
        result_type=result_type,
        build_version=BUILD_VERSION,  # ensure static links get cache-busted
        # NEW (2026-05-23): per-page SEO metadata for crawlers/social previews
        meta_description=meta_description,
        # NEW (2026-08-01): keep front matter and fragments out of the index
        noindex=noindex,
        # NEW (2026-08-01): unique, punctuated chapter name for <title>
        seo_heading=seo_heading,
        canonical_url=canonical_url,
    )


@main.route('/api/chapter_content', methods=['GET'])
def chapter_content_page():
    """
    DEPRECATED legacy entry point. Redirects to the SPA so chapter rendering
    lives in one place (ChapterPage.jsx). Old bookmarks keep working — they
    get a 302 to the matching /read/<coll>/<book_slug>/<slug> when the section
    has slugs (the common case post-b.3), or to /chapter?... for legacy rows
    that pre-date the slug column.

    Forwards query / result_type / search_type so a search-result link still
    highlights correctly after the redirect.
    """
    # CHANGED: was a direct `_render_chapter_template(...)` call which served
    # the legacy chapter.html template. Switching to a redirect deletes the
    # second chapter renderer from production traffic — chapter.html is now
    # only reachable via the (also-legacy) Flask /read/... route, which is
    # dead in prod (nginx serves /read/... as the SPA index.html).
    collection = request.args.get('collection_folder', '').strip()
    book       = request.args.get('book_folder', '').strip()
    section    = request.args.get('section_filename', '').strip()

    if not (collection and book and section):
        abort(400, "collection_folder, book_folder and section_filename are required")

    # Look up slug + book_slug for this section so we can redirect to a clean
    # /read/.../<slug> URL when available. Single-row lookup keyed on the
    # exact triple the request asked for; if the section is missing we still
    # redirect to /chapter?... rather than 404 — it's the SPA's job to render
    # the "not found" state, and that keeps this route's behavior consistent.
    conn = sqlite3.connect(str(DB_PATH))
    try:
        row = conn.execute(
            "SELECT slug, book_slug FROM chapters "
            "WHERE collection_folder = ? AND book_folder = ? AND section_filename = ? "
            "LIMIT 1",
            (collection, book, section),
        ).fetchone()
    finally:
        conn.close()

    # Forward the highlight-relevant query string verbatim. Build via url_for
    # and request.args so encoding stays consistent with how chapter.html used
    # to embed them.
    forwarded = {}
    for key in ('query', 'result_type', 'search_type'):
        value = request.args.get(key)
        if value:
            forwarded[key] = value

    if row and row[0] and row[1]:
        slug, book_slug = row[0], row[1]
        target = url_for(
            'main.chapter_by_slug_page',
            collection=collection,
            book_slug=book_slug,
            slug=slug,
            **forwarded,
        )
    else:
        # Legacy fallback: section has no slug (older row). Build /chapter?...
        # directly — there's no Flask route for /chapter (it's a pure SPA path
        # served by nginx → index.html in prod, and by the React dev server
        # locally), so url_for can't resolve it.
        params = {
            'collection_folder': collection,
            'book_folder': book,
            'section_filename': section,
            **forwarded,
        }
        target = '/chapter?' + urlencode(params)
    return redirect(target, code=302)


# NEW (2026-08-01): SEO — legacy /chapter?... URLs and the SPA tool routes.
# ─────────────────────────────────────────────────────────────────────────────
# `/chapter?collection_folder=…&book_folder=…&section_filename=…` was the chapter
# URL before slugs, and Google still has those URLs. nginx serves them as the
# React shell, whose <head> is the same on every route: one generic title, one
# generic description, an og:url hard-pointed at the homepage, and no canonical
# at all. To a crawler every such URL is the same page, so Google clusters them
# and picks one representative — which is what Search Console reports as
# "Duplicate, Google chose different canonical than user".
#
# The nginx `$is_bot` map routes these paths here for crawlers only; humans keep
# getting the SPA, so in-app navigation is untouched. Crawlers get a 301 to the
# canonical /read/ URL for /chapter, and an explicit noindex for the tool routes
# (search forms, the PDF viewer) which have no content of their own to index.

@main.route('/chapter', methods=['GET'])
def legacy_chapter_redirect():
    """301 a pre-slug /chapter?... URL to its /read/<coll>/<book_slug>/<slug> home."""
    collection = request.args.get('collection_folder', '').strip()
    book       = request.args.get('book_folder', '').strip()
    section    = request.args.get('section_filename', '').strip()
    if not (collection and book and section):
        abort(404, "Not a resolvable chapter URL")

    conn = sqlite3.connect(str(DB_PATH))
    try:
        row = conn.execute(
            "SELECT slug, book_slug FROM chapters "
            "WHERE collection_folder = ? AND book_folder = ? AND section_filename = ? "
            "LIMIT 1",
            (collection, book, section),
        ).fetchone()
    finally:
        conn.close()

    if not (row and row[0] and row[1]):
        # No slug for this section (pre-b.3 row, or a URL that never resolved).
        # 404 rather than serving a shell that would just re-enter the duplicate
        # cluster we're trying to break up.
        abort(404, "Chapter not found for those parameters")

    slug, book_slug = row
    forwarded = {k: request.args[k] for k in ('query', 'result_type', 'search_type')
                 if request.args.get(k)}
    return redirect(url_for('main.chapter_by_slug_page',
                            collection=collection, book_slug=book_slug, slug=slug,
                            **forwarded), code=301)


# The SPA's tool routes. Nothing here is content: /search and /searchtext are
# result listings (Google asks that internal search results stay out of the
# index), /question and /chat are the semantic-search form, /ai the AI search
# page, /viewer the PDF frame. They shipped as canonical-less copies of the
# homepage shell, so they need to say noindex explicitly rather than be left to
# Google's clustering. "follow" keeps the links out of them crawlable.
_NOINDEX_SPA_ROUTES = ('search', 'searchtext', 'question', 'chat', 'ai', 'viewer')


@main.route(f'/<any({",".join(_NOINDEX_SPA_ROUTES)}):tool>', methods=['GET'])
def spa_tool_noindex(tool):
    body = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="robots" content="noindex, follow">'
        f'<title>{escape(tool.capitalize())} — Collected Works of Sri Aurobindo and The Mother</title>'
        '<link rel="canonical" href="https://ask.collectedworksofsriaurobindo.com/">'
        '</head><body>'
        '<p>This is an interactive tool page. '
        '<a href="/">Search the Collected Works of Sri Aurobindo and The Mother</a>.</p>'
        '</body></html>'
    )
    return (body, 200, {
        'Content-Type': 'text/html; charset=utf-8',
        # Belt and braces: the header applies even to clients that don't parse
        # the document (and to any future non-HTML response here).
        'X-Robots-Tag': 'noindex, follow',
    })


# NEW (2026-08-01): per-book chapter index — the link-depth fix.
# ─────────────────────────────────────────────────────────────────────────────
# Before this, the only internal links to a chapter were Previous/Next on its
# neighbours, plus one link per book from the homepage. So chapter 100 of a book
# sat 100 hops from the homepage, and the sitemap was the only real way in.
# Sitemap-only discovery at a deep link position is what Search Console reports
# as "Discovered — currently not indexed": Google knows the URL and decides it
# isn't worth crawling. Measured 2026-08-01, real Googlebot managed 185 requests
# in 20 hours against 6,800+ URLs — roughly a 36-day pass — so link position is
# what decides which pages it bothers with.
#
# One page per book listing every chapter collapses that to two hops for the
# whole corpus: homepage → book index → chapter. Served to everyone (not just
# bots) because it's a genuinely useful table of contents, and because a
# UA-conditional page that the SPA has no route for would break for readers.

@main.route('/books/<collection>/<book_slug>', methods=['GET'])
def book_index_page(collection, book_slug):
    collection = (collection or '').strip()
    book_slug = (book_slug or '').strip()
    if not (collection and book_slug):
        abort(400, "collection and book_slug are required")

    conn = sqlite3.connect(str(DB_PATH))
    try:
        rows = conn.execute(
            """
            -- CHANGED (2026-12-14): + book_folder, to look up Savitri cantos.
            SELECT slug, section_filename, book_title, author, parent_toc_title,
                   non_content, book_folder,
                   pdf_file,  -- CHANGED (2026-12-25): to look up the author
                   -- Only haul the text back for rows small enough that their
                   -- exact length could matter; anything bigger is comfortably
                   -- past both thresholds, and some chapters run to 200KB.
                   CASE WHEN length(cast(content as blob)) < ?
                        THEN content ELSE NULL END
              FROM chapters
             WHERE collection_folder = ? AND book_slug = ?
               AND slug IS NOT NULL AND slug != ''
             ORDER BY CAST(chapter AS INTEGER)
            """,
            (FRONT_MATTER_MAX_CHARS * 3, collection, book_slug),
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        abort(404, "No such book")

    # Front matter stays listed — a reader looking for the Publisher's Note
    # should find it — but the page tells crawlers not to treat those entries as
    # destinations, matching the noindex the chapters themselves serve.
    siblings = [r[1] for r in rows]
    chapters = []
    # NEW (2026-12-14): Savitri titles as on the chapter pages (_savitri_title).
    is_savitri = collection == savitri_lines.COLLECTION and book_slug == savitri_lines.BOOK_SLUG
    cantos = savitri_lines.canto_index(str(DB_PATH), str(OUT_BASE))[0] if is_savitri else {}
    for slug, section_filename, _bt, _au, parent_toc_title, non_content, book_folder, _pdf, small_text in rows:
        plain_len = (len(_WS_RX.sub(' ', _TAG_RX.sub('', small_text)).strip())
                     if small_text is not None else FRONT_MATTER_MAX_CHARS + 1)
        title = _seo_heading(section_filename, '', siblings)
        if is_savitri:
            title = _savitri_title(title, cantos.get((book_folder, section_filename)))
        # NEW (2026-12-14): cantos link to their main address /savitri/<book>/<canto>.
        canto = cantos.get((book_folder, section_filename))
        chapters.append({
            'href': savitri_lines.canto_path(canto) if canto else '',
            'slug': slug,
            'title': title,
            'parent': parent_toc_title or '',
            'indexable': _is_indexable(plain_len, bool(non_content)),
        })

    book_title = next((r[2] for r in rows if r[2]), book_slug.replace('-', ' ').title())
    # CHANGED (2026-12-25): name from book_mapping.json; the DB's copy is a fallback.
    author = _AUTHOR_BY_FILE.get(rows[0][7]) or next((r[3] for r in rows if r[3]), '')

    return render_template(
        'book.html',
        collection=collection,
        book_slug=book_slug,
        book_title=book_title,
        author=author,
        chapters=chapters,
        canonical_url=f"{SITEMAP_BASE_URL}/books/{collection}/{book_slug}",
        build_version=BUILD_VERSION,
    )


# NEW (b.4): slug-based chapter URL. Renders chapter.html directly at the slug
# path (no redirect) so the browser URL bar stays on /read/<coll>/<book>/<slug>,
# which is the whole point of slugs — stable, shareable URLs.
@main.route('/read/<collection>/<book_slug>/<slug>', methods=['GET'])
def chapter_by_slug_page(collection, book_slug, slug):
    collection = (collection or '').strip()
    book_slug  = (book_slug or '').strip()
    slug       = (slug or '').strip()
    if not (collection and book_slug and slug):
        abort(400, "collection, book_slug and slug are required")

    conn = sqlite3.connect(str(DB_PATH))
    try:
        row = conn.execute(
            """
            SELECT book_folder, section_filename
              FROM chapters
             WHERE collection_folder = ?
               AND book_slug = ?
               AND slug = ?
             LIMIT 1
            """,
            (collection, book_slug, slug),
        ).fetchone()
    finally:
        conn.close()

    if not row:
        # CHANGED (2026-08-01): before 404ing, check whether this URL was
        # retired by a rebuild and its text now lives at a different slug. A 301
        # sends the reader (and Google's index) to the passage they asked for
        # instead of a dead end. Preserve the query string so a search-result
        # link still highlights after the hop.
        # CHANGED (2026-08-01): slugs in chapters.db are all lower-case, so a
        # link that arrived capitalised (/read/Mother/…) used to 404 for
        # crawlers while nginx served humans the SPA shell — two different
        # answers for one URL. Send it to the canonical casing instead.
        lowered = f"{collection.lower()}/{book_slug.lower()}/{slug.lower()}"
        if lowered != f"{collection}/{book_slug}/{slug}":
            url = f"/read/{lowered}"
            if request.query_string:
                url = f"{url}?{request.query_string.decode('utf-8', 'ignore')}"
            return redirect(url, code=301)

        target = SLUG_REDIRECTS.get(f"{collection}/{book_slug}/{slug}")
        if target:
            new_collection, new_book_slug, new_slug = target.split('/', 2)
            url = url_for('main.chapter_by_slug_page',
                          collection=new_collection,
                          book_slug=new_book_slug,
                          slug=new_slug)
            if request.query_string:
                url = f"{url}?{request.query_string.decode('utf-8', 'ignore')}"
            app_logger.info("Slug redirect: /read/%s/%s/%s → %s",
                            collection, book_slug, slug, target)
            return redirect(url, code=301)
        abort(404, "Chapter not found for that slug")

    book_folder, section_filename = row
    # NEW (2026-12-14): a Savitri canto's main address is /savitri/<book>/<canto>,
    # which never changes on a re-split. Permanent redirect, keeping ?query=…
    # so a search-result link still highlights.
    if collection == savitri_lines.COLLECTION:
        canto = savitri_lines.canto_index(str(DB_PATH), str(OUT_BASE))[0].get(
            (book_folder, section_filename))
        if canto:
            url = savitri_lines.canto_path(canto)
            if request.query_string:
                url = f"{url}?{request.query_string.decode('utf-8', 'ignore')}"
            return redirect(url, code=301)
    return _render_chapter_template(collection, book_folder, section_filename)

# ──────────────────────────────────────────────────────────────────────
# SPA JSON chapter with reflow + FORCE flag
# ──────────────────────────────────────────────────────────────────────

@main.route('/api/chapter', methods=['GET'])
def get_chapter():
    """
    JSON chapter for SPA. Uses the same prose reflow policy (config + poetry detection).
    NEW: `force_reflow` query flag to override decision (1=ON, 0=OFF).
    """
    collection = request.args.get('collection_folder','').strip()
    book       = request.args.get('book_folder','').strip()
    section    = request.args.get('section_filename','').strip()
    if not (collection and book and section):
        return jsonify({"error":"collection_folder, book_folder and section_filename required"}),400

    base = OUT_BASE / collection
    candidate = next((p for p in base.rglob(section) if p.parent.name == book), None)
    if not candidate or not candidate.exists():
        return jsonify({"error":"section not found"}),404

    raw = candidate.read_text(encoding='utf-8')

    # [NEW] query override
    force_flag = request.args.get('force_reflow', '').strip()
    if force_flag == '1':
        do_reflow = True
        app_logger.debug("Reflow OVERRIDE: force_reflow=1 → ON (SPA) for %s / %s / %s",
                         collection, book, section)
    elif force_flag == '0':
        do_reflow = False
        app_logger.debug("Reflow OVERRIDE: force_reflow=0 → OFF (SPA) for %s / %s / %s",
                         collection, book, section)
    else:
        do_reflow = _should_reflow(collection, book, raw)
        app_logger.debug("Reflow DECISION (SPA): do_reflow=%s for %s / %s / %s (mode=%s)",
                         do_reflow, collection, book, section, REFLOW_MODE)

    # NEW (2026-12-13): Savitri canto? (drives line numbering below). Looked
    # up before the block loop because it also switches off subheading
    # detection: Savitri cantos have no subheadings, and the heuristic was
    # turning four verse lines (e.g. I.4 "Who are overseers of Fate and Chance
    # and Will") into bold headings and knocking the line count off by one.
    sref = None
    if collection == savitri_lines.COLLECTION and not do_reflow:
        sref = savitri_lines.canto_index(str(DB_PATH), str(OUT_BASE))[0].get((book, section))

    blocks = []
    raw_blocks = re.split(r'\n\s*\n+', raw)

    for blk in raw_blocks:
        if not blk.strip():
            continue

        # CHANGED: pre-split each raw block on standalone date headings so
        # Agenda-style "October 5, 1963" lines get their own date_heading
        # block instead of being merged into the following paragraph by reflow.
        for kind, sub_lines in _split_block_on_dates(blk.splitlines()):
            if kind == 'date_heading':
                blocks.append({'type': 'date_heading', 'text': sub_lines[0]})
                continue

            # CHANGED (2026-05-25): split out subsection headings here too so
            # the SPA's /api/chapter response carries 'subheading' blocks.
            # Without this, ChapterPage.jsx receives the heading glued to the
            # next paragraph and renders e.g. "The Teaching of the GitaThis
            # world is as the Gita describes it…".
            # CHANGED (2026-12-13): not for Savitri cantos — see `sref` above.
            sub_blocks = [('lines', sub_lines)] if sref else _split_block_on_subheadings(sub_lines)
            for kind2, sub_lines2 in sub_blocks:
                if kind2 == 'subheading':
                    blocks.append({'type': 'subheading', 'text': sub_lines2[0]})
                    continue

                lines = sub_lines2
                if do_reflow:
                    reflowed = _reflow_lines_for_prose(lines, width=90)
                    if not reflowed:
                        continue
                    if all(line.strip() == '*' for line in reflowed if line.strip()):
                        blocks.append({'type':'hr'})
                    else:
                        para: List[str] = []
                        for line in reflowed + [""]:
                            if not line.strip():
                                if para:
                                    blocks.append({'type':'lines','lines':para})
                                    para=[]
                            else:
                                para.append(line)
                else:
                    if all(line.strip() == '*' for line in lines):
                        blocks.append({'type':'hr'})
                    else:
                        wrapped = []
                        for line in lines:
                            nline = unicodedata.normalize('NFKC', line)
                            # CHANGED (2026-12-01): split on inline verse breaks
                            # before wrapping — see _BR_SPLIT_RE.
                            for part in _BR_SPLIT_RE.split(nline):
                                wrapped.extend(textwrap.wrap(part, width=100) or [''])
                        blocks.append({'type':'lines','lines':wrapped})

    # NEW (2026-12-13): Savitri cantos get per-line numbers (`nums` on each
    # 'lines' block) plus the canto's Book/Canto label, so the reader can show
    # and copy "Book One, Canto One, Lines 10–15". Verse only (sref is None
    # under a forced reflow, which merges lines).
    savitri_ref = None
    if sref:
        savitri_lines.number_blocks(blocks, raw)
        # CHANGED (2026-12-14): + slug, so the reader on /savitri/<book>/<canto>
        # knows which chapter it is showing (First/Last link hiding).
        savitri_ref = {k: sref[k] for k in ('book', 'canto', 'label', 'slug')}

    # nav + title
    # CHANGED (b.5): pull parent_toc_title alongside section_filename so we can
    # surface the journal-sub-section breadcrumb in the SPA chapter header.
    # CHANGED: also pull non_content so prev/next/first/last skip TOC and
    # Publisher's Note sections (non_content=1). They have no clickable entries
    # so landing on them via nav is a dead-end for the reader.
    conn = sqlite3.connect(str(DB_PATH))
    # CHANGED: also pull slug + book_slug so /api/chapter can return slug-based
    # nav targets. With the SPA migration, chapter URLs are /read/<coll>/<book>/<slug>
    # and the prev/next links must build new /read/... URLs — which requires
    # knowing each neighbor's slug, not just its section_filename.
    cur = conn.execute(
        "SELECT section_filename, parent_toc_title, non_content, slug, book_slug FROM chapters "
        "WHERE collection_folder=? AND book_folder=? "
        "ORDER BY CAST(chapter AS INTEGER)",
        (collection, book)
    )
    section_rows = cur.fetchall()
    sections = [r[0] for r in section_rows]
    section_parents = [r[1] or '' for r in section_rows]
    section_non_content = [bool(r[2]) for r in section_rows]  # CHANGED: TOC flag per section
    section_slugs = [r[3] or '' for r in section_rows]        # CHANGED: per-section slug for /read URL building
    book_slug = next((r[4] for r in section_rows if r[4]), '')  # CHANGED: same for every row, take first non-empty
    cur = conn.execute(
        # CHANGED (2026-12-25): + pdf_file, to look up the author.
        "SELECT book_title, pdf_file FROM chapters "
        "WHERE collection_folder=? AND book_folder=? LIMIT 1",
        (collection, book)
    )
    row = cur.fetchone()
    conn.close()

    fallback_title = re.sub(
        r'(?<=[a-z])(?=[A-Z])', ' ',
        re.sub(r'^\d+', '', book)
    ).title()
    book_title = row[0] if row and row[0] else fallback_title

    # CHANGED: indices of content-only sections, used for nav so Prev/Next/
    # First/Last never point to a TOC or Publisher's Note. The full `sections`
    # list is preserved for `sections.index(section)` so direct URLs to a TOC
    # page (bookmarks) still render — we only hide them from navigation.
    content_idxs = [i for i, nc in enumerate(section_non_content) if not nc]

    # CHANGED (2026-04-19): also compute first/last section_filename so the SPA
    # can render jump-to-start and jump-to-end links alongside prev/next. These
    # are None when the book has 0 sections, or equal to prev/next when the
    # current chapter is already at the boundary (client decides whether to
    # hide or just visually disable).
    # CHANGED: first/last now point at the first/last content sections, not the
    # raw section list — otherwise [« First] in book 28 lands on the Publisher's
    # Note (section_01), the very dead-end we're trying to hide.
    first_section = sections[content_idxs[0]] if content_idxs else None
    last_section = sections[content_idxs[-1]] if content_idxs else None
    # CHANGED: parallel slug accessors so the SPA can build /read/<coll>/<book>/<slug>
    # nav links without a second roundtrip. Empty string when slug is missing
    # (legacy rows that predate the slug column).
    first_slug = section_slugs[content_idxs[0]] if content_idxs else ''
    last_slug = section_slugs[content_idxs[-1]] if content_idxs else ''
    try:
        idx = sections.index(section)
        # CHANGED: walk past non_content neighbors so prev/next skip TOC pages.
        prev_idx = next((i for i in reversed(content_idxs) if i < idx), None)
        next_idx = next((i for i in content_idxs if i > idx), None)
        prev_section = sections[prev_idx] if prev_idx is not None else None
        next_section = sections[next_idx] if next_idx is not None else None
        # CHANGED: matching slugs for prev/next (empty when neighbor is None).
        prev_slug = section_slugs[prev_idx] if prev_idx is not None else ''
        next_slug = section_slugs[next_idx] if next_idx is not None else ''
        # NEW (b.5): current section's breadcrumb (empty for TOC-level entries)
        parent_toc_title = section_parents[idx]
    except ValueError:
        prev_section = next_section = None
        prev_slug = next_slug = ''
        parent_toc_title = ''

    # NEW (2026-12-14): main address (/savitri/<book>/<canto>) of each nav
    # target that is a Savitri canto, '' otherwise; the reader links there.
    _cantos = (savitri_lines.canto_index(str(DB_PATH), str(OUT_BASE))[0]
               if collection == savitri_lines.COLLECTION else {})
    savitri_nav = {
        name: (savitri_lines.canto_path(_cantos[(book, target)])
               if (book, target) in _cantos else '')
        for name, target in (('prev', prev_section), ('next', next_section),
                             ('first', first_section), ('last', last_section))
    }

    return jsonify({
        'blocks'      : blocks,
        'book_title'  : book_title,
        # NEW (2026-12-25): disciples' books only, '' otherwise — see _byline.
        'author'      : _byline(collection, row[1]) if row else '',
        'prev_section': prev_section,
        'next_section': next_section,
        # CHANGED (2026-04-19): boundary links so readers can jump to the start
        # or end of the book without clicking prev/next N times.
        'first_section': first_section,
        'last_section': last_section,
        # CHANGED: slug-form versions of nav targets. Empty string for boundaries
        # or for legacy rows without slugs; the SPA falls back to /chapter?... in
        # that case so old data still works.
        'prev_slug': prev_slug,
        'next_slug': next_slug,
        'first_slug': first_slug,
        'last_slug': last_slug,
        'book_slug': book_slug,
        # NEW (b.5): Pass-3 sub-section breadcrumb; ChapterPage.jsx renders
        # "from <parent_toc_title>" under the book title when non-empty.
        'parent_toc_title': parent_toc_title,
        # CHANGED (2026-04-20): expose reflow decision so the SPA can preserve
        # verse line breaks (Savitri etc.) instead of joining lines with spaces.
        # When reflowed=False the frontend must keep per-line breaks (<br/>);
        # when True it can join with spaces so the browser word-wraps prose.
        'reflowed': do_reflow,
        # NEW (2026-12-13): {book, canto, label} for Savitri cantos, else null.
        'savitri': savitri_ref,
        # NEW (2026-12-14): {prev, next, first, last} → /savitri/<book>/<canto> or ''.
        'savitri_nav': savitri_nav,
    }), 200


# NEW (2026-12-13): stable share link for a Savitri line, e.g. /savitri/1/1/10
# = Book One, Canto One, line 10. Copied verses carry this URL. The reader
# scrolls to and highlights the sentence holding `line`.
# CHANGED (2026-12-14): now 301s to the canto's own page /savitri/1/1?line=10
# (was a 302 to the canto's /read/<slug>, which changes on re-splits). In
# production nginx sends only crawlers and link-preview bots here; readers get
# the React app, which does the same redirect (DEPLOY.md § 2.5e).
@main.route('/savitri/<int:book>/<int:canto>/<int:line>', methods=['GET'])
def savitri_line_link(book, canto, line):
    sref = savitri_lines.canto_index(str(DB_PATH), str(OUT_BASE))[1].get((book, canto))
    if not sref:
        abort(404, "No such Savitri book and canto")
    return redirect(f"{savitri_lines.canto_path(sref)}?line={line}", code=301)


# NEW (2026-12-14): a Savitri canto's main address, e.g. /savitri/1/1 = Book One,
# Canto One (like savitri.in/1/1). Book and canto numbers never change, unlike
# the chapter slug, so links and search rankings survive a re-split. The canto's
# /read/ URL 301s here. Crawlers get this page; readers get the React app.
@main.route('/savitri/<int:book>/<int:canto>', methods=['GET'])
def savitri_canto_page(book, canto):
    sref = savitri_lines.canto_index(str(DB_PATH), str(OUT_BASE))[1].get((book, canto))
    if not sref:
        abort(404, "No such Savitri book and canto")
    return _render_chapter_template(savitri_lines.COLLECTION, sref['book_folder'], sref['section'])


# NEW (2026-12-14): the reader's data for /savitri/<book>/<canto>. Redirects to
# /api/chapter like /api/chapter_by_slug does, so all chapter logic stays there.
@main.route('/api/savitri_canto', methods=['GET'])
def savitri_canto_api():
    book = request.args.get('book', type=int)
    canto = request.args.get('canto', type=int)
    sref = savitri_lines.canto_index(str(DB_PATH), str(OUT_BASE))[1].get((book, canto))
    if not sref:
        return jsonify({'error': 'No such Savitri book and canto'}), 404
    return redirect(url_for('main.get_chapter',
                            collection_folder=savitri_lines.COLLECTION,
                            book_folder=sref['book_folder'],
                            section_filename=sref['section']), code=307)

# ──────────────────────────────────────────────────────────────────────
# NEW (b.3): slug-based chapter lookup
# ──────────────────────────────────────────────────────────────────────
# Resolves (collection_folder, book_slug, slug) → (book_folder, section_filename)
# via chapters.db, then 307-redirects to the canonical /api/chapter endpoint so
# all reflow / nav / title logic stays in one place. Returns 404 if the slug
# pair doesn't match any indexed section. The slug columns are populated by
# build_chapter_index.py from metadata.json; rebuild chapters.db after running
# backfill_slugs.py (or a fresh split_pdf.py) for this lookup to resolve.
@main.route('/api/chapter_by_slug', methods=['GET'])
def chapter_by_slug():
    collection = request.args.get('collection_folder', '').strip()
    book_slug  = request.args.get('book_slug', '').strip()
    slug       = request.args.get('slug', '').strip()
    if not (collection and book_slug and slug):
        return jsonify({'error': 'collection_folder, book_slug and slug are required'}), 400

    conn = sqlite3.connect(str(DB_PATH))
    try:
        row = conn.execute(
            """
            SELECT book_folder, section_filename
              FROM chapters
             WHERE collection_folder = ?
               AND book_slug = ?
               AND slug = ?
             LIMIT 1
            """,
            (collection, book_slug, slug),
        ).fetchone()
    finally:
        conn.close()

    if not row:
        return jsonify({'error': 'slug not found'}), 404

    book_folder, section_filename = row
    # Forward extra args (force_reflow, etc.) so the redirect is transparent.
    forwarded = {
        'collection_folder': collection,
        'book_folder':       book_folder,
        'section_filename':  section_filename,
    }
    for passthrough in ('force_reflow',):
        val = request.args.get(passthrough)
        if val is not None:
            forwarded[passthrough] = val

    target = url_for('main.get_chapter', **forwarded)
    return redirect(target, code=307)


@main.route('/api/chapter_meta', methods=['GET'])
def chapter_meta():
    collection = request.args.get('collection_folder', '').strip()
    book       = request.args.get('book_folder', '').strip()
    section    = request.args.get('section_filename', '').strip()
    if not (collection and book and section):
        abort(400, "collection_folder, book_folder and section_filename are required")

    conn = sqlite3.connect(str(DB_PATH))
    # CHANGED (b.5): include parent_toc_title so chapter_meta can surface the
    # journal-sub-section breadcrumb to any caller.
    cursor = conn.execute(
        """
        SELECT section_filename, parent_toc_title FROM chapters
         WHERE collection_folder=? AND book_folder=?
         ORDER BY CAST(chapter AS INTEGER)
        """,
        (collection, book)
    )
    meta_rows = cursor.fetchall()
    sections = [r[0] for r in meta_rows]
    section_parents = [r[1] or '' for r in meta_rows]

    cursor = conn.execute(
        """
        SELECT book_title FROM chapters
         WHERE collection_folder=? AND book_folder=?
         LIMIT 1
        """,
        (collection, book)
    )
    row = cursor.fetchone()
    fallback = re.sub(r'(?<=[a-z])(?=[A-Z])', ' ',
               re.sub(r'^\d+', '', book)).title()
    book_title = row[0] if row and row[0] else fallback
    conn.close()

    try:
        idx = sections.index(section)
    except ValueError:
        prev_section = next_section = None
        parent_toc_title = ''
    else:
        prev_section = sections[idx-1] if idx > 0 else None
        next_section = sections[idx+1] if idx < len(sections)- 1 else None
        parent_toc_title = section_parents[idx]  # NEW (b.5)

    return jsonify({
        'prev_section': prev_section,
        'next_section': next_section,
        'book_title': book_title,
        'parent_toc_title': parent_toc_title,  # NEW (b.5)
    })


# ──────────────────────────────────────────────────────────────────────
# NEW: book listing for the SPA's Books quick-picker
# ──────────────────────────────────────────────────────────────────────
# Returns one row per book with its display fields and the slug of the
# first content chapter, so the SPA can build a /read/<coll>/<book>/<slug>
# URL that opens the book at its opening section. Cached against
# chapters.db's mtime so a sync_from_splitter.sh refresh is picked up
# automatically without restarting gunicorn.
_BOOKS_CACHE: Dict[str, object] = {'mtime': None, 'data': None}


@main.route('/api/books', methods=['GET'])
def list_books():
    """List all books with their first content chapter slug.

    Used by frontend/src/components/BooksMenu.jsx to populate the global
    nav's "Books" picker. One JSON array, sorted by group_name then title.
    Excludes books with no slug-bearing content chapters (legacy rows that
    predate the slug column would otherwise produce un-navigable entries).
    """
    try:
        mtime = DB_PATH.stat().st_mtime
    except OSError:
        return jsonify({'error': 'chapters.db not available'}), 503

    # CHANGED: mtime-keyed cache so a fresh chapters.db (mv'd in by
    # sync_from_splitter.sh / DEPLOY.md §3) invalidates automatically on
    # the next request — no gunicorn restart required just to refresh.
    if _BOOKS_CACHE['data'] is not None and _BOOKS_CACHE['mtime'] == mtime:
        return jsonify(_BOOKS_CACHE['data']), 200

    conn = sqlite3.connect(str(DB_PATH))
    try:
        # CHANGED: per-book pick the lowest CAST(chapter AS INTEGER) row
        # where non_content=0 (skip TOC / Publisher's Note pages so the
        # picker lands on actual reading material) AND slug is populated
        # (legacy rows without slugs can't be deep-linked via /read/...).
        # The CTE finds the qualifying chapter number per book; the outer
        # SELECT joins back to recover the row's display fields + slug.
        # CHANGED: also pull pdf_file so the picker can offer a "PDF" link
        # next to each book that opens the source PDF in a new tab.
        rows = conn.execute("""
            WITH first_content AS (
              SELECT book_folder,
                     MIN(CAST(chapter AS INTEGER)) AS first_chapter
                FROM chapters
               WHERE COALESCE(non_content, 0) = 0
                 AND COALESCE(slug, '') <> ''
                 AND COALESCE(book_slug, '') <> ''
               GROUP BY book_folder
            )
            SELECT c.collection_folder,
                   c.book_folder,
                   c.book_title,
                   c.book_slug,
                   c.author,
                   c.group_name,
                   c.slug       AS first_slug,
                   c.pdf_file
              FROM chapters c
              JOIN first_content fc
                ON fc.book_folder = c.book_folder
               AND CAST(c.chapter AS INTEGER) = fc.first_chapter
             WHERE COALESCE(c.book_slug, '') <> ''
               AND COALESCE(c.slug, '') <> ''
             ORDER BY c.group_name COLLATE NOCASE, c.book_title COLLATE NOCASE
        """).fetchall()
    finally:
        conn.close()

    books = []
    seen = set()  # CHANGED: defend against duplicates if two sections share
                  # the same MIN(chapter) value (theoretical; not seen today).
    for r in rows:
        collection, book_folder, title, book_slug, author, group, first_slug, pdf_file = r
        if not (collection and title and book_slug and first_slug):
            # Skip the malformed Nolini-Kanta-Gupta-Seer-Poets row (empty
            # collection + title) and any row missing identifiers we need
            # to build the chapter URL.
            continue
        key = (collection, book_folder)
        if key in seen:
            continue
        seen.add(key)

        # CHANGED (2026-07-11): build pdf_url from the mapping's "folder"
        # tag via _pdf_rel_path (same convention as the search-result
        # enrichment block) instead of deriving the subfolder from the
        # author field, which is now a display name. None of this checks
        # the file actually exists — caller will see a 404 from
        # /api/pdfs/... if it doesn't, which is the same failure mode the
        # search-result PDF link has had since launch.
        pdf_url = ''
        if pdf_file:
            pdf_url = url_for('main.serve_pdf',
                              filename=_pdf_rel_path(collection, pdf_file))

        books.append({
            'collection': collection,
            'book_folder': book_folder,
            'title': title,
            'book_slug': book_slug,
            # CHANGED (2026-12-25): name from book_mapping.json, DB as fallback.
            'author': _AUTHOR_BY_FILE.get(pdf_file) or author or '',
            # NEW (2026-12-25): shown beside the title in the Books menu.
            'byline': _byline(collection, pdf_file),
            'group_name': group or '',
            'first_slug': first_slug,
            'pdf_url': pdf_url,
        })

    _BOOKS_CACHE['mtime'] = mtime
    _BOOKS_CACHE['data'] = books
    return jsonify(books), 200


# ──────────────────────────────────────────────────────────────────────
# SEO: bot-rendered homepage (/)
# ──────────────────────────────────────────────────────────────────────
# CHANGED (2026-05-25): Flask-rendered homepage for crawlers. nginx routes
# / to this when $is_bot matches (see DEPLOY.md §2.5); humans still hit the
# React SPA. Solves the "Referring page: None detected" problem in Search
# Console — without an HTML hub, Googlebot saw the JS-only Books modal
# as a dead-end and could only discover chapter URLs via sitemap.xml.
# Mirrors the data-shape of /api/books (same CTE) but groups by group_name
# for a TOC-style page rather than a flat JSON array.

@main.route('/', methods=['GET'])
def home_page():
    conn = sqlite3.connect(str(DB_PATH))
    try:
        rows = conn.execute("""
            WITH first_content AS (
              SELECT book_folder,
                     MIN(CAST(chapter AS INTEGER)) AS first_chapter
                FROM chapters
               WHERE COALESCE(non_content, 0) = 0
                 AND COALESCE(slug, '') <> ''
                 AND COALESCE(book_slug, '') <> ''
               GROUP BY book_folder
            )
            SELECT c.collection_folder,
                   c.book_title,
                   c.book_slug,
                   c.author,
                   c.group_name,
                   c.slug AS first_slug,
                   c.pdf_file  -- CHANGED (2026-12-25): to look up the author
              FROM chapters c
              JOIN first_content fc
                ON fc.book_folder = c.book_folder
               AND CAST(c.chapter AS INTEGER) = fc.first_chapter
             WHERE COALESCE(c.book_slug, '') <> ''
               AND COALESCE(c.slug, '') <> ''
             ORDER BY c.group_name COLLATE NOCASE, c.book_title COLLATE NOCASE
        """).fetchall()
    finally:
        conn.close()

    # CHANGED: group by group_name, dedupe by (collection, book_slug) since
    # multiple sections in a book can tie on MIN(chapter) — same defensive
    # check /api/books does at line ~1389.
    groups: List[Tuple[str, List[Dict]]] = []
    current_group = None
    current_books: List[Dict] = []
    seen = set()
    for coll, title, book_slug, author, group, first_slug, pdf_file in rows:
        if not (coll and title and book_slug and first_slug):
            continue
        key = (coll, book_slug)
        if key in seen:
            continue
        seen.add(key)
        if group != current_group:
            if current_group is not None:
                groups.append((current_group, current_books))
            current_group = group
            current_books = []
        current_books.append({
            'collection': coll,
            'title': title,
            'book_slug': book_slug,
            # CHANGED (2026-12-25): name from book_mapping.json, DB as fallback.
            'author': _AUTHOR_BY_FILE.get(pdf_file) or author or '',
            'first_slug': first_slug,
        })
    if current_group is not None:
        groups.append((current_group, current_books))

    return render_template('home.html', groups=groups)


# ──────────────────────────────────────────────────────────────────────
# SEO: /sitemap.xml + /robots.txt
# ──────────────────────────────────────────────────────────────────────
# CHANGED (2026-05-23): expose every readable chapter URL as a sitemap
# so Google + Bing can discover the corpus without crawling the SPA. The
# document is built from chapters.db at request time — small enough
# (~6k URLs) that a per-request query is cheap, and always up to date
# without a rebuild step. robots.txt points crawlers at the sitemap.

# CHANGED: canonical host for sitemap entries. Hard-coded today since the
# alias decision (sunlitpath.in vs collectedworks) is "both work for now".
# Switch this constant when you pick a canonical.
SITEMAP_BASE_URL = "https://ask.collectedworksofsriaurobindo.com"


@main.route('/sitemap.xml', methods=['GET'])
def sitemap_xml():
    conn = sqlite3.connect(str(DB_PATH))
    try:
        # CHANGED (2026-08-01): collect the pages that _is_indexable() rejects,
        # so the sitemap lists exactly what the pages themselves say is
        # indexable. Two groups: fragments of any kind, and non_content rows
        # short enough to really be front matter.
        #
        # The byte-length prefilters keep this cheap. Measuring plain-text length
        # means stripping markup, and doing that for all ~7k chapters costs ~3s
        # of CPU per request — too much for a public endpoint. Plain text is
        # never longer than the raw bytes, so any row above a byte cutoff is
        # safely above the corresponding character threshold and needn't be read.
        # Each cutoff leaves ~3x headroom for markup and multi-byte characters.
        # length(cast(... as blob)) rather than length(): the latter counts
        # characters only up to the first NUL byte, and some rows contain one.
        def _plain_len(content):
            return len(_WS_RX.sub(' ', _TAG_RX.sub('', content or '')).strip())

        unindexable = {
            (coll, book_folder, section_filename)
            for coll, book_folder, section_filename, content, non_content in conn.execute(
                """
                SELECT collection_folder, book_folder, section_filename, content, non_content
                  FROM chapters
                 WHERE length(cast(content as blob)) < ?
                """,
                (FRONT_MATTER_MAX_CHARS * 3,)
            )
            if not _is_indexable(_plain_len(content), bool(non_content))
        }
        rows = conn.execute(
            """
            SELECT DISTINCT collection_folder, book_folder, book_slug, slug, section_filename
              FROM chapters
             WHERE slug IS NOT NULL AND slug != ''
               AND book_slug IS NOT NULL AND book_slug != ''
            """
        ).fetchall()
    finally:
        conn.close()

    # CHANGED (2026-07-30): emit <lastmod> per URL, taken from the mtime of the
    # chapter's source .txt in out_chapters/. Without it a content-only deploy
    # (e.g. the 2026-07-23 running-header fix, which changed visible text in 43
    # books) gives crawlers no signal that anything changed, so corrected pages
    # are re-indexed only on Google's organic schedule. rsync -a preserves
    # mtimes, so the prod files carry the date the splitter actually wrote them.
    #
    # Path note: a chapter's directory is NOT always OUT_BASE/<collection>/<book>
    # — disciple books nest an extra author level (disciples/<author>/<book>/).
    # The per-chapter resolver elsewhere in this file uses rglob(), which is far
    # too slow at ~7k URLs, so index the whole tree in one walk and key on
    # (collection, book-dir name, filename).
    mtimes = {}
    for dirpath, _dirs, files in os.walk(OUT_BASE):
        d = Path(dirpath)
        try:
            coll_part = d.relative_to(OUT_BASE).parts[0]
        except (ValueError, IndexError):
            continue
        for fn in files:
            if fn.startswith('section_') and fn.endswith('.txt'):
                try:
                    mtimes[(coll_part, d.name, fn)] = (d / fn).stat().st_mtime
                except OSError:
                    pass

    url_parts = []
    savitri_cantos = savitri_lines.canto_index(str(DB_PATH), str(OUT_BASE))[0]  # NEW (2026-12-14)
    newest = 0.0
    skipped_thin = 0
    skipped_duplicate = 0
    for coll, book_folder, book_slug, slug, section_filename in rows:
        # CHANGED (2026-08-01): these pages serve noindex, so keep them out of
        # the sitemap too.
        if (coll, book_folder, section_filename) in unindexable:
            skipped_thin += 1
            continue
        # CHANGED (2026-08-02): a duplicate copy points its canonical at the
        # primary, and a sitemap should only list canonical URLs.
        if f"{coll}/{book_slug}/{slug}" in CANONICAL_OVERRIDES:
            skipped_duplicate += 1
            continue
        # escape() handles the rare slugs with & or special chars; the data
        # in chapters.db is alnum + hyphens almost universally but be safe.
        loc = f"{SITEMAP_BASE_URL}/read/{escape(coll)}/{escape(book_slug)}/{escape(slug)}"
        # NEW (2026-12-14): Savitri cantos are listed at /savitri/<book>/<canto>,
        # their main address; the /read/ URL 301s there.
        canto = savitri_cantos.get((book_folder, section_filename)) if coll == savitri_lines.COLLECTION else None
        if canto:
            loc = f"{SITEMAP_BASE_URL}{savitri_lines.canto_path(canto)}"
        lastmod = ''
        mtime = mtimes.get((coll, book_folder, section_filename))
        if mtime:
            newest = max(newest, mtime)
            lastmod = f'<lastmod>{time.strftime("%Y-%m-%d", time.gmtime(mtime))}</lastmod>'
        # No .txt on disk (row present in the index only) — still list the URL,
        # just without a lastmod claim.
        url_parts.append(
            f'<url><loc>{loc}</loc>{lastmod}<changefreq>monthly</changefreq><priority>0.8</priority></url>'
        )

    app_logger.info("sitemap.xml: %d URLs, %d fragments skipped, %d duplicates skipped",
                    len(url_parts), skipped_thin, skipped_duplicate)

    home_lastmod = (
        f'<lastmod>{time.strftime("%Y-%m-%d", time.gmtime(newest))}</lastmod>' if newest else ''
    )
    # CHANGED (2026-08-01): list the per-book chapter indexes too. They're the
    # hubs that put every chapter two hops from the homepage, so they should be
    # crawled early — higher priority than an individual chapter.
    book_parts = []
    seen_books = set()
    for coll, _book_folder, book_slug, _slug, _section_filename in rows:
        if (coll, book_slug) in seen_books:
            continue
        seen_books.add((coll, book_slug))
        book_parts.append(
            f'<url><loc>{SITEMAP_BASE_URL}/books/{escape(coll)}/{escape(book_slug)}</loc>'
            f'{home_lastmod}<changefreq>weekly</changefreq><priority>0.9</priority></url>'
        )

    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        # Homepage — search interface; stamped with the newest chapter mtime.
        f'<url><loc>{SITEMAP_BASE_URL}/</loc>{home_lastmod}<changefreq>weekly</changefreq><priority>1.0</priority></url>',
    ]
    parts.extend(book_parts)
    parts.extend(url_parts)
    parts.append('</urlset>')

    return ('\n'.join(parts), 200, {'Content-Type': 'application/xml; charset=utf-8'})


@main.route('/robots.txt', methods=['GET'])
def robots_txt():
    # CHANGED (2026-05-23): explicit robots.txt with sitemap pointer.
    # Previously a static placeholder under /usr/share/nginx/html/robots.txt
    # was served by nginx; we now overrule it with a Flask route so the
    # Sitemap: directive always reflects the live host.
    body = (
        "User-agent: *\n"
        "Disallow:\n"
        f"Sitemap: {SITEMAP_BASE_URL}/sitemap.xml\n"
    )
    return (body, 200, {'Content-Type': 'text/plain; charset=utf-8'})
