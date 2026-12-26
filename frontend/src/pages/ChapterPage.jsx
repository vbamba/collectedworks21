// frontend/src/pages/ChapterPage.jsx
import React, { useState, useEffect, useMemo, useRef, useLayoutEffect } from 'react';
// CHANGED: also import useParams so this component can serve both URL shapes
//   /chapter?collection_folder=X&book_folder=Y&section_filename=Z   (legacy / query)
//   /read/:collection/:bookSlug/:slug                               (slug, post-migration)
// The slug shape used to be served exclusively by Flask's chapter.html
// template. We now route it through this component so all chapter rendering
// goes through one code path.
// CHANGED (2026-12-14): + useNavigate — a Savitri canto opened at its /read/
// URL moves to its main address, /savitri/<book>/<canto>.
import { useSearchParams, useParams, useNavigate, Link } from 'react-router-dom';
import DOMPurify from 'dompurify';
import Mark from 'mark.js';
// NEW (2026-12-13): Savitri Book/Canto/Line reference labels, copy + share links.
// CHANGED (2026-12-13): + lineLink, for the copy-link-only button.
import { savitriHtml, verseText, selectedLineRange, withReference, lineLink } from './savitriRefs';
const MarkClass = Mark.default || Mark;

// Stop-words (same as backend)
const STOPWORDS = new Set([
  'a','an','and','are','as','at','be','but','by','for','from','had','has','have',
  'he','her','his','in','is','it','its','of','on','or','she','that','the','their',
  'there','they','to','was','were','which','will','with','would','this','those',
  'these','your','you','i','we','our','us'
]);

// CHANGED: matches a verse line that ends a sentence — .?! optionally
// followed by a closing quote/paren, then optional trailing whitespace.
// Used for Savitri's render-time sentence-stanza splitting (see htmlContent
// useMemo). Module-scoped so it's a single shared regex, not re-allocated
// per render, and so React's exhaustive-deps lint doesn't flag it.
const SENTENCE_END_RE = /[.?!][)"'”’]?\s*$/;

// NEW: normalize ligatures/nbsp & collapse whitespace (client-side)
function normalizeCompat(str) {
  if (!str) return '';
  return str
    .replace(/\uFB01/g, 'fi')  // ﬁ
    .replace(/\uFB02/g, 'fl')  // ﬂ
    .replace(/\u00A0/g, ' ')   // nbsp
    // CHANGED (2026-09-20): fold curly/modifier apostrophes to the ASCII one.
    // The corpus prints U+2019 ("All’s miracle here") but a query typed in a
    // browser or pasted from a URL carries U+0027, so every match pass missed.
    .replace(/[\u2018\u2019\u02BC\u201B]/g, "'")
    .replace(/\s+/g, ' ');
}
// CHANGED (2026-09-20): any apostrophe matches any other, so a straight-quote
// query still highlights curly-quote text (and vice versa).
const APOS_CLASS = "['\\u2018\\u2019\\u02BC\\u201B]";
// NEW: ligature-aware escape
function ligatureRegexEscape(str) {
  const esc = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return esc(str)
    .replace(/fi/gi, '(?:fi|\\uFB01)')
    .replace(/fl/gi, '(?:fl|\\uFB02)')
    // CHANGED (2026-09-20): see APOS_CLASS.
    .replace(/['\u2018\u2019\u02BC\u201B]/g, APOS_CLASS);
}

// CHANGED (2026-07-17): UK/US spelling variants for highlighting — mirrors the
// backend's _VARIANT_RULES (text_search.py). The server now matches across
// spellings ("realize" finds "realise"), so the highlighter must too or a
// variant hit would fall through to the per-word fallback and mark the wrong
// spot. Over-generation is harmless: a bogus variant just never matches.
const VARIANT_RULES = [
  [/is(e|es|ed|ing|ation|ations|er|ers|able|ement|ements)$/, 'iz$1', 5],
  [/iz(e|es|ed|ing|ation|ations|er|ers|able|ement|ements)$/, 'is$1', 5],
  [/our(s)?$/, 'or$1', 5],    // colour → color
  [/or(s)?$/, 'our$1', 5],    // honor → honour
  [/re$/, 'er', 5],           // centre → center
  [/er$/, 're', 5],           // center → centre
  [/ll(ed|ing|er|ers|ous)$/, 'l$1', 6],           // travelled → traveled
  [/([aeiou])l(ed|ing|er|ers|ous)$/, '$1ll$2', 6], // traveled → travelled
];
function spellingVariants(word) {
  const low = word.toLowerCase();
  const out = [low];
  for (const [rx, repl, minLen] of VARIANT_RULES) {
    if (low.length >= minLen && rx.test(low)) {
      const v = low.replace(rx, repl);
      if (!out.includes(v)) out.push(v);
    }
  }
  return out;
}
// Regex fragment matching a phrase word or any of its spelling variants,
// preserving punctuation around the word core (e.g. "realise," / "realize,").
function variantPattern(word) {
  const m = word.match(/^([\W_]*)([\w'\u2018\u2019\u02BC\u201B]+)([\W_]*)$/);
  if (!m) return ligatureRegexEscape(word);
  const [, pre, core, post] = m;
  const alts = spellingVariants(core);
  const coreAlt = alts.length === 1
    ? ligatureRegexEscape(core)
    : '(?:' + alts.map(ligatureRegexEscape).join('|') + ')';
  return ligatureRegexEscape(pre) + coreAlt + ligatureRegexEscape(post);
}

const ChapterPage = () => {
  // CHANGED (2026-12-13): + setSearchParams — clicking a Savitri line label
  // moves to ?line=N in place.
  const [searchParams, setSearchParams] = useSearchParams();
  // CHANGED: useParams returns {} when the matched route has no path params
  // (i.e. the /chapter route), and {collection, bookSlug, slug} on the new
  // /read/:collection/:bookSlug/:slug route. slugMode picks the data flow.
  const routeParams        = useParams();
  const slugMode           = !!(routeParams.collection && routeParams.bookSlug && routeParams.slug);
  // NEW (2026-12-14): /savitri/:book/:canto — a Savitri canto by number, its
  // main address (book and canto numbers never change; slugs do on re-splits).
  // Nav links work as in slug mode: they need the collection and book slug.
  const savitriMode        = !!(routeParams.book && routeParams.canto);
  const navigate           = useNavigate();

  // Effective identifiers used by the rest of the component.
  // - slug mode: the path tells us which collection + book_slug + slug to load,
  //   and the backend resolves to (book_folder, section_filename) internally.
  //   We don't have book_folder/section_filename until the API responds, so we
  //   only carry the slug-form fields and use them to build /read/... nav URLs.
  // - query mode: the URL already carries collection_folder/book_folder/section_filename
  //   so behavior matches the pre-migration component exactly.
  // CHANGED (2026-12-14): + savitriMode.
  const collection         = savitriMode ? 'sriaurobindo'
                           : slugMode ? routeParams.collection : searchParams.get('collection_folder');
  const bookFolder         = slugMode ? null : searchParams.get('book_folder');
  const sectionFilename    = slugMode ? null : searchParams.get('section_filename');
  const bookSlug           = savitriMode ? 'savitri' : slugMode ? routeParams.bookSlug : ''; // CHANGED (2026-12-14)
  const slug               = slugMode ? routeParams.slug : '';
  const phrase             = (searchParams.get('query') || '').trim();
  const resultType         = (searchParams.get('result_type') || 'all').toLowerCase(); // NEW
  // NEW (2026-12-13): Savitri line to scroll to and highlight (from a
  // /savitri/<book>/<canto>/<line> share link, or a label click).
  const targetLine         = parseInt(searchParams.get('line') || '', 10) || 0;

  const [blocks, setBlocks]         = useState([]);
  const [bookTitle, setBookTitle]   = useState('');
  // NEW (2026-12-25): author of a disciple's book; '' for all other books.
  const [author, setAuthor]         = useState('');
  const [prevSection, setPrevSection] = useState(null);
  const [nextSection, setNextSection] = useState(null);
  // CHANGED (2026-04-19): First/Last boundary nav — lets the reader jump to
  // chapter 1 or the final chapter without clicking prev/next repeatedly.
  const [firstSection, setFirstSection] = useState(null);
  const [lastSection, setLastSection]   = useState(null);
  // CHANGED: parallel slug-form nav targets returned by /api/chapter. When
  // slugMode is true the nav links are built as /read/.../<slug>; when a slug
  // is missing (legacy row predating the slug column) we fall back to the
  // section_filename + /chapter?... URL.
  const [prevSlug, setPrevSlug] = useState('');
  const [nextSlug, setNextSlug] = useState('');
  const [firstSlug, setFirstSlug] = useState('');
  const [lastSlug, setLastSlug] = useState('');
  // CHANGED: resolved book_folder for the /chapter?... fallback URL when the
  // current section has no slug (legacy rows). In slug mode we don't know
  // book_folder, but slug-mode nav builds /read/... URLs that don't need it,
  // so this stays empty there. In query mode it mirrors the URL's
  // book_folder param.
  const [resolvedBookFolder, setResolvedBookFolder] = useState('');
  // CHANGED (b.5): hold Pass-3 journal sub-section breadcrumb (e.g. "March 14,
  // 1952") returned by /api/chapter so the header can render "from <parent>".
  const [parentTocTitle, setParentTocTitle] = useState('');
  // CHANGED (2026-04-20): reflow flag from /api/chapter. When false (verse, e.g.
  // Savitri), lines must be joined with <br/> to preserve the poet's breaks;
  // when true the block was prose-reflowed server-side and can be joined with
  // a space so the browser handles word-wrap. Default true keeps old prose
  // behavior if an older backend returns no flag.
  const [reflowed, setReflowed]     = useState(true);
  // NEW (2026-12-13): {book, canto, label} for a Savitri canto, else null.
  const [savitriRef, setSavitriRef] = useState(null);
  // NEW (2026-12-14): {prev, next, first, last} → /savitri/<book>/<canto> when
  // that nav target is a Savitri canto, else ''.
  const [savitriNav, setSavitriNav] = useState({});
  const [error, setError]           = useState('');
  const contentRef                  = useRef(null);

  // Fetch blocks + metadata
  useEffect(() => {
    // CHANGED: choose endpoint based on URL shape.
    //   slug mode → /api/chapter_by_slug?collection=...&book_slug=...&slug=...
    //               (Flask returns a 307 redirect to /api/chapter, fetch follows
    //                it transparently and we get the same JSON shape back)
    //   query mode → /api/chapter?collection_folder=...&book_folder=...&section_filename=...
    let url;
    // NEW (2026-12-14): a Savitri canto by number.
    if (savitriMode) {
      url = `/api/savitri_canto?book=${encodeURIComponent(routeParams.book)}` +
            `&canto=${encodeURIComponent(routeParams.canto)}`;
    } else if (slugMode) {
      // CHANGED: param name is `collection_folder` (matches /api/chapter); the
      // /api/chapter_by_slug endpoint validates this exact key and 400s otherwise.
      url = `/api/chapter_by_slug?collection_folder=${encodeURIComponent(collection)}` +
            `&book_slug=${encodeURIComponent(bookSlug)}` +
            `&slug=${encodeURIComponent(slug)}`;
    } else if (collection && bookFolder && sectionFilename) {
      url = `/api/chapter?collection_folder=${encodeURIComponent(collection)}` +
            `&book_folder=${encodeURIComponent(bookFolder)}` +
            `&section_filename=${encodeURIComponent(sectionFilename)}`;
    } else {
      setError('Missing URL parameters');
      return;
    }
    fetch(url)
      .then(res => {
        if (!res.ok) throw new Error('Failed to load chapter data');
        return res.json();
      })
      .then(data => {
        setBlocks(data.blocks);
        setBookTitle(data.book_title);
        setAuthor(data.author || ''); // NEW (2026-12-25)
        setPrevSection(data.prev_section);
        setNextSection(data.next_section);
        // CHANGED (2026-04-19): boundary nav state; backend returns null when
        // the book has no sections, which shouldn't happen but is handled.
        setFirstSection(data.first_section);
        setLastSection(data.last_section);
        // CHANGED: slug-form nav targets for slugMode link building. Empty
        // strings fall through to /chapter?... fallbacks below.
        setPrevSlug(data.prev_slug || '');
        setNextSlug(data.next_slug || '');
        setFirstSlug(data.first_slug || '');
        setLastSlug(data.last_slug || '');
        // CHANGED: only used by the /chapter?... fallback href when a slug is
        // missing. Empty in slug mode (which builds /read/... URLs that don't
        // need book_folder).
        setResolvedBookFolder(slugMode ? '' : (bookFolder || ''));
        // CHANGED (b.5): pick up breadcrumb; default '' for non-journal books
        // and older chapters.db rows that predate the parent_toc_title column.
        setParentTocTitle(data.parent_toc_title || '');
        // CHANGED (2026-04-20): pick up reflow flag (backend /api/chapter).
        // Default true preserves prior prose behavior if the field is missing.
        setReflowed(data.reflowed !== false);
        // NEW (2026-12-13): Savitri canto reference (null for other books).
        setSavitriRef(data.savitri || null);
        setSavitriNav(data.savitri_nav || {}); // NEW (2026-12-14)
        // NEW (2026-12-14): a canto opened at its /read/ URL (search results,
        // old bookmarks) moves to /savitri/<book>/<canto>, keeping ?query=…
        if (slugMode && data.savitri) {
          const qs = window.location.search;
          navigate(`/savitri/${data.savitri.book}/${data.savitri.canto}${qs}`, { replace: true });
        }
      })
      .catch(err => setError(err.message));
    // CHANGED (2026-12-14): + savitriMode, book, canto, navigate.
  }, [slugMode, savitriMode, routeParams.book, routeParams.canto, navigate, collection, bookFolder, sectionFilename, bookSlug, slug]);

  // Build sanitized HTML
  // CHANGED (2026-04-19): the backend pre-wraps prose (reflow width=90,
  // non-reflow textwrap width=100) and returns the fragments as a `lines`
  // array. Joining them with <br/> pinned the visible line breaks wherever
  // the server wrapped, producing a ragged column that couldn't reflow on
  // narrow viewports. Now we join with a space so the browser handles word
  // wrap itself, and split on standalone '*' lines — which the source text
  // uses as an asterism — into separate <p>s with a centered divider.
  // CHANGED (2026-04-20): when `reflowed` is false the backend deliberately
  // kept the source's hard line breaks (e.g. Savitri and other verse, which
  // _should_reflow() rejects via REFLOW_DENY_RE or poetry heuristic). In that
  // case join with <br/> so each verse line renders on its own line instead
  // of collapsing into a contiguous paragraph.
  // CHANGED: Savitri-only sentence-stanza splitting. When the line ends a
  // sentence (.?! optionally followed by a closing quote/paren), we flush the
  // current group so each sentence renders as its own <p class="verse">,
  // visually separated by the existing 1rem paragraph margin. Other verse
  // books (Collected Poems, Translations) keep the single-paragraph-per-stanza
  // behavior — splitting their short poems would put a stray gap before each
  // poem's title. Detection uses bookTitle (server-supplied, unambiguous);
  // bookFolder/bookSlug would also work but require knowing both URL forms.
  const splitSavitriSentences = bookTitle === 'Savitri' && !reflowed;
  const htmlContent = useMemo(() => {
    // NEW (2026-12-13): numbered Savitri cantos render through savitriHtml —
    // same one-paragraph-per-sentence layout, plus a Book/Canto/Lines label
    // and copy button on each sentence.
    if (splitSavitriSentences && savitriRef) {
      return savitriHtml(blocks, savitriRef, {
        sanitize: html => DOMPurify.sanitize(html),
        sentenceEnd: SENTENCE_END_RE,
      });
    }
    const lineJoin = reflowed ? ' ' : '<br/>';
    return blocks.map(blk => {
      if (blk.type === 'hr') return '<hr/>';
      // CHANGED: render standalone "Month Day, Year" date lines (typical of
      // Mother's Agenda where multiple dates fall inside one section due to
      // page-boundary splitting) as a bold heading on its own line, with a
      // touch of top margin to visually separate from the prior paragraph.
      if (blk.type === 'date_heading') {
        return `<h3 class="date-heading">${DOMPurify.sanitize(blk.text || '')}</h3>`;
      }
      // CHANGED (2026-05-25): render subsection headings (e.g. "The Teaching
      // of the Gita" in Letters on Yoga II ch. 5) as h3. Source .txt files
      // separate these from the following paragraph by only a single newline,
      // so without this block type reflow merges them into the paragraph and
      // produces "The Teaching of the GitaThis world is as the Gita describes
      // it…". Backend splits them out in _split_block_on_subheadings.
      if (blk.type === 'subheading') {
        return `<h3 class="subheading">${DOMPurify.sanitize(blk.text || '')}</h3>`;
      }
      const groups = [];
      let buf = [];
      const flush = () => { if (buf.length) { groups.push(buf); buf = []; } };
      for (const line of blk.lines) {
        if (line.trim() === '*') { flush(); groups.push('*'); }
        else {
          buf.push(line);
          // CHANGED: flush mid-stanza on sentence-ending lines for Savitri.
          if (splitSavitriSentences && SENTENCE_END_RE.test(line)) flush();
        }
      }
      flush();
      return groups.map(g => {
        if (g === '*') return '<p class="asterism">*</p>';
        // CHANGED: sanitize the whole joined paragraph at once so inline HTML
        // tags spanning multiple backend-wrapped lines (e.g. <i>…</i>) are
        // preserved. Per-line sanitize was auto-closing unclosed <i> tags and
        // stripping the matching </i>, leaving only the first line italicized.
        const cls = reflowed ? '' : ' class="verse"';
        return `<p${cls}>${DOMPurify.sanitize(g.join(lineJoin))}</p>`;
      }).join('');
    }).join('');
  }, [blocks, reflowed, splitSavitriSentences, savitriRef]);

  // Highlight & scroll
  useLayoutEffect(() => {
    const ctx = contentRef.current;
    if (!htmlContent || !phrase || !ctx) return;

    const markIns = new MarkClass(ctx);

    markIns.unmark({
      done: () => {
        const scroll = () => {
          const el = ctx.querySelector('mark');
          if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
        };

        const markOpts = {
          acrossElements: true,
          // CHANGED (2026-09-20): added the curly apostrophes/quotes. The list
          // had only the ASCII ' , so mark.js could not bridge "All's" (typed)
          // against "All’s" (printed) and the exact pass returned 0.
          // CHANGED (2026-11-10): .split('') — mark.js only honours an ARRAY
          // here (Array.isArray check in createJoinersRegExp); the string was
          // silently ignored, so no punctuation was ever skipped. Note this
          // still doesn't bridge typed ' vs printed ’ (a literal ' in the
          // query stays required); the regex fallbacks below handle that.
          ignorePunctuation: ":;.,–—()[]'\"-_\u2018\u2019\u201C\u201D\u02BC\u201B".split(''),
          diacritics: true,
          ignoreJoiners: true,
          // NEW (2026-12-13): never match inside Savitri reference labels, and
          // leave them out of the text mark.js matches against, so a phrase
          // that runs across two sentences still matches.
          exclude: ['.verse-ref', '.verse-ref *'],
        };

        if (resultType === 'exact') {
          // Try exact phrase first
          markIns.mark(phrase, {
            ...markOpts,
            separateWordSearch: false,
            done: count => {
              if (count > 0) {
                const exact = Array.from(ctx.querySelectorAll('mark'))
                  .find(el => el.textContent.trim().toLowerCase() === phrase.toLowerCase());
                (exact || ctx.querySelector('mark'))?.scrollIntoView({ behavior: 'smooth', block: 'center' });
                return;
              }
              // Fallback: ligature-tolerant first occurrence
              try {
                // CHANGED (2026-05-23): allow inline HTML tags (notably <br/>
                // in non-reflowed prose) between words. Non-reflowed books
                // join hard-wrapped lines with <br/>, so a phrase that
                // straddles a line break has "word1<br/>word2" in innerHTML
                // — \s+ alone wouldn't bridge that and the highlight would
                // fall through to the per-word fallback, landing on the
                // wrong occurrence.
                // CHANGED (2026-11-10): also accept hyphens/dashes between
                // words. The server's FTS tokenizer splits "shadow-self" into
                // two tokens, so the exact tier returns it for "shadow self",
                // but this joiner required whitespace — the hit fell through
                // to the per-word fallback and scrolled to the first bare
                // "shadow" instead (Savitri II.4).
                // CHANGED (2026-11-10): widened to ANY non-word run (plus
                // entities like &nbsp;), matching FTS, which ignores all
                // punctuation between tokens. Verse lines are joined with a
                // bare <br/>, so a phrase crossing a line that ends in
                // punctuation ("foaming top:<br/>It whirled") still missed.
                const WS_OR_TAG = '(?:[^\\w<&]|&#?\\w+;|<[^>]+>)+';
                const normPhrase = normalizeCompat(phrase);
                // CHANGED (2026-07-17): per-word variant-aware pattern (was a
                // whole-phrase escape) so an exact-tier hit found via a UK/US
                // spelling variant ("realize" → "realise") still highlights as
                // one contiguous phrase at the right position.
                const pattern = normPhrase
                  .split(/\s+/)
                  .filter(Boolean)
                  .map(variantPattern)
                  .join(WS_OR_TAG);
                // CHANGED (2026-11-11): whole-word edges. With the joiner now
                // bridging punctuation, "light the" matched "Light. / There"
                // before the real "light, / The". Lookarounds rather than \b
                // so a query word that starts/ends in punctuation still works.
                const rx = new RegExp('(?<!\\w)' + pattern + '(?!\\w)', 'i');

                const html = ctx.innerHTML;
                // Match against raw HTML (tags included) — `normalizeCompat`
                // collapses runs of whitespace which would otherwise mask
                // intra-tag whitespace shifts; the pattern handles tags
                // explicitly so we can keep the raw HTML for index lookup.
                const m = html.match(rx);
                if (m) {
                  const idx = html.search(rx);
                  ctx.innerHTML = html.slice(0, idx)
                    + '<mark>' + m[0] + '</mark>'
                    + html.slice(idx + m[0].length);
                  scroll();
                  return;
                }
              } catch {}

              // CHANGED (2026-05-18): stem-tolerant phrase fallback. The
              // server-side FTS5 search uses the Porter stemmer, so a query
              // like "make no difference" matches "makes no difference" in
              // the chapter — but the two earlier passes (exact + ligature)
              // both require a verbatim phrase, so they miss and the code
              // used to fall straight through to the per-word highlighter.
              // That highlighted "make" / "difference" wherever they first
              // appeared, and scrolled to the wrong place. Allow each word
              // to grow by up to 5 trailing word-chars (covers -s/-es/-ed/
              // -ing/-ings/etc.) so a single contiguous span is highlighted
              // at the real match position.
              try {
                const words = normalizeCompat(phrase)
                  .split(/\s+/)
                  .filter(Boolean);
                if (words.length >= 2) {
                  // CHANGED (2026-05-23): see ligature-fallback note above —
                  // joiner must tolerate inline tags (e.g. <br/>) so a stem
                  // phrase that crosses a line break still matches.
                  // CHANGED (2026-11-10): any non-word run — see WS_OR_TAG.
                  const STEM_JOIN = '(?:[^\\w<&]|&#?\\w+;|<[^>]+>)+';
                  // CHANGED (2026-07-17): variantPattern (was ligatureRegexEscape)
                  // so the stem pass also tolerates UK/US spelling variants.
                  const stemPat = words
                    .map(w => variantPattern(w) + '\\w{0,5}')
                    .join(STEM_JOIN);
                  const stemRx = new RegExp('\\b' + stemPat + '\\b', 'i');
                  const html = ctx.innerHTML;
                  const m = html.match(stemRx);
                  if (m) {
                    const idx = html.search(stemRx);
                    ctx.innerHTML = html.slice(0, idx)
                      + '<mark>' + m[0] + '</mark>'
                      + html.slice(idx + m[0].length);
                    scroll();
                    return;
                  }
                }
              } catch {}

              // Final fallback: highlight individual non-stopwords
              // CHANGED (2026-07-17): include UK/US spelling variants of each word
              const words = phrase.split(/\s+/).filter(w => w && !STOPWORDS.has(w.toLowerCase()));
              if (!words.length) return;
              markIns.mark(words.flatMap(spellingVariants), { ...markOpts, separateWordSearch: true, done: scroll });
            }
          });
        } else {
          // ALL/ANY: non-stopword terms
          const words = normalizeCompat(phrase)
            .split(/\s+/)
            .filter(w => w && !STOPWORDS.has(w.toLowerCase()));
          if (!words.length) return;
          // CHANGED (2026-07-17): also mark UK/US spelling variants of each
          // query word ("realize" also highlights "realise"); variantGroups
          // lets termIdOf map a variant mark back to its original word index
          // so distinct-word cluster scoring is unaffected.
          const variantGroups = words.map(w => spellingVariants(w));
          const markWords = variantGroups.flat();

          // CHANGED (2026-05-24): in all/any mode, scroll to the densest
          // cluster of <mark>s rather than the first match. A query like
          // "mind is a mediator to divinity" strips stopwords down to
          // ["mind","mediator","divinity"]; on a long page like a Savitri
          // canto the first "mind" is hundreds of lines before where all
          // three words actually appear together.
          //
          // CHANGED (2026-07-11): score windows by how many DISTINCT query
          // words they cover, then by tightness — not by raw mark density.
          // The old version looked for the smallest window of K consecutive
          // marks regardless of which word each mark was, so a tight run of
          // the SAME common word (three "mind"s in one line) beat the spot
          // where all three distinct words actually co-occur. That's the
          // "navigates to any of the words" behavior. Now: map each mark to
          // its query word, then slide a window that maximizes distinct-word
          // coverage first, smallest vertical span second.
          const scrollToCluster = () => {
            const allMarks = Array.from(ctx.querySelectorAll('mark'));
            if (!allMarks.length) return;

            // Which query word did this mark match? (server stems + ligature
            // fallbacks mean the mark text may be a prefix/extension of the
            // query word, so allow either to be a prefix of the other.)
            const termIdOf = (text) => {
              const t = normalizeCompat(text).toLowerCase();
              // CHANGED (2026-07-17): check each word's spelling variants so a
              // variant mark still counts toward its original query word.
              for (let wi = 0; wi < variantGroups.length; wi++) {
                for (const w of variantGroups[wi]) {
                  if (t === w || t.startsWith(w) || w.startsWith(t)) return wi;
                }
              }
              return -1;
            };

            // (vertical position, term id) for each mark that maps to a query
            // word, in reading order.
            const pts = allMarks
              .map(m => ({ top: m.getBoundingClientRect().top, el: m, term: termIdOf(m.textContent) }))
              .filter(p => p.term >= 0)
              .sort((a, b) => a.top - b.top);
            if (!pts.length) {
              allMarks[0].scrollIntoView({ behavior: 'smooth', block: 'center' });
              return;
            }

            // Two-pointer: for each right edge, shrink the left as far as it
            // goes without dropping a distinct term, then record the window's
            // (distinct-word coverage, vertical span). Keep the max-coverage,
            // min-span window. If one query term never appears near the
            // others, the best-covered cluster still wins.
            const counts = new Map();
            let distinct = 0;
            let l = 0;
            let best = { cover: -1, span: Infinity, start: 0 };
            for (let r = 0; r < pts.length; r++) {
              const tr = pts[r].term;
              counts.set(tr, (counts.get(tr) || 0) + 1);
              if (counts.get(tr) === 1) distinct++;
              while (counts.get(pts[l].term) > 1) {
                counts.set(pts[l].term, counts.get(pts[l].term) - 1);
                l++;
              }
              const span = pts[r].top - pts[l].top;
              if (distinct > best.cover || (distinct === best.cover && span < best.span)) {
                best = { cover: distinct, span, start: l };
              }
            }
            pts[best.start].el.scrollIntoView({ behavior: 'smooth', block: 'center' });
          };

          // CHANGED (2026-07-17): markWords (words + spelling variants), was words
          markIns.mark(markWords, {
            ...markOpts,
            separateWordSearch: true,
            done: () => {
              if (!ctx.querySelector('mark')) {
                // ligature-tolerant per-term fallback
                let html = ctx.innerHTML;
                for (const t of markWords) {
                  const rx = new RegExp('\\b(' + ligatureRegexEscape(t) + ')\\b', 'gi');
                  html = html.replace(rx, '<mark>$1</mark>');
                }
                ctx.innerHTML = html;
              }
              scrollToCluster();
            }
          });
        }
      }
    });
  }, [htmlContent, phrase, resultType]);

  // NEW (2026-12-13): ?line=N — scroll to and softly highlight the Savitri
  // sentence that holds line N.
  useEffect(() => {
    const ctx = contentRef.current;
    if (!ctx || !htmlContent || !targetLine) return;
    const marker = ctx.querySelector(`.ln[data-n="${targetLine}"]`);
    if (!marker) return;
    ctx.querySelectorAll('.line-target').forEach(el => el.classList.remove('line-target'));
    const para = marker.closest('p');
    para.classList.add('line-target');
    para.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }, [htmlContent, targetLine]);

  // NEW (2026-12-13): Savitri label clicks. The copy button copies the
  // sentence with its reference and share link; the label itself is a real
  // /savitri/... link (right-click → copy link works) but a plain click just
  // moves to ?line=N in place, without a round trip through the redirect.
  const onContentClick = (e) => {
    if (!savitriRef) return;
    // NEW (2026-12-13): the link button copies only the share link to the
    // sentence's first line, e.g. https://…/savitri/1/1/10.
    const linkBtn = e.target.closest('.verse-link');
    if (linkBtn) {
      const first = Number(linkBtn.closest('.verse-ref').querySelector('a').dataset.line);
      navigator.clipboard.writeText(lineLink(savitriRef, first, window.location.origin)).then(() => {
        linkBtn.classList.add('copied');
        setTimeout(() => linkBtn.classList.remove('copied'), 1500);
      });
      return;
    }
    const btn = e.target.closest('.verse-copy');
    if (btn) {
      const para = btn.closest('p');
      const nums = Array.from(para.querySelectorAll('.ln')).map(m => Number(m.dataset.n));
      const text = withReference(verseText(para), savitriRef, nums[0], nums[nums.length - 1],
                                 window.location.origin);
      navigator.clipboard.writeText(text).then(() => {
        btn.classList.add('copied');
        setTimeout(() => btn.classList.remove('copied'), 1500);
      });
      return;
    }
    const link = e.target.closest('.verse-ref a');
    if (link && e.button === 0 && !(e.metaKey || e.ctrlKey || e.shiftKey || e.altKey)) {
      e.preventDefault();
      setSearchParams({ line: link.dataset.line });
    }
  };

  // NEW (2026-12-13): a free-hand copy of Savitri lines carries the
  // reference and share link too, e.g. "— Savitri, Book One, Canto One,
  // Lines 10–15". Copies that touch no numbered line are left alone.
  const onContentCopy = (e) => {
    if (!savitriRef) return;
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || !sel.rangeCount) return;
    const range = sel.getRangeAt(0);
    const lines = selectedLineRange(range, contentRef.current);
    if (!lines) return;
    e.clipboardData.setData('text/plain', withReference(
      verseText(range.cloneContents()), savitriRef, lines[0], lines[1], window.location.origin));
    e.preventDefault();
  };

  if (error) return <div className="alert alert-danger">{error}</div>;
  if (!blocks.length) return <div>Loading…</div>;

  return (
    <>
      <style>{`
        .chapter-wrapper { padding: 2rem; font-size: 1.125rem; }
        .chapter-wrapper h1 { margin-bottom: 0; font-size: 1.25rem; font-weight: 700; }
        .chapter-heading { display: block; font-weight: 700; margin-bottom: 1rem; font-size: 1.5rem; }
        .chapter-content { max-width: 70ch; hyphens: auto; -webkit-hyphens: auto; }
        .chapter-content p { text-align: justify; line-height: 1.75; margin-bottom: 1rem; }
        .chapter-content hr { border: 0; border-top: 1px solid #ccc; margin: 2rem 0; }
        .chapter-content mark { background-color: #fff3a3; font-weight: 600; padding: 0 0.05em; border-radius: 2px; }
        /* CHANGED (b.5): subdued italic subtitle for the Pass-3 breadcrumb
           so it reads as metadata rather than part of the chapter title. */
        .chapter-subtitle { text-align: center; color: #6c757d; font-style: italic; margin: -0.5rem 0 1.25rem; font-size: 1rem; }
        /* CHANGED (2026-04-19): in-block asterism separator (the '*' line the
           source uses between sub-sections of a paragraph group). */
        .chapter-content p.asterism { text-align: center; letter-spacing: 0.5em; color: #888; margin: 1rem 0; }
        /* CHANGED: inline date headings (e.g. "October 5, 1963") that the
           backend extracts from prose so the reader can see when a section
           crosses a date boundary. Bold + spaced to feel like a sub-heading. */
        .chapter-content h3.date-heading { font-size: 1.15rem; font-weight: 700; margin: 1.75rem 0 0.75rem; }
        /* CHANGED (2026-05-25): subsection headings (e.g. "The Teaching of
           the Gita") share the date-heading visual weight — same role on the
           page (named divider inside a chapter), so the reader's eye treats
           them the same way. */
        .chapter-content h3.subheading { font-size: 1.15rem; font-weight: 700; margin: 1.75rem 0 0.75rem; }
        /* CHANGED (2026-04-20): verse blocks keep server-side line breaks
           (<br/>-joined). Left-align and drop hyphenation — justified verse
           with hyphens mangles the meter. */
        .chapter-content p.verse { text-align: left; hyphens: manual; -webkit-hyphens: manual; }
        /* NEW (2026-12-13): Savitri reference label + copy button per sentence.
           Narrow screens: small, right-aligned under the sentence. Wide
           screens (≥1200px, where the 70ch column leaves room): in the right
           margin, level with the sentence's last line. */
        .chapter-content p.verse { position: relative; }
        .chapter-content .verse-ref { display: block; text-align: right; font-size: 0.8rem; line-height: 1.5; color: #8a7b61; margin-top: 0.15rem; white-space: nowrap; }
        .chapter-content .verse-ref a { color: inherit; text-decoration: none; }
        .chapter-content .verse-ref a:hover { color: #9a6b1f; text-decoration: underline; }
        /* CHANGED (2026-12-13): .verse-link (copy link only) shares the copy
           button's look; its confirmation says what was copied. */
        .chapter-content .verse-copy, .chapter-content .verse-link { border: 0; background: none; padding: 0 0 0 0.4rem; color: inherit; cursor: pointer; vertical-align: -1px; }
        .chapter-content .verse-copy:hover, .chapter-content .verse-link:hover { color: #9a6b1f; }
        .chapter-content .verse-copy.copied svg, .chapter-content .verse-link.copied svg { display: none; }
        .chapter-content .verse-copy.copied::after { content: '✓ Copied'; }
        .chapter-content .verse-link.copied::after { content: '✓ Link copied'; }
        @media (min-width: 1200px) {
          .chapter-content .verse-ref { position: absolute; left: calc(100% + 1.5rem); bottom: 0; margin: 0; text-align: left; line-height: 1.97rem; }
        }
        .chapter-content p.line-target { background: #f6e7c1; box-shadow: 0 0 0 0.5rem #f6e7c1; border-radius: 2px; }
      `}</style>

      <div className="chapter-wrapper container">
        {/* Navigation */}
        {/* CHANGED (2026-04-19): expanded from [Prev | title | Next] to
            [First · Prev | title | Next · Last]. First/Last are hidden when
            the reader is already at that boundary, so they never duplicate
            Prev/Next. The URL-building logic is now a single helper to keep
            the four links in sync. */}
        {(() => {
          // CHANGED: nav-href builder now emits a /read/... URL when this
          // component is mounted on the slug route AND the target neighbor has
          // a slug. Otherwise it falls back to /chapter?...&section_filename=,
          // which keeps legacy data (rows without slugs) working.
          //
          // CHANGED: prev/next/first/last deliberately drop `query` and
          // `result_type` from the nav target. Highlighting is only useful on
          // the chapter the user opened from a search result; once they
          // navigate to a neighbor, mark.js would (a) highlight unrelated text
          // and (b) auto-scroll past the top of the chapter. Plain nav
          // re-opens the next chapter from the top with no marks. The current
          // page still highlights because the URL the user *arrived at* still
          // carries the query string.
          // CHANGED (2026-12-14): + cantoPath — a Savitri canto links to its
          // main address; + savitriMode, which builds /read/ links like slug mode.
          const buildChapterHref = (targetSection, targetSlug, cantoPath) => {
            if (cantoPath) return cantoPath;
            if ((slugMode || savitriMode) && targetSlug) {
              return `/read/${encodeURIComponent(collection)}` +
                     `/${encodeURIComponent(bookSlug)}` +
                     `/${encodeURIComponent(targetSlug)}`;
            }
            // Fallback: /chapter?... query form (no query/result_type carried).
            const qs = new URLSearchParams();
            qs.set('collection_folder', collection);
            qs.set('book_folder', bookFolder || resolvedBookFolder);
            qs.set('section_filename', targetSection);
            return `/chapter?${qs.toString()}`;
          };
          // CHANGED: boundary detection in slug mode compares slugs (the URL
          // identifier we actually have) — sectionFilename is null on /read/...
          // routes, so the legacy `firstSection !== sectionFilename` check
          // would never match and First/Last would always show.
          // CHANGED (2026-12-14): on /savitri/<book>/<canto> the current slug
          // comes from the API (savitriRef.slug).
          const curSlug = savitriMode ? (savitriRef && savitriRef.slug) : slug;
          const atFirst = (slugMode || savitriMode) ? (firstSlug && firstSlug === curSlug)
                                   : (firstSection && firstSection === sectionFilename);
          const atLast  = (slugMode || savitriMode) ? (lastSlug && lastSlug === curSlug)
                                   : (lastSection && lastSection === sectionFilename);
          const showFirst = firstSection && !atFirst && firstSection !== prevSection;
          const showLast  = lastSection  && !atLast  && lastSection  !== nextSection;
          return (
            <div className="d-flex justify-content-between align-items-center mb-4">
              <div className="chapter-nav-side">
                {showFirst && (
                  <Link to={buildChapterHref(firstSection, firstSlug, savitriNav.first)} className="btn btn-link p-0 me-3">[« First]</Link>
                )}
                {prevSection && (
                  <Link to={buildChapterHref(prevSection, prevSlug, savitriNav.prev)} className="btn btn-link p-0">[Previous]</Link>
                )}
              </div>

              {/* CHANGED (2026-12-25): author under the book title. */}
              <div className="text-center">
                <h1 className={`chapter-heading${author ? ' mb-0' : ''}`}>{bookTitle}</h1>
                {author && <div className="fst-italic text-muted">{author}</div>}
              </div>

              <div className="chapter-nav-side text-end">
                {nextSection && (
                  <Link to={buildChapterHref(nextSection, nextSlug, savitriNav.next)} className="btn btn-link p-0 me-3">[Next]</Link>
                )}
                {showLast && (
                  <Link to={buildChapterHref(lastSection, lastSlug, savitriNav.last)} className="btn btn-link p-0">[Last »]</Link>
                )}
              </div>
            </div>
          );
        })()}

        {/* CHANGED (b.5): breadcrumb under the nav row — recovers the parent
            TOC entry (e.g. "March 14, 1952" for Mother Agenda, "Book Three —
            The Book of the Divine Mother" for a Savitri canto). Rendered
            only when non-empty so non-journal/non-Savitri books keep their
            original header.
            CHANGED: dropped the "from " prefix — the breadcrumb reads as a
            standalone subtitle now, matching what the user expects to see
            (just the parent title, no leading preposition). */}
        {parentTocTitle && (
          <div className="chapter-subtitle">{parentTocTitle}</div>
        )}

        <div
          ref={contentRef}
          className="chapter-content"
          // NEW (2026-12-13): Savitri reference labels — see handlers above.
          onClick={onContentClick}
          onCopy={onContentCopy}
          dangerouslySetInnerHTML={{ __html: htmlContent }}
        />
      </div>
    </>
  );
};

export default ChapterPage;
