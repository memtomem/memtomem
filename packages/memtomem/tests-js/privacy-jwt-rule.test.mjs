/* #3271: the browser's copy of the JWT credential rule runs in linear time.
 *
 * The compose view compiles every ``/api/privacy/patterns`` entry with
 * ``new RegExp(pattern, flags)`` and runs ``.test(content)`` on the text before
 * submitting. The server's JWT rule needs possessive quantifiers, which
 * JavaScript lacks, so the browser gets its own copy of it. That copy used to be
 * the rule from before GHSA-rr87-p3f8-qhxj: on ``eyJ-`` repeated to the server's
 * 100,000-character content limit it took about 3 seconds in Node 24's engine,
 * and the compose check runs on the tab's main thread.
 *
 * ``fixtures/privacy-jwt-rules.json`` holds the entry the server sends
 * (``browser``) and that old rule (``old``), which still decides what a JWT is;
 * ``tests/test_privacy_jwt_linear.py`` checks the file against the live module.
 * Here, in V8, the browser entry must give the old rule's yes/no answer and match
 * ends, and must finish on the inputs that stalled it.
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, it, expect } from 'vitest';

const RULES = JSON.parse(fs.readFileSync(
  path.join(path.dirname(fileURLToPath(import.meta.url)), 'fixtures/privacy-jwt-rules.json'),
  'utf8',
));

// What app.js builds from the payload, and a global copy to list every match.
const browser = new RegExp(RULES.browser.pattern, RULES.browser.flags);
const browserAll = new RegExp(RULES.browser.pattern, `${RULES.browser.flags}g`);
const oldAll = new RegExp(RULES.old, 'g');

const ends = (re, text) => [...text.matchAll(re)].map(m => m.index + m[0].length);

// Seeded, so a failure names a string that reproduces.
function mulberry32(seed) {
  let a = seed;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const ALPHABET = [
  ...'ab9_-.', 'eyJ', '-eyJ', 'eyJAAAAAAAA', ' ', 'AAAAAAAA', 'é', '\n', '가', '--',
];

// Joined at run time so a secret scanner does not read the source as a token.
const HEADER = ['eyJhbGciOiJIUzI1NiJ9', 'eyJzdWIiOiIxMjM0In0'].join('.');

const STRUCTURED = [
  `${HEADER}.abcDEF_-12345`,
  `Bearer ${HEADER}.SflKxwRJSMeKKF2QT4fwpMeJf36`,
  'x-eyJAAAAAAAA.BBBBBBBB.CCCCCCCC',
  'eyJAAAAAAAA-eyJBBBBBBBB.CCCCCCCC.DDDDDDDD',
  'eyJAAAAAAAA-eyJBB.CCCCCCCC.DDDDDDDD',
  'eyJAAAAAAA.BBBBBBBB.CCCCCCCC',
  'eyJAAAAAAAA.BBBBBBBB.CCCCCCC',
  'eyJAAAAAAAA.BBBBBBBB.CCCCCCCC-',
  '_eyJAAAAAAAA.BBBBBBBB.CCCCCCCC',
  'éeyJAAAAAAAA.BBBBBBBB.CCCCCCCC',
  'éeyJAAAAAAAA-eyJBBBBBBBB.CCCCCCCC.DDDDDDDD',
  '가eyJAAAAAAAA.BBBBBBBB.CCCCCCCC가',
  'ab-eyJAAAAAAAA-eyJBBBBBBBB.CCCCCCCC.DDDDDDDD',
  'eyJAAAAAAAA.BBBBBBBB.CCCCCCCC-eyJAAAAAAAA-eyJBBBBBBBB.CCCCCCCC.DDDDDDDD',
  // The first segment is only hyphens: nothing before the first ``-``.
  'eyJ--------.BBBBBBBB.CCCCCCCC',
  'eyJ-'.repeat(20),
  `${'eyJ-'.repeat(20)}AAAAAAAA.BBBBBBBB.CCCCCCCC`,
  'hdr.eyJAAAAAAAA.BBBBBBBB.CCCCCCCC.extra',
];

function corpus() {
  const rand = mulberry32(3271);
  const out = [...STRUCTURED];
  for (let i = 0; i < 20000; i += 1) {
    let s = '';
    const n = Math.floor(rand() * 41);
    for (let j = 0; j < n; j += 1) s += ALPHABET[Math.floor(rand() * ALPHABET.length)];
    out.push(s);
  }
  return out;
}

function seconds(fn) {
  const start = performance.now();
  fn();
  return (performance.now() - start) / 1000;
}

// The server's content limit, and the largest note the compose view submits.
const LIMIT = 100_000;
const repeatTo = (unit, length) => unit.repeat(Math.floor(length / unit.length));

describe('the browser JWT rule', () => {
  it('is sent without flags that would change .test()', () => {
    expect(RULES.browser.flags).toBe('');
  });

  it('gives the old rule\'s answer and match ends in V8', () => {
    let hits = 0;
    for (const text of corpus()) {
      const expected = ends(oldAll, text);
      expect(browser.test(text), JSON.stringify(text)).toBe(expected.length > 0);
      expect(ends(browserAll, text), JSON.stringify(text)).toEqual(expected);
      if (expected.length) hits += 1;
    }
    // The comparison is only as good as the hits in it: 64 with this seed.
    expect(hits).toBeGreaterThan(50);
  });

  it('begins a match where the server rule does', () => {
    // The server rule leaves a start with eight characters after it to decide,
    // so it begins at the second ``eyJ``; scan() moves it back, app.js only
    // asks yes or no.
    const text = 'eyJAAAAAAAA-eyJBBBBBBBB.CCCCCCCC.DDDDDDDD';
    expect([...text.matchAll(browserAll)].map(m => [m.index, m.index + m[0].length]))
      .toEqual([[12, text.length]]);
  });

  it('finds a token whose first segment is only hyphens', () => {
    const text = 'eyJ--------.BBBBBBBB.CCCCCCCC';
    expect([...text.matchAll(browserAll)].map(m => [m.index, m[0].length])).toEqual([[0, 29]]);
  });

  it('does not stall on starts repeated to the content limit', () => {
    const text = repeatTo('eyJ-', LIMIT);
    browser.test('eyJ-'.repeat(100));
    const times = [0, 1, 2].map(() => seconds(() => expect(browser.test(text)).toBe(false)));
    times.sort((a, b) => a - b);
    // Measured on node 24: about 0.001 s; the old rule took 3.4 s.
    expect(times[1]).toBeLessThan(0.25);
  });

  it.each([
    ['one long segment', `eyJ${'A'.repeat(LIMIT)}`, false],
    ['hyphen-dense segment', `eyJ${repeatTo('a-', LIMIT)}`, false],
    ['viable starts with no tail', repeatTo('-eyJAAAAAAAA', LIMIT), false],
    ['a long run before a token', `eyJ${repeatTo('A-', LIMIT)}eyJBBBBBBBB.CCCCCCCC.DDDDDDDD`, true],
  ])('finishes on %s', (_name, text, found) => {
    expect(seconds(() => expect(browser.test(text)).toBe(found))).toBeLessThan(1);
  });

  it('walks a chain of tokens to the end', () => {
    const unit = 'eyJAAAAAAAA-eyJBBBBBBBB.CCCCCCCC.DDDDDDDD-';
    const text = repeatTo(unit, LIMIT);
    let found = [];
    const elapsed = seconds(() => { found = ends(browserAll, text); });
    expect(elapsed).toBeLessThan(1);
    // A token's last segment runs on into the next unit, so a match covers two.
    expect(found).toHaveLength(Math.floor(text.length / unit.length / 2));
    expect(found).toEqual(ends(oldAll, text));
  });
});
