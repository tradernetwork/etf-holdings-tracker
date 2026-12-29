import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { movedTo } from './moved.ts';

const TM = 'https://www.tradermatrix.pro';
const to = (p: string, q?: string) => movedTo(p, { q, tagged: false });

test('every page goes to its match', () => {
    for (const p of ['/', '/dashboard', '/changes', '/equity', '/funds', '/funds/', '/holdings', '/layering', '/stocks']) assert.equal(to(p), `${TM}/funds`);
    assert.equal(to('/income'), `${TM}/funds/income`);
    assert.equal(to('/effectiveness'), `${TM}/funds/income`);
    assert.equal(to('/leveraged'), `${TM}/screeners/leveraged`);
    assert.equal(to('/options-listings'), `${TM}/options-listings`);
    assert.equal(to('/stocks/brk.b'), `${TM}/funds/stock/BRK.B`);
    assert.equal(to('/fund/ARKK'), `${TM}/funds/ARKK`);
    assert.equal(to('/income/FEPI'), `${TM}/funds/FEPI`);
    assert.equal(to('/dashboard', 'googl'), `${TM}/funds/stock/GOOGL`);
});

test('what must stay, stays', () => {
    for (const p of ['/watchlist', '/privacy', '/api/v1/signals', '/api/signals', '/openapi.json', '/llms.txt', '/robots.txt', '/sitemap.xml', '/sw.js', '/holdings/export', '/stocks/AMD/opengraph-image', '/.well-known/assetlinks.json', '/constructor', '/__proto__']) assert.equal(to(p), null, p);
});

test('a junk symbol never reaches the address', () => {
    for (const p of ['/stocks/%3Cscript%3E', '/fund/..', '/stocks/%2F%2Fevil.com', '/income/%', '/stocks/evil.com%3Fx=1']) assert.equal(to(p), `${TM}/funds`, p);
});

test('people are tagged, search engines are not', () => {
    assert.equal(movedTo('/fund/ARKK', { tagged: true }), `${TM}/funds/ARKK?utm_source=tickertrace&utm_medium=site`);
    assert.ok(!to('/fund/ARKK')?.includes('utm'));
});
