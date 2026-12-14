# backend/tests/test_savitri_lines.py
# NEW (2026-12-13): Savitri Book / Canto / Line references. Runs against the
# live chapters.db + out_chapters text, like test_routes.py.
import pytest

from app import routes, savitri_lines


def _index():
    by_section, by_number = savitri_lines.canto_index(str(routes.DB_PATH), str(routes.OUT_BASE))
    if not by_number:
        pytest.skip("Savitri not in this chapters.db")
    return by_section, by_number


def _chapter(client, ref):
    res = client.get('/api/chapter_by_slug', follow_redirects=True, query_string={
        'collection_folder': 'sriaurobindo', 'book_slug': 'savitri', 'slug': ref['slug']})
    assert res.status_code == 200
    return res.get_json()


def test_every_canto_is_indexed():
    _, by_number = _index()
    # 49 cantos across 12 books + the Epilogue; Book Eight has only Canto Three.
    assert len(by_number) == 49
    assert (8, 3) in by_number and (8, 1) not in by_number
    assert by_number[(1, 2)]['label'] == 'Book One, Canto Two'
    assert by_number[(12, 1)]['label'] == 'Book Twelve, Epilogue'


def test_total_matches_published_line_count(client):
    # The reader's numbering (what users see and copy) must add up to the
    # poem's published 23,837 lines, and agree with the search-side numbering.
    _, by_number = _index()
    total = 0
    for ref in by_number.values():
        nums = [n for b in _chapter(client, ref)['blocks'] for n in b.get('nums', []) if n]
        assert nums == list(range(1, len(nums) + 1)), ref['label']
        assert len(nums) == len(savitri_lines.verse_lines(ref['path'])), ref['label']
        total += len(nums)
    assert total == 23837


def test_running_heads_and_end_labels_are_not_numbered(client):
    _, by_number = _index()
    lines = savitri_lines.verse_lines(by_number[(8, 3)]['path'])
    assert 'Death in the Forest' not in lines
    assert not any(l.startswith('END OF') for l in lines)


def test_known_line_numbers(client):
    _, by_number = _index()
    data = _chapter(client, by_number[(1, 1)])
    # CHANGED (2026-12-14): + slug.
    assert data['savitri'] == {'book': 1, 'canto': 1, 'label': 'Book One, Canto One',
                               'slug': by_number[(1, 1)]['slug']}
    numbered = {n: line for b in data['blocks'] if b.get('nums')
                for n, line in zip(b['nums'], b['lines']) if n}
    assert numbered[1] == 'IT WAS the hour before the Gods awake.'
    assert numbered[10] == 'A power of fallen boundless self awake'
    assert numbered[15] == 'And longed to reach its end in vacant Nought.'


def test_other_books_carry_no_savitri_ref(client):
    res = client.get('/api/chapter_by_slug', follow_redirects=True, query_string={
        'collection_folder': 'sriaurobindo', 'book_slug': 'letters-on-savitri', 'slug': 'part-i'})
    assert res.status_code == 200
    data = res.get_json()
    assert data['savitri'] is None
    assert not any('nums' in b for b in data['blocks'])


# CHANGED (2026-12-14): the share link now lands on the canto's own page.
def test_share_link_redirects_to_canto_line(client):
    _index()
    res = client.get('/savitri/1/1/10')
    assert res.status_code == 301
    assert res.headers['Location'].endswith('/savitri/1/1?line=10')
    assert client.get('/savitri/8/1/1').status_code == 404


def test_line_for_snippet():
    _, by_number = _index()
    path = by_number[(1, 1)]['path']
    snippet = ("…A power of fallen boundless self awake\nBetween the first and the last Nothingness,\n"
               "And longed to reach its end in <b>vacant Nought</b>.\nAs in a dark")
    assert savitri_lines.line_for_snippet(path, snippet) == 15
    # cut-off first line still resolves
    assert savitri_lines.line_for_snippet(path, "…of fallen <b>boundless</b> self awake\nBetween") == 10
    assert savitri_lines.line_for_snippet(path, "no highlight here") is None


def test_text_search_labels_savitri_hits(client):
    res = client.get('/api/text_search', query_string={'query': 'vacant Nought'})
    hit = next(r for r in res.get_json()['results'] if r.get('book_slug') == 'savitri')
    assert hit['savitri_ref'] == {'label': 'Book One, Canto One, Line 15', 'url': '/savitri/1/1/15'}


# NEW (2026-12-13): the crawler-facing page (chapter.html, served by Flask at
# /read/...) gets the same canto heading and subheading fix as the reader.
# CHANGED (2026-12-14): served at /savitri/<book>/<canto> now.
def _crawler_page(client, ref):
    res = client.get(f"/savitri/{ref['book']}/{ref['canto']}")
    assert res.status_code == 200
    return res.get_data(as_text=True)


def test_crawler_page_names_the_book_in_canto_heading(client):
    _, by_number = _index()
    html = _crawler_page(client, by_number[(3, 2)])
    assert '<i>Book Three, Canto Two</i>' in html
    # Book Twelve has no cantos, only the Epilogue.
    assert '<i>Book Twelve, Epilogue</i>' in _crawler_page(client, by_number[(12, 1)])


def test_crawler_page_has_no_verse_subheadings(client):
    # I.4: "Who are overseers of Fate and Chance and Will" is a verse line,
    # not a bold heading.
    _, by_number = _index()
    html = _crawler_page(client, by_number[(1, 4)])
    assert 'class="subheading"' not in html
    assert 'Who are overseers of Fate and Chance and Will' in html


# NEW (2026-12-14): <title> for Savitri pages. The heading's two printed lines
# ("Canto Two" / "The Adoration of the Divine Mother") used to be joined by a
# bare space, and the book was missing.
def _title(html):
    import re
    return re.search(r'<title>(.*?)</title>', html, re.S).group(1)


def test_canto_page_title_names_book_and_canto(client):
    _, by_number = _index()
    assert _title(_crawler_page(client, by_number[(3, 2)])) == \
        'Book Three, Canto Two: The Adoration of the Divine Mother — Savitri'
    assert _title(_crawler_page(client, by_number[(12, 1)])) == \
        'Book Twelve, Epilogue: The Return to Earth — Savitri'


def test_book_and_part_page_titles(client):
    for slug, title in [('book-one-the-book-of-beginnings', 'Book One: The Book of Beginnings — Savitri'),
                        ('part-two-books-iv-viii', 'Part Two: Books IV–VIII — Savitri'),
                        ('author-s-note', 'Author’s Note — Savitri')]:
        res = client.get(f'/read/sriaurobindo/savitri/{slug}')
        assert _title(res.get_data(as_text=True)) == title


def test_book_index_lists_the_same_titles(client):
    _index()
    html = client.get('/books/sriaurobindo/savitri').get_data(as_text=True)
    assert 'Book One, Canto One: The Symbol Dawn' in html
    # book pages are titled from their file name here, already punctuated
    assert 'Book One - The Book of Beginnings' in html
    assert 'Canto One The Symbol Dawn' not in html


# NEW (2026-12-14): /savitri/<book>/<canto> is each canto's main address. Book and
# canto numbers never change, so links and search rankings survive a re-split.
def test_canto_page_is_its_own_canonical(client):
    _index()
    html = client.get('/savitri/1/1').get_data(as_text=True)
    assert '<link rel="canonical" href="https://ask.collectedworksofsriaurobindo.com/savitri/1/1">' in html
    assert 'href="/savitri/1/2"' in html          # [Next Chapter]
    assert client.get('/savitri/8/1').status_code == 404


def test_read_url_of_a_canto_redirects_to_its_main_address(client):
    _, by_number = _index()
    res = client.get(f"/read/sriaurobindo/savitri/{by_number[(3, 2)]['slug']}?query=mother")
    assert res.status_code == 301
    assert res.headers['Location'].endswith('/savitri/3/2?query=mother')
    # non-canto pages (book headings, notes) keep their /read/ address
    assert client.get('/read/sriaurobindo/savitri/author-s-note').status_code == 200


def test_reader_api_by_canto_number(client):
    _index()
    data = client.get('/api/savitri_canto?book=1&canto=1', follow_redirects=True).get_json()
    assert data['savitri']['label'] == 'Book One, Canto One'
    assert data['savitri_nav']['next'] == '/savitri/1/2'
    assert client.get('/api/savitri_canto?book=8&canto=1').status_code == 404


def test_book_index_and_sitemap_use_canto_addresses(client):
    _, by_number = _index()
    html = client.get('/books/sriaurobindo/savitri').get_data(as_text=True)
    assert 'href="/savitri/1/1"' in html
    assert f"/read/sriaurobindo/savitri/{by_number[(1, 1)]['slug']}" not in html
    xml = client.get('/sitemap.xml').get_data(as_text=True)
    assert '/savitri/12/1</loc>' in xml
    assert f"/read/sriaurobindo/savitri/{by_number[(12, 1)]['slug']}<" not in xml
