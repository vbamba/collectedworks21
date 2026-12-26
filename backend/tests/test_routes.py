# backend/tests/test_routes.py
def test_search_rejects_non_integer_top_k(client):
    response = client.get('/api/search', query_string={'query': 'test', 'top_k': 'abc'})
    assert response.status_code == 400
    assert 'top_k' in response.get_json()['error']

def test_search_rejects_negative_top_k(client):
    response = client.get('/api/search', query_string={'query': 'test', 'top_k': '-1'})
    assert response.status_code == 400
    assert 'top_k' in response.get_json()['error']

def test_text_search_rejects_negative_limit(client):
    response = client.get('/api/text_search', query_string={'query': 'test', 'limit': '-1'})
    assert response.status_code == 400
    assert 'limit' in response.get_json()['error']

def test_serve_pdf_rejects_non_pdf_paths(client):
    response = client.get('/api/pdfs/not-a-pdf.txt')
    assert response.status_code == 404
    assert response.get_json()['error'] == 'File not found.'


# NEW (2026-08-01): SEO — retired /read/ URLs and fragment pages.
# The redirect cases read a pair out of the live map rather than hard-coding
# slugs, so regenerating slug_redirects.json after a rebuild can't stale them.
import re
import sqlite3

import pytest

from app import routes


def _redirect_pair():
    if not routes.SLUG_REDIRECTS:
        pytest.skip("no slug redirect map loaded")
    source = sorted(routes.SLUG_REDIRECTS)[0]
    return source, routes.SLUG_REDIRECTS[source]


def test_retired_slug_redirects_permanently(client):
    source, target = _redirect_pair()
    response = client.get(f'/read/{source}')
    assert response.status_code == 301
    assert response.headers['Location'].endswith(f'/read/{target}')


def test_retired_slug_redirect_keeps_query_string(client):
    source, target = _redirect_pair()
    response = client.get(f'/read/{source}', query_string={'query': 'divine'})
    assert response.status_code == 301
    assert response.headers['Location'] == f'/read/{target}?query=divine'


def test_unknown_slug_still_404s(client):
    response = client.get('/read/mother/agenda-vol-10/no-such-chapter-xyz')
    assert response.status_code == 404


def _fragment_chapter():
    """A chapter whose plain text is too short to be worth indexing."""
    conn = sqlite3.connect(str(routes.DB_PATH))
    try:
        rows = conn.execute(
            """
            SELECT collection_folder, book_slug, slug, content
              FROM chapters
             WHERE non_content = 0
               AND slug != '' AND book_slug != ''
               AND length(cast(content as blob)) < 600
            """
        ).fetchall()
    finally:
        conn.close()
    for collection, book_slug, slug, content in rows:
        plain = routes._WS_RX.sub(' ', routes._TAG_RX.sub('', content or '')).strip()
        if len(plain) < routes.MIN_INDEXABLE_CHARS:
            return f'{collection}/{book_slug}/{slug}'
    pytest.skip("no fragment chapters in this build")


def test_fragment_page_is_noindex(client):
    response = client.get(f'/read/{_fragment_chapter()}')
    assert response.status_code == 200
    assert b'<meta name="robots" content="noindex, follow">' in response.data


def test_sitemap_omits_fragment_pages(client):
    response = client.get('/sitemap.xml')
    assert response.status_code == 200
    assert f'/read/{_fragment_chapter()}<'.encode() not in response.data


def _substantial_chapters(limit=5):
    """Chapters far above the fragment threshold — these must stay indexable."""
    conn = sqlite3.connect(str(routes.DB_PATH))
    try:
        return conn.execute(
            """
            SELECT collection_folder, book_slug, slug
              FROM chapters
             WHERE non_content = 0
               AND slug != '' AND book_slug != ''
               AND length(cast(content as blob)) > 20000
             LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()


def test_substantial_chapters_are_indexable(client):
    """
    Regression guard (2026-08-01): the noindex length check once measured a
    single block of the page instead of the whole chapter, because the
    meta-description loop shadowed the variable holding the chapter text. Any
    chapter whose first paragraph was short got noindex — Karmayogin No 1, at
    9,709 characters, shipped that way. test_fragment_page_is_noindex did not
    catch it: a fragment's one block is short too, so it passed either way.
    """
    chapters = _substantial_chapters()
    assert chapters, "no substantial chapters found — check the test DB"
    for collection, book_slug, slug in chapters:
        response = client.get(f'/read/{collection}/{book_slug}/{slug}')
        assert response.status_code == 200
        assert b'name="robots"' not in response.data, \
            f'{book_slug}/{slug} is long but marked noindex'


def _legacy_chapter_params():
    conn = sqlite3.connect(str(routes.DB_PATH))
    try:
        row = conn.execute(
            """
            SELECT collection_folder, book_folder, section_filename, book_slug, slug
              FROM chapters
             WHERE non_content = 0 AND slug != '' AND book_slug != ''
             LIMIT 1
            """
        ).fetchone()
    finally:
        conn.close()
    if not row:
        pytest.skip("no chapters in the DB")
    return row


def test_legacy_chapter_url_redirects_permanently(client):
    collection, book_folder, section_filename, book_slug, slug = _legacy_chapter_params()
    response = client.get('/chapter', query_string={
        'collection_folder': collection,
        'book_folder': book_folder,
        'section_filename': section_filename,
        'query': 'divine',
    })
    assert response.status_code == 301
    assert response.headers['Location'] == f'/read/{collection}/{book_slug}/{slug}?query=divine'


def test_legacy_chapter_url_without_params_404s(client):
    assert client.get('/chapter').status_code == 404


def test_spa_tool_routes_are_noindex(client):
    for tool in routes._NOINDEX_SPA_ROUTES:
        response = client.get(f'/{tool}')
        assert response.status_code == 200, tool
        assert response.headers['X-Robots-Tag'] == 'noindex, follow', tool
        assert b'<meta name="robots" content="noindex, follow">' in response.data, tool


def test_mixed_case_slug_redirects_to_canonical_casing(client):
    collection, _book_folder, _section, book_slug, slug = _legacy_chapter_params()
    response = client.get(f'/read/{collection.capitalize()}/{book_slug}/{slug}')
    assert response.status_code == 301
    assert response.headers['Location'] == f'/read/{collection}/{book_slug}/{slug}'


def test_chapter_titles_are_unique_within_a_book(client):
    """
    Karmayogin's 33 chapters all titled themselves from the journal masthead
    because the title came from the page body. They now come from the TOC title,
    with an ordinal when siblings collide.
    """
    conn = sqlite3.connect(str(routes.DB_PATH))
    try:
        slugs = [r[0] for r in conn.execute(
            "SELECT slug FROM chapters WHERE book_slug = 'karmayogin' "
            "AND non_content = 0 AND slug != '' LIMIT 6"
        )]
    finally:
        conn.close()
    if len(slugs) < 2:
        pytest.skip("karmayogin not in this build")
    titles = []
    for slug in slugs:
        data = client.get(f'/read/sriaurobindo/karmayogin/{slug}').get_data(as_text=True)
        titles.append(data.split('<title>')[1].split('</title>')[0])
    assert len(set(titles)) == len(titles), f'duplicate titles: {titles}'


def test_substantial_non_content_page_is_indexable(client):
    """
    Regression guard (2026-08-01): non_content is a splitter heuristic for TOC /
    Publisher's Note front matter, and it misfires on list-like chapters — verse
    references, root indexes, diary entries. 227 flagged rows hold over 1,000
    characters, up to a 216,000-character Record of Yoga entry. Trusting the flag
    alone put noindex on all of them.
    """
    conn = sqlite3.connect(str(routes.DB_PATH))
    try:
        row = conn.execute(
            """
            SELECT collection_folder, book_slug, slug
              FROM chapters
             WHERE non_content = 1 AND slug != '' AND book_slug != ''
               AND length(cast(content as blob)) > 50000
             LIMIT 1
            """
        ).fetchone()
    finally:
        conn.close()
    if not row:
        pytest.skip('no large non_content rows in this build')
    collection, book_slug, slug = row
    response = client.get(f'/read/{collection}/{book_slug}/{slug}')
    assert response.status_code == 200
    assert b'name="robots"' not in response.data, \
        f'{book_slug}/{slug} is a large chapter but marked noindex'


def test_sitemap_and_noindex_agree(client):
    """A sitemap entry for a noindex page is a contradictory crawler signal."""
    sitemap = client.get('/sitemap.xml').get_data(as_text=True)
    conn = sqlite3.connect(str(routes.DB_PATH))
    try:
        rows = conn.execute(
            """
            SELECT collection_folder, book_slug, slug FROM chapters
             WHERE slug != '' AND book_slug != ''
             ORDER BY non_content DESC, length(cast(content as blob)) ASC LIMIT 15
            """
        ).fetchall()
    finally:
        conn.close()
    for collection, book_slug, slug in rows:
        path = f'/read/{collection}/{book_slug}/{slug}'
        listed = f'{path}<' in sitemap
        noindexed = b'name="robots"' in client.get(path).data
        assert listed != noindexed, f'{path}: in_sitemap={listed} noindex={noindexed}'


def test_book_index_lists_every_chapter(client):
    """The link-depth fix: one hub page per book listing all of its chapters."""
    conn = sqlite3.connect(str(routes.DB_PATH))
    try:
        collection, book_slug = conn.execute(
            "SELECT collection_folder, book_slug FROM chapters "
            "WHERE slug != '' AND book_slug != '' LIMIT 1"
        ).fetchone()
        expected = conn.execute(
            "SELECT count(*) FROM chapters WHERE collection_folder = ? AND book_slug = ? "
            "AND slug != ''", (collection, book_slug)).fetchone()[0]
    finally:
        conn.close()
    response = client.get(f'/books/{collection}/{book_slug}')
    assert response.status_code == 200
    found = response.get_data(as_text=True).count(f'href="/read/{collection}/{book_slug}/')
    assert found == expected, f'index lists {found} of {expected} chapters'


def test_book_index_404s_for_unknown_book(client):
    assert client.get('/books/sriaurobindo/no-such-book').status_code == 404


def test_crawl_depth_is_two_hops(client):
    """Homepage → book index → chapter, for every book."""
    home = client.get('/').get_data(as_text=True)
    book_hrefs = re.findall(r'href="/books/([^"]+)"', home)
    assert len(book_hrefs) > 100, f'homepage links only {len(book_hrefs)} book indexes'
    index = client.get(f'/books/{book_hrefs[0]}')
    assert index.status_code == 200
    assert 'href="/read/' in index.get_data(as_text=True)


def test_chapter_links_to_its_book_index(client):
    """Gives each chapter a one-hop edge to all its siblings."""
    data = client.get('/read/mother/agenda-vol-10/january-29-1969').get_data(as_text=True)
    assert 'href="/books/mother/agenda-vol-10"' in data


def _canonical_pair():
    if not routes.CANONICAL_OVERRIDES:
        pytest.skip('no canonical overrides loaded')
    secondary = sorted(routes.CANONICAL_OVERRIDES)[0]
    return secondary, routes.CANONICAL_OVERRIDES[secondary]


def test_duplicate_copy_canonicals_to_primary(client):
    """
    Texts printed in two volumes used to self-canonicalise, leaving Google to
    pick a representative — reported as "Duplicate, Google chose different
    canonical than user".
    """
    secondary, primary = _canonical_pair()
    data = client.get(f'/read/{secondary}').get_data(as_text=True)
    assert f'rel="canonical" href="{routes.SITEMAP_BASE_URL}/read/{primary}"' in data


def test_primary_copy_still_self_canonicals(client):
    _secondary, primary = _canonical_pair()
    data = client.get(f'/read/{primary}').get_data(as_text=True)
    assert f'rel="canonical" href="{routes.SITEMAP_BASE_URL}/read/{primary}"' in data


def test_sitemap_lists_only_canonical_urls(client):
    sitemap = client.get('/sitemap.xml').get_data(as_text=True)
    listed = [k for k in routes.CANONICAL_OVERRIDES if f'/read/{k}<' in sitemap]
    assert not listed, f'non-canonical URLs in sitemap: {listed[:3]}'


def test_every_canonical_primary_is_indexable(client):
    """
    A canonical must point at a page that can actually be indexed. Three poems
    were first assigned primaries the splitter had flagged non_content (344-594
    characters, mistaken for front matter), so the secondary said "the real one
    is over there" while that page served noindex — neither copy would survive.
    """
    primaries = set(routes.CANONICAL_OVERRIDES.values())
    if not primaries:
        pytest.skip('no canonical overrides loaded')
    sitemap = client.get('/sitemap.xml').get_data(as_text=True)
    for primary in primaries:
        response = client.get(f'/read/{primary}')
        assert response.status_code == 200, primary
        assert b'name="robots"' not in response.data, f'{primary} is a noindex primary'
        assert f'/read/{primary}<' in sitemap, f'{primary} missing from sitemap'


def test_no_primary_is_a_positional_slug(client):
    """
    A `-2`…`-9` suffix is assigned by section order and moves when chapter
    boundaries change, so it must never be the canonical URL for a cluster.
    """
    import re as _re
    bad = [p for p in routes.CANONICAL_OVERRIDES.values() if _re.search(r'-[2-9]$', p)]
    assert not bad, f'positional slugs chosen as primary: {bad[:3]}'


def test_chapter_title_has_no_markup(client):
    """chap_heading carries <i> tags; they must not reach the <title>."""
    response = client.get('/read/mother/agenda-vol-13/february-7-1973')
    assert response.status_code == 200
    head = response.data.split(b'</title>')[0]
    assert b'&lt;i&gt;' not in head


# CHANGED (2026-12-01): regression for italic verse flattened into prose. The
# splitter used to join every all-italic line into one, so the 25-line Savitri
# epigraph of "Longings for the Mother" rendered as a single run-on paragraph.
# It now carries inline <br/> verse breaks; the reflowed /api/chapter output
# must keep all 24 of them.
def test_italic_verse_keeps_line_breaks(client):
    response = client.get('/api/chapter', query_string={
        'collection_folder': 'disciples',
        'book_folder': 'Indra-Sen-Longings-for-the-Mother',
        'section_filename': 'section_02_THE_MOTHER_AS_SAVITRI.txt',
    })
    assert response.status_code == 200
    text = ' '.join(l for b in response.get_json()['blocks'] for l in b.get('lines', []))
    assert 'wholly to know, <br/>She walked' in text
    assert text.count('<br/>') == 24


# CHANGED (2026-12-01): in the NON-reflow path each source line is textwrap'd
# and ChapterPage joins the pieces with <br/>, so inline verse breaks must be
# split out first or textwrap adds extra breaks next to them.
def test_non_reflow_path_splits_on_inline_verse_breaks():
    assert routes._BR_SPLIT_RE.split('<i>One, <br/>Two <br/>Three</i>') == \
        ['<i>One,', 'Two', 'Three</i>']


# CHANGED (2026-12-04): short Savitri quotes (2–3 lines) and quotes whose lines
# end in an empty "<i> </i>" span were still reflowed into prose in To Thee Our
# Infinite Gratitude. Both pages must now keep each verse line separate.
def _chapter_text(client, section):
    response = client.get('/api/chapter', query_string={
        'collection_folder': 'disciples',
        'book_folder': 'To-Thee-Our-Infinite-Gratitude',
        'section_filename': section,
    })
    assert response.status_code == 200
    return ' '.join(l for b in response.get_json()['blocks'] for l in b.get('lines', []))


def test_short_savitri_quotes_keep_line_breaks(client):
    text = _chapter_text(client, 'section_04_Sri_Aurobindo___I_am_here__I_am_here__.txt')
    assert 'stand unhelped</i><i> </i> <br/><i>On a dangerous brink' in text
    assert 'silence lone and lost <br/>Of a deciding hour' in text


def test_mixed_markup_savitri_quote_keeps_all_nine_lines(client):
    text = _chapter_text(client, 'section_06_The_Passing_of_Sri_Aurobindo.txt')
    start = text.index('As in a mystic and dynamic dance')
    end = text.index('Or golden temple door to things beyond.')
    assert text[start:end].count('<br/>') == 8


# CHANGED (2026-12-07): roman (upright) Savitri quotes in "The Mystery of 5th
# December 1950" were reflowed into the paragraph before them. The splitter
# now keeps their breaks as inline <br/> (enable_roman_verse_breaks).
def test_roman_savitri_quotes_keep_line_breaks(client):
    text = _chapter_text(client, 'section_09_The_Mystery_of_5th_December_1950.txt')
    assert 'fade out: <br/>A voyager upon uncharted routes <br/>Fronting' in text
    assert 'rendezvous: <br/>In my breast carrying' in text
    assert 'for the world... <br/>He who has found' in text


# NEW (2026-12-25): poems were run together as prose paragraphs.
@pytest.mark.parametrize('folder, prefix, is_verse', [
    ('02CollectedPoems', 'section_282_', True),    # The Island Sun: few blank lines
    ('02CollectedPoems', 'section_136_', True),    # Ilion, Book I: long lines
    ('02CollectedPoems', 'section_33_', True),     # long lines that wrap in print
    ('02CollectedPoems', 'section_175_', False),   # Notes: prose
    ('02CollectedPoems', 'section_44_', False),    # A Note on Love and Death: prose
    ('03-04CollectedPlaysAndStories', 'section_147_', False),  # a story
])
def test_poems_keep_their_lines_and_notes_do_not(folder, prefix, is_verse):
    path = next((routes.OUT_BASE / 'sriaurobindo' / folder).glob(prefix + '*.txt'))
    raw = path.read_text(encoding='utf-8')
    assert routes._should_reflow('sriaurobindo', folder, raw) is not is_verse
