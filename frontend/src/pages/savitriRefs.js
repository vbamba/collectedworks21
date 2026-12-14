// frontend/src/pages/savitriRefs.js
// NEW (2026-12-13): Savitri "Book One, Canto One, Lines 10–15" references.
//
// Readers share Savitri passages on WhatsApp and elsewhere; the reference
// tells the recipient exactly where the lines come from and the link takes
// them there. The backend numbers every verse line (/api/chapter `nums`, see
// backend/app/savitri_lines.py); this module turns that into:
//   - one paragraph per sentence, with its reference label + copy button,
//   - the text a copy puts on the clipboard (verse, reference, share link),
//   - which lines a free-hand selection covers.
// Share links use the stable /savitri/<book>/<canto>/<line> form.
// CHANGED (2026-12-14): it now opens the canto's own page, /savitri/<book>/<canto>?line=N
// (was: Flask resolved it to the canto's current /read/ URL).

const COPY_ICON =
  '<svg viewBox="0 0 16 16" width="14" height="14" fill="currentColor" aria-hidden="true">' +
  '<path d="M4 2a2 2 0 0 1 2-2h6a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2zm2-1a1 1 0 0 0-1 1v8a1 1 0 0 0 1 1h6a1 1 0 0 0 1-1V2a1 1 0 0 0-1-1z"/>' +
  '<path d="M2 5a1 1 0 0 0-1 1v8a1 1 0 0 0 1 1h6a1 1 0 0 0 1-1v-1h1v1a2 2 0 0 1-2 2H2a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h1v1z"/>' +
  '</svg>';

const escapeHtml = s =>
  String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

export const lineRangeLabel = (first, last) =>
  first === last ? `Line ${first}` : `Lines ${first}–${last}`;

export const lineLink = (ref, line, origin = '') =>
  `${origin}/savitri/${ref.book}/${ref.canto}/${line}`;

// What lands on the clipboard. WhatsApp can't right-align, so the reference
// sits on its own line under the verse, then the link (WhatsApp previews it).
export const withReference = (text, ref, first, last, origin) =>
  `${text}\n— Savitri, ${ref.label}, ${lineRangeLabel(first, last)}\n${lineLink(ref, first, origin)}`;

// NEW (2026-12-13): chain-link icon (Bootstrap Icons "link-45deg").
const LINK_ICON =
  '<svg viewBox="0 0 16 16" width="14" height="14" fill="currentColor" aria-hidden="true">' +
  '<path d="M4.715 6.542 3.343 7.914a3 3 0 1 0 4.243 4.243l1.828-1.829A3 3 0 0 0 8.586 5.5L8 6.086a1 1 0 0 0-.154.199 2 2 0 0 1 .861 3.337L6.88 11.45a2 2 0 1 1-2.83-2.83l.793-.792a4 4 0 0 1-.128-1.287z"/>' +
  '<path d="M6.586 4.672A3 3 0 0 0 7.414 9.5l.775-.776a2 2 0 0 1-.896-3.346L9.12 3.55a2 2 0 1 1 2.83 2.83l-.793.792c.112.42.155.855.128 1.287l1.372-1.372a3 3 0 1 0-4.243-4.243z"/>' +
  '</svg>';

// CHANGED (2026-12-13): + a "copy link" button before the copy button, for
// sharing just the link ("read this") without pasting the verse.
const refLabelHtml = (ref, first, last) =>
  `<span class="verse-ref"><a href="${lineLink(ref, first)}" data-line="${first}">` +
  `${escapeHtml(ref.label)}, ${lineRangeLabel(first, last)}</a>` +
  `<button type="button" class="verse-link" aria-label="Copy link to these lines" title="Copy link">${LINK_ICON}</button>` +
  `<button type="button" class="verse-copy" aria-label="Copy verse with reference" title="Copy verse">${COPY_ICON}</button></span>`;

// Canto HTML: one <p class="verse"> per sentence. Unlike the generic verse
// path, a sentence is NOT cut at block boundaries — in Savitri those are PDF
// page breaks, not stanza breaks, and a cut would give one sentence two
// labels. Unnumbered lines (canto headings, "END OF CANTO …") get their own
// unlabelled paragraph. Each numbered line is preceded by an empty
// <span class="ln" data-n="N"> marker; selection handling and ?line=N use it.
// The canto's first heading line ("Canto Two") becomes the full reference
// ("Book Three, Canto Two") — the source text never names the book.
export function savitriHtml(blocks, ref, { sanitize, sentenceEnd }) {
  const out = [];
  let buf = [];
  let nums = [];
  let headed = false;
  const flush = () => {
    if (!buf.length) return;
    const label = nums.length ? refLabelHtml(ref, nums[0], nums[nums.length - 1]) : '';
    out.push(`<p class="verse">${sanitize(buf.join('<br/>'))}${label}</p>`);
    buf = [];
    nums = [];
  };
  for (const blk of blocks) {
    if (blk.type === 'hr') { flush(); out.push('<hr/>'); continue; }
    if (blk.type !== 'lines') { flush(); out.push(`<h3 class="subheading">${sanitize(blk.text || '')}</h3>`); continue; }
    for (let i = 0; i < blk.lines.length; i++) {
      const line = blk.lines[i];
      const n = blk.nums ? blk.nums[i] : null;
      if (!n) {
        flush();
        buf.push(headed ? line : `<i>${escapeHtml(ref.label)}</i>`);
        headed = true;
        flush();
        continue;
      }
      headed = true;
      buf.push(`<span class="ln" data-n="${n}"></span>${line}`);
      nums.push(n);
      if (sentenceEnd.test(line)) flush();
    }
  }
  flush();
  return out.join('');
}

// Plain verse text of an element or a selection's DocumentFragment: one verse
// line per text line, reference labels dropped.
export function verseText(node) {
  const box = document.createElement('div');
  box.appendChild(node.cloneNode(true));
  box.querySelectorAll('.verse-ref').forEach(n => n.remove());
  box.querySelectorAll('br').forEach(br => br.replaceWith('\n'));
  box.querySelectorAll('p').forEach(p => p.append('\n'));
  return box.textContent.replace(/[ \t]+\n/g, '\n').replace(/\n{2,}/g, '\n').trim();
}

// [firstLine, lastLine] of the verse lines a selection actually touches, or
// null when it covers none (e.g. only a heading). A line counts only if some
// of its own text is selected — not just the line break before it.
export function selectedLineRange(range, root) {
  const markers = Array.from(root.querySelectorAll('.ln'));
  let start = -1;
  const touched = [];
  markers.forEach((m, i) => {
    const pos = range.comparePoint(m, 0);
    if (pos < 0) start = i;
    else if (pos === 0) touched.push(i);
  });
  const candidates = start >= 0 ? [start, ...touched] : touched;
  const lines = candidates.filter(i => {
    const seg = range.cloneRange();
    if (range.comparePoint(markers[i], 0) === 0) seg.setStartAfter(markers[i]);
    const next = markers[i + 1];
    if (next && range.comparePoint(next, 0) === 0) seg.setEndBefore(next);
    // A segment wholly inside a label clones without the .verse-ref wrapper,
    // so verseText can't strip it — rule it out here.
    const anc = seg.commonAncestorContainer;
    if ((anc.nodeType === 1 ? anc : anc.parentElement).closest('.verse-ref')) return false;
    return verseText(seg.cloneContents()) !== '';
  }).map(i => Number(markers[i].dataset.n));
  return lines.length ? [lines[0], lines[lines.length - 1]] : null;
}
