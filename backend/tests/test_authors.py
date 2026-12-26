# backend/tests/test_authors.py
# NEW (2026-12-25): author names come from book_mapping.json, and the reading
# page shows them for disciples' books only. Runs against the live chapters.db.
import pytest


def _chapter(client, collection, book_slug, slug):
    return client.get('/api/chapter_by_slug', follow_redirects=True, query_string={
        'collection_folder': collection, 'book_slug': book_slug, 'slug': slug}).get_json()


def _books(client):
    return {b['book_slug']: b for b in client.get('/api/books').get_json()}


def test_disciple_book_names_its_author(client):
    assert _chapter(client, 'disciples', 'seer-poets', 'wordsworth')['author'] == 'Nolini Kanta Gupta'
    html = client.get('/read/disciples/seer-poets/wordsworth').get_data(as_text=True)
    assert '<title>WORDSWORTH — Seer Poets, Nolini Kanta Gupta</title>' in html
    assert '<div class="fst-italic text-muted">Nolini Kanta Gupta</div>' in html


@pytest.mark.parametrize('book_slug', ['light-to-superlight', 'savitri', 'agenda-vol-1'])
def test_no_author_line_for_various_or_the_main_works(client, book_slug):
    b = _books(client)[book_slug]
    assert _chapter(client, b['collection'], book_slug, b['first_slug'])['author'] == ''
    html = client.get(f"/read/{b['collection']}/{book_slug}/{b['first_slug']}",
                      follow_redirects=True).get_data(as_text=True)
    assert 'fst-italic text-muted' not in html


def test_book_lists_use_the_mapping_names(client):
    assert _books(client)['seer-poets']['author'] == 'Nolini Kanta Gupta'
    assert '<em>Nolini Kanta Gupta</em>' in client.get('/books/disciples/seer-poets').get_data(as_text=True)
    assert '<em>Nolini Kanta Gupta</em>' in client.get('/').get_data(as_text=True)


def test_compiler_is_credited_as_selecting(client):
    html = client.get('/books/disciples/thoughts-from-sri-aurobindo').get_data(as_text=True)
    assert 'Thoughts From Sri Aurobindo, Selected by Kishor Gandhi' in html
    assert 'by Selected by' not in html


def test_search_results_name_the_author_of_disciple_books_only(client):
    results = client.get('/api/text_search?query=fields+of+sleep&limit=50').get_json()['results']
    bylines = {r['book_slug']: r['byline'] for r in results}
    assert bylines['seer-poets'] == 'Nolini Kanta Gupta'
    assert bylines['letters-on-poetry-and-art'] == ''


def test_titles_do_not_repeat_the_author_and_addresses_are_unchanged(client):
    books = _books(client)
    assert books['nolini-on-savitri']['title'] == 'On Savitri'
    assert books['nolini-on-savitri']['byline'] == 'Nolini Kanta Gupta'
    assert books['sarkar-interviews-and-conversations']['title'] == 'Sweet Mother - Luminous Notes'
    assert books['light-to-superlight']['byline'] == ''


def test_filter_titles_match_the_database(client):
    # A title the filter offers but the database lacks would find nothing.
    filters = client.get('/api/filters').get_json()
    offered = set(filters['book_titles'])
    assert {b['title'] for b in client.get('/api/books').get_json()} <= offered
    assert filters['book_bylines']['On Savitri'] == 'Nolini Kanta Gupta'
    assert 'Light To Superlight' not in filters['book_bylines']
