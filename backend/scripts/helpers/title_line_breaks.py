# backend/scripts/helpers/title_line_breaks.py
# NEW (2026-12-14): report <title> headings that span a line break in the
# chapter text (the break is joined with a bare space). See BACKLOG.md § F.
# Run from backend/: python scripts/helpers/title_line_breaks.py
import sqlite3, re, collections, sys
sys.path.insert(0, '.')
from app import routes
R = routes
rows = sqlite3.connect(str(R.DB_PATH)).execute(
    "select collection_folder, book_folder, book_slug, section_filename from chapters order by collection_folder, book_folder, cast(chapter as integer)").fetchall()
hits = collections.defaultdict(list); total = 0
for coll, book, bslug, fn in rows:
    p = next((x for x in (R.OUT_BASE / coll).rglob(fn) if x.parent.name == book), None)
    if not p: continue
    raw = p.read_text(encoding='utf-8')
    plain_nl = re.sub(r'[ \t]+', ' ', R._TAG_RX.sub('', raw)).strip()
    flat = R._WS_RX.sub(' ', plain_nl).strip()
    toc = R._toc_title_from_filename(fn)
    t = R._trim_heading_to_toc(flat[:300], toc)
    if not t: continue
    total += 1
    # same trim on the newline-preserving text: does the matched prefix contain a break?
    nl = R._trim_heading_to_toc(re.sub(r'\n\s*', '\n', plain_nl)[:300], toc)
    if nl and '\n' in nl:
        hits[bslug or book].append(nl.replace('\n', ' ⏎ '))
print('titles from body text:', total, ' spanning a line break:', sum(map(len, hits.values())), 'in', len(hits), 'books')
for b, v in sorted(hits.items(), key=lambda kv: -len(kv[1]))[:40]:
    print(f'{len(v):4}  {b:45} e.g. {v[0][:70]!r}')
