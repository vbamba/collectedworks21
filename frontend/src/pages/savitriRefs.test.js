// NEW (2026-12-13): Savitri reference labels, copied text, selection → lines.
// CHANGED (2026-12-13): + lineLink (copy-link-only button).
import { savitriHtml, verseText, selectedLineRange, withReference, lineRangeLabel, lineLink } from './savitriRefs';

const REF = { book: 1, canto: 1, label: 'Book One, Canto One' };
const SENTENCE_END_RE = /[.?!][)"'”’]?\s*$/;

// Book One, Canto One opening, as /api/chapter returns it: heading blocks, then
// verse split by a PDF page break in the middle of sentence 2.
const BLOCKS = [
  { type: 'lines', lines: ['<i>Canto One</i>'], nums: [null] },
  { type: 'lines', lines: ['IT WAS the hour before the Gods awake.', 'A power of fallen boundless self awake'], nums: [1, 2] },
  { type: 'lines', lines: ['Between the first and the last Nothingness,', 'And longed to reach its end in vacant Nought.', 'END OF CANTO ONE'], nums: [3, 4, null] },
];

function render() {
  document.body.innerHTML =
    `<div id="c">${savitriHtml(BLOCKS, REF, { sanitize: h => h, sentenceEnd: SENTENCE_END_RE })}</div>`;
  return document.getElementById('c');
}

test('range label', () => {
  expect(lineRangeLabel(10, 10)).toBe('Line 10');
  expect(lineRangeLabel(10, 15)).toBe('Lines 10–15');
});

test('one labelled paragraph per sentence, even across a page break', () => {
  const root = render();
  const labels = Array.from(root.querySelectorAll('.verse-ref a')).map(a => [a.textContent, a.getAttribute('href')]);
  expect(labels).toEqual([
    ['Book One, Canto One, Line 1', '/savitri/1/1/1'],
    ['Book One, Canto One, Lines 2–4', '/savitri/1/1/2'],
  ]);
  // heading and END OF line get their own unlabelled paragraphs
  expect(root.querySelectorAll('p.verse').length).toBe(4);
});

test('canto heading names the book too', () => {
  const root = render();
  const paras = root.querySelectorAll('p.verse');
  expect(paras[0].innerHTML).toBe('<i>Book One, Canto One</i>');
  // later unnumbered lines are left as they are
  expect(paras[paras.length - 1].textContent).toBe('END OF CANTO ONE');
});

// NEW (2026-12-13): each label has a copy-link button and a copy-verse
// button, and neither leaks into copied verse text.
test('each label has a copy-link and a copy-verse button', () => {
  const root = render();
  root.querySelectorAll('.verse-ref').forEach(ref => {
    expect(Array.from(ref.querySelectorAll('button')).map(b => b.className))
      .toEqual(['verse-link', 'verse-copy']);
  });
  expect(verseText(root.querySelectorAll('p.verse')[1])).toBe('IT WAS the hour before the Gods awake.');
  expect(lineLink(REF, 2, 'https://example.org')).toBe('https://example.org/savitri/1/1/2');
});

test('copy-button text: verse lines, reference, share link', () => {
  const root = render();
  const para = root.querySelectorAll('.verse-ref')[1].closest('p');
  expect(withReference(verseText(para), REF, 2, 4, 'https://ask.example')).toBe(
    'A power of fallen boundless self awake\n' +
    'Between the first and the last Nothingness,\n' +
    'And longed to reach its end in vacant Nought.\n' +
    '— Savitri, Book One, Canto One, Lines 2–4\n' +
    'https://ask.example/savitri/1/1/2');
});

function textNodeOf(root, n) {
  return root.querySelector(`.ln[data-n="${n}"]`).nextSibling;
}

test('selection maps to the lines whose text it covers', () => {
  const root = render();
  const range = document.createRange();
  // from the middle of line 2 to the middle of line 3
  range.setStart(textNodeOf(root, 2), 8);
  range.setEnd(textNodeOf(root, 3), 7);
  expect(selectedLineRange(range, root)).toEqual([2, 3]);
  expect(verseText(range.cloneContents())).toBe('of fallen boundless self awake\nBetween');
});

test('selection that only reaches the line break of the next line excludes it', () => {
  const root = render();
  const range = document.createRange();
  const line1 = textNodeOf(root, 1);
  range.setStart(line1, 0);
  // end right after line 2's marker, before any of its text
  range.setEndAfter(root.querySelector('.ln[data-n="2"]'));
  expect(selectedLineRange(range, root)).toEqual([1, 1]);
});

test('selection of only a heading or label is not a verse copy', () => {
  const root = render();
  const range = document.createRange();
  range.selectNodeContents(root.querySelector('p.verse i'));
  expect(selectedLineRange(range, root)).toBeNull();
  range.selectNodeContents(root.querySelector('.verse-ref a'));
  expect(selectedLineRange(range, root)).toBeNull();
});
