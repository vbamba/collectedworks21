# backend/tests/test_heading_titles.py
# NEW (2026-12-14): page titles for headings printed on two lines (BACKLOG.md
# § F). Google showed "Chapter One The Mind and Other Levels of Being"; the
# line break between the label and the name was joined with a bare space.
import pytest

from app import routes
from app.routes import _join_heading_lines as join


@pytest.mark.parametrize('heading, title', [
    # a label line, then the name → colon
    ('Chapter One\nThe Mind and Other Levels of Being', 'Chapter One: The Mind and Other Levels of Being'),
    ('Section Two\nVital Temperament', 'Section Two: Vital Temperament'),
    ('Act I\nScene 1', 'Act I: Scene 1'),
    ('Introduction\nThe Conditions of the Synthesis', 'Introduction: The Conditions of the Synthesis'),
    ('I\nCalm — Peace — Equality', 'I: Calm — Peace — Equality'),
    ('Book III.\nChapter I', 'Book III: Chapter I'),
    # all-caps and letter-spaced labels get normal capitals
    ('CHAPTER 1\nThe Divine and His Creation', 'Chapter 1: The Divine and His Creation'),
    ('APPENDIX TWO\nWritings and Jottings', 'Appendix Two: Writings and Jottings'),
    ('APPENDIX II\nA Clarification', 'Appendix II: A Clarification'),
    ('C H A P T E R 3\nAgni and the Truth', 'Chapter 3: Agni and the Truth'),
    ('APPENDIX I\nChapter I\nThe Human Aspiration', 'Appendix I: Chapter I: The Human Aspiration'),
    # a closing date → comma
    ('Early Life in India and England\n1872–1893', 'Early Life in India and England, 1872–1893'),
    ('Part One\nEssays from the Karmayogin\n1909–1910', 'Part One: Essays from the Karmayogin, 1909–1910'),
    ('Part Two\nThe Yoga and Its Objects\nCirca 1912', 'Part Two: The Yoga and Its Objects, Circa 1912'),
    ('...October\n1926', '...October 1926'),   # one date, no comma
    # a title wrapped onto two lines → unchanged, a plain space
    ("Prime Minister Indira Gandhi’s\nTribute to the Mother", "Prime Minister Indira Gandhi’s Tribute to the Mother"),
    ('The Lost Sun and the Lost\nCows', 'The Lost Sun and the Lost Cows'),
    ('The Future Poetry\nwith\nOn Quantitative Metre', 'The Future Poetry with On Quantitative Metre'),
    ('NOTES ON PHYSICAL TRANSFORMATION\nc. JANUARY 1927', 'NOTES ON PHYSICAL TRANSFORMATION c. JANUARY 1927'),
    ('March 3, 1915:\nOn board the Kamo Maru', 'March 3, 1915: On board the Kamo Maru'),
    # one-line headings are left alone, even ones that start with a label word
    ('Chapter I. The Law of Renunciation', 'Chapter I. The Law of Renunciation'),
    ('The Human Aspiration', 'The Human Aspiration'),
    ('', ''),
])
def test_join_heading_lines(heading, title):
    assert join(heading) == title


def _title(client, path):
    import re
    html = client.get(path).get_data(as_text=True)
    return re.search(r'<title>(.*?)</title>', html, re.S).group(1)


def test_chapter_page_title(client):
    # The live page Google sees.
    import sqlite3
    row = sqlite3.connect(str(routes.DB_PATH)).execute(
        "SELECT slug FROM chapters WHERE book_slug='letters-on-yoga-iv' "
        "AND slug='chapter-one-the-mind-and-other-levels-of-being'").fetchone()
    if not row:
        pytest.skip("Letters on Yoga IV not in this chapters.db")
    assert _title(client, f'/read/sriaurobindo/letters-on-yoga-iv/{row[0]}').startswith(
        'Chapter One: The Mind and Other Levels of Being — ')
