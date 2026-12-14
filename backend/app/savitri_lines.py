# backend/app/savitri_lines.py
# NEW (2026-12-13): Book / Canto / Line references for Savitri.
#
# Why: readers quote Savitri on WhatsApp and elsewhere, and the standard way to
# cite it is "Book One, Canto One, Lines 10–15". The reader shows that reference
# beside each sentence, copies it with the verse, and links to it via the
# stable /savitri/<book>/<canto>/<line> URL (which survives slug churn).
#
# How: line numbers are computed at request time from the canto's text file —
# nothing is stored, so chapters.db rebuilds and the sunlitpath-media pipeline
# are unaffected. A verse line is every non-empty line except the two italic
# headings at the top of each canto ("Canto One" / "The Symbol Dawn"), repeats
# of those headings (stray running heads, e.g. "Death in the Forest" in Book
# Eight), and the "END OF CANTO …" / "THE END" closing labels. Counted that way
# the poem totals 23,837 lines, the published line count (see
# tests/test_savitri_lines.py).

import re
import sqlite3
import unicodedata
from functools import lru_cache
from pathlib import Path

COLLECTION = 'sriaurobindo'
BOOK_SLUG = 'savitri'

_NUM_WORDS = ['one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight',
              'nine', 'ten', 'eleven', 'twelve', 'thirteen', 'fourteen', 'fifteen']
_NUM = {w: i + 1 for i, w in enumerate(_NUM_WORDS)}

_BR_RE = re.compile(r'<br\s*/?>', re.I)
_TAG_RE = re.compile(r'<[^>]+>')
_BOOK_SLUG_RE = re.compile(r'book-([a-z]+)-')
_CANTO_SLUG_RE = re.compile(r'canto-([a-z]+)-')


def _plain(s: str) -> str:
    """Tag-free, NFKC-normalised, whitespace-collapsed text of one line."""
    s = _TAG_RE.sub('', _BR_RE.sub(' ', s))
    return ' '.join(unicodedata.normalize('NFKC', s).split())


@lru_cache(maxsize=4)
def canto_index(db_path: str, out_base: str):
    """Map every Savitri canto both ways.

    Returns (by_section, by_number):
      by_section[(book_folder, section_filename)] -> ref
      by_number[(book, canto)]                    -> ref
    where ref = {book, canto, label ("Book One, Canto One"), slug, path}.
    Cached for the process lifetime; gunicorn is restarted after every
    chapters.db swap anyway (DEPLOY.md).
    """
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT slug, book_folder, section_filename FROM chapters "
            "WHERE collection_folder=? AND book_slug=? "
            "ORDER BY CAST(chapter AS INTEGER)",
            (COLLECTION, BOOK_SLUG),
        ).fetchall()
    finally:
        conn.close()

    by_section, by_number = {}, {}
    book = None
    for slug, book_folder, section in rows:
        slug = slug or ''
        m = _BOOK_SLUG_RE.match(slug)
        if m and m.group(1) in _NUM:
            book = _NUM[m.group(1)]
            continue
        m = _CANTO_SLUG_RE.match(slug)
        if book and m and m.group(1) in _NUM:
            canto, canto_label = _NUM[m.group(1)], f'Canto {m.group(1).title()}'
        elif book and slug.startswith('epilogue-'):
            # Book Twelve has no cantos, only "Epilogue: The Return to Earth".
            canto, canto_label = 1, 'Epilogue'
        else:
            continue  # front matter, "Part One", note on the text …
        path = Path(out_base) / COLLECTION / book_folder / section
        if not path.exists():
            path = next(Path(out_base, COLLECTION).rglob(section), path)
        ref = {
            'book': book,
            'canto': canto,
            'label': f'Book {_NUM_WORDS[book - 1].title()}, {canto_label}',
            'slug': slug,
            'path': str(path),
            # CHANGED (2026-12-14): /savitri/<book>/<canto> is now the canto's
            # own page, so the by_number side must name the file to render.
            'book_folder': book_folder,
            'section': section,
        }
        by_section[(book_folder, section)] = ref
        by_number[(book, canto)] = ref
    return by_section, by_number


def canto_path(ref) -> str:
    """NEW (2026-12-14): the canto's main address, e.g. /savitri/1/1. Chapter
    slugs change when the PDF is re-split; book and canto numbers never do."""
    return f"/savitri/{ref['book']}/{ref['canto']}"


def _headings(raw_text: str) -> set:
    """Plain text of the two heading lines, whole and split at <br/>."""
    out = set()
    for line in [l for l in raw_text.splitlines() if l.strip()][:2]:
        out.add(_plain(line))
        out.update(_plain(part) for part in _BR_RE.split(line))
    out.discard('')
    return out


def _is_verse(plain: str, headings: set) -> bool:
    return bool(plain) and plain not in headings \
        and not plain.startswith('END OF') and plain != 'THE END'


def number_blocks(blocks: list, raw_text: str) -> int:
    """Add a parallel `nums` list (line number or None) to each 'lines' block
    of an /api/chapter response. Returns the canto's verse-line count."""
    headings = _headings(raw_text)
    n = 0
    for blk in blocks:
        if blk.get('type') != 'lines':
            continue
        nums = []
        for line in blk['lines']:
            if _is_verse(_plain(line), headings):
                n += 1
                nums.append(n)
            else:
                nums.append(None)
        blk['nums'] = nums
    return n


@lru_cache(maxsize=64)
def verse_lines(path: str) -> tuple:
    """Plain text of a canto's verse lines; index i is line i + 1."""
    raw = Path(path).read_text(encoding='utf-8')
    headings = _headings(raw)
    plains = (_plain(l) for l in raw.splitlines())
    return tuple(p for p in plains if _is_verse(p, headings))


def line_for_snippet(path: str, snippet: str):
    """Line number of the first <b>-highlighted line of an FTS snippet, or None.

    Snippet lines can be cut short at either end ("…A power of fallen"), so
    match by substring; when the text occurs on several lines, prefer the one
    whose neighbours also match the snippet's neighbouring lines.
    """
    raw_lines = snippet.split('\n')
    # Trim the snippet's cut-off marks before _plain: NFKC turns "…" into "...".
    s_lines = [_plain(l.strip().strip('…')) for l in raw_lines]
    k = next((i for i, l in enumerate(raw_lines) if '<b>' in l), None)
    if k is None or not s_lines[k]:
        return None
    target = s_lines[k]
    prev = next((s_lines[i] for i in range(k - 1, -1, -1) if s_lines[i]), '')
    nxt = next((s_lines[i] for i in range(k + 1, len(s_lines)) if s_lines[i]), '')

    lines = verse_lines(path)
    best, best_score = None, -1
    for i, line in enumerate(lines):
        if target not in line:
            continue
        score = (bool(prev) and i > 0 and prev in lines[i - 1]) + \
                (bool(nxt) and i + 1 < len(lines) and nxt in lines[i + 1])
        if score > best_score:
            best, best_score = i + 1, score
    return best
