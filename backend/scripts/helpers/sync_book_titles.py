"""
NEW (2026-12-25): copy book titles from book_mapping.json into chapters.db.

Why: the book filter on the search page offers the titles in the mapping file
but matches them against the database, so the two must agree. A full rebuild
does this anyway; run this after correcting a title when no rebuild is needed.
Only book_title changes. Text, page addresses (slugs) and row ids stay put.

Usage: python sync_book_titles.py <chapters.db> <book_mapping.json> [--write]
"""
import json
import sqlite3
import sys

db_path, mapping_path = sys.argv[1:3]
write = '--write' in sys.argv

with open(mapping_path, encoding='utf-8') as f:
    mapping = json.load(f)

conn = sqlite3.connect(db_path)
rows = conn.execute(
    "SELECT pdf_file, book_title, COUNT(*) FROM chapters GROUP BY 1, 2").fetchall()
for pdf_file, old, n in rows:
    new = mapping.get(pdf_file, {}).get('book_title', old)
    if new != old:
        print(f"{old!r} -> {new!r} ({n} sections)")
        if write:
            conn.execute("UPDATE chapters SET book_title = ? WHERE pdf_file = ? AND book_title = ?",
                         (new, pdf_file, old))
conn.commit()
conn.close()
print('written' if write else 'dry run: add --write to apply')
