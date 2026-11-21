#!/usr/bin/env python3
"""
restore_missing_spaces.py — put back word spaces the PDF never had.

Why this exists (2026-11-21): some PDF lines contain no space characters at
all. The typesetter separated the words only by positioning them ~1.1–1.6pt
apart, so PyMuPDF extracts the line as one run-on token:

    PDF shows   There is one thing which is not spoken of here, in the Dhamma-
    we stored   Thereisonethingwhichisnotspokenofhere,intheDhammapada

Readers see gibberish, and search cannot find any word on that line (FTS5
indexes the whole run as one token). Found on Questions and Answers 1929-31 →
The Brahmin; that book has ~46 such lines, Record of Yoga ~8, a few elsewhere.

How it decides. The source PDF is the authority: for every line with no space
characters, measure the gap between consecutive glyphs. Inside a word the gap
is ~0pt (kerning can make it negative); between words it is >= 1.1pt — on
Vol 3 the histogram has nothing between 0.0 and 1.1. GAP_PT sits in that
empty band.

A line is only rewritten when BOTH hold: the PDF shows word gaps, and the
glued spelling actually appears in that book's shipped text. Scope is per
book, like restore_compound_hyphens.py.

Matching is not \\b-anchored: a glued line may start or end mid-word because
the splitter de-hyphenated across the line wrap ('...intheDhamma-' + 'pada'
-> '...intheDhammapada'), so the trailing '-' is dropped from the key and the
continuation is left in place. Between any two glyphs the match also
tolerates whitespace/newlines and <i>/</i> tags, which the splitter sometimes
inserted ('...fromfalsehood \\n.Thatyou...', 'Vaidyuta(<i>ahaituka</i>)now'),
and keeps them as found — only empty word gaps get a space.

Idempotent: a match is rewritten only if at least one word gap is still
empty, so a re-run (or already-correct text) changes nothing.

Usage:
    python3 backend/scripts/helpers/restore_missing_spaces.py              # dry run, full report
    python3 backend/scripts/helpers/restore_missing_spaces.py --write      # apply to .txt + chapters.db
    python3 backend/scripts/helpers/restore_missing_spaces.py --book The-Mother-MCW-Vol3-Questions-and-Answers-1929-31
"""

import argparse
import re
import sqlite3
import sys
import unicodedata
from pathlib import Path

# Reuse the book -> (pdf, section dir) lookup and paths rather than duplicating them.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from restore_compound_hyphens import DB_PATH, book_pdf_map  # noqa: E402

GAP_PT = 0.6       # glyph gap (points) above which a word break is inferred
MIN_LEN = 15       # ignore short space-less lines (single long words, URLs)


def _norm(s):
    # Shipped .txt went through normalize_ligatures (ﬁ -> fi); match that.
    return unicodedata.normalize("NFKC", s)


_SEP = r"((?:\s|</?i>)*)"   # what the splitter may have left between glyphs


def _pattern(spaced):
    """Regex for the glued form of `spaced`, one capture group per glyph gap.
    Returns (compiled regex, list[bool] — True where the gap is a word break)."""
    words = spaced.split(" ")
    parts, is_break = [], []
    for wi, w in enumerate(words):
        if wi:
            parts.append(_SEP)
            is_break.append(True)
        for ci, ch in enumerate(w):
            if ci:
                parts.append(_SEP)
                is_break.append(False)
            parts.append(re.escape(ch))
    return re.compile("".join(parts)), is_break


def _fix_match(m, is_break):
    gaps = m.groups()
    if not any(b and not g for b, g in zip(is_break, gaps)):
        return m.group(0)  # every word gap already has something — leave it
    out, pos = [], m.start()
    for i, (b, g) in enumerate(zip(is_break, gaps)):
        s, e = m.span(i + 1)
        out.append(m.string[pos:s])
        if b and not g.strip():
            # empty (or tag-only) word gap: add the space outside any tag
            g = g + " " if g.endswith("</i>") else " " + g
        out.append(g)
        pos = e
    out.append(m.string[pos:m.end()])
    return "".join(out)


def scan_book(pdf_path, section_dir):
    """Return {glued: spaced} confirmed for this book."""
    import fitz  # lazy, so --help works without PyMuPDF

    try:
        doc = fitz.open(pdf_path)
    except Exception as exc:
        print(f"    ! cannot open {pdf_path.name}: {exc}", file=sys.stderr)
        return {}, []

    pairs = {}
    try:
        for page in doc:
            for block in page.get_text("rawdict")["blocks"]:
                for line in block.get("lines", []):
                    chars = [c for sp in line["spans"] for c in sp["chars"]]
                    text = "".join(c["c"] for c in chars)
                    if " " in text or len(text) < MIN_LEN:
                        continue
                    out = [chars[0]["c"]]
                    for a, b in zip(chars, chars[1:]):
                        if b["bbox"][0] - a["bbox"][2] > GAP_PT:
                            out.append(" ")
                        out.append(b["c"])
                    spaced = "".join(out)
                    if spaced == text:
                        continue  # genuinely one long token (dot leader, URL…)
                    glued = _norm(text.rstrip("-"))
                    pairs[glued] = _norm(spaced.rstrip("-").rstrip())
    finally:
        doc.close()

    if not pairs:
        return {}, []

    blob = "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in section_dir.glob("section_*.txt")
    )
    found, missing = {}, []
    for g, s in pairs.items():
        (found.__setitem__(g, s) if apply_to_text(blob, {g: s})[1] else missing.append(g))
    return found, missing


def apply_to_text(s, repl):
    n = 0
    for glued, fixed in repl.items():
        rx, is_break = _pattern(fixed)
        hits = 0

        def sub(m):
            nonlocal hits
            r = _fix_match(m, is_break)
            hits += r != m.group(0)
            return r

        s = rx.sub(sub, s)
        n += hits
    return s, n


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true", help="apply changes (default: dry run)")
    ap.add_argument("--book", help="limit to one book_folder")
    ap.add_argument("--db", default=str(DB_PATH))
    args = ap.parse_args()

    books = book_pdf_map()
    if args.book:
        books = {k: v for k, v in books.items() if k == args.book}
        if not books:
            sys.exit(f"no such book_folder: {args.book}")

    print(f"scanning {len(books)} books for space-less PDF lines…\n")
    per_book = {}
    for name in sorted(books):
        pdf, secdir = books[name]
        if not pdf.exists():
            print(f"  ? {name}: pdf missing ({pdf})")
            continue
        repl, missing = scan_book(pdf, secdir)
        if repl or missing:
            per_book[name] = repl
            print(f"  {name}  ({len(repl)} lines to fix, {len(missing)} not found in text)")
            for g, s in sorted(repl.items()):
                print(f"      + {s}")
            for g in missing:
                print(f"      ? {g}")

    per_book = {k: v for k, v in per_book.items() if v}
    if not per_book:
        print("nothing to do — no space-less lines found in shipped text.")
        return

    txt_files = txt_hits = 0
    print("\n.txt files:")
    for name, repl in per_book.items():
        for p in books[name][1].glob("section_*.txt"):
            s = p.read_text(encoding="utf-8", errors="replace")
            new, n = apply_to_text(s, repl)
            if n:
                txt_files += 1
                txt_hits += n
                if args.write:
                    p.write_text(new, encoding="utf-8")
    print(f"  {txt_hits} replacements in {txt_files} files"
          f"{'' if args.write else '  (dry run)'}")

    db_rows = db_hits = 0
    print("\nchapters.db:")
    conn = sqlite3.connect(args.db)
    try:
        for name, repl in per_book.items():
            rows = conn.execute(
                "SELECT rowid, content FROM chapters WHERE book_folder = ?", (name,)
            ).fetchall()
            for rowid, content in rows:
                new, n = apply_to_text(content or "", repl)
                if n:
                    db_rows += 1
                    db_hits += n
                    if args.write:
                        conn.execute("UPDATE chapters SET content = ? WHERE rowid = ?",
                                     (new, rowid))
        if args.write:
            conn.commit()
    finally:
        conn.close()
    print(f"  {db_hits} replacements in {db_rows} rows"
          f"{'' if args.write else '  (dry run)'}")

    if not args.write:
        print("\nDRY RUN — nothing written. Re-run with --write to apply.")


if __name__ == "__main__":
    main()
