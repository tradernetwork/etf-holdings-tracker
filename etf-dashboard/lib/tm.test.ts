import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { TM_CLEAN_URL, TM_URL, tmCleanHref, tmHref } from './tm.ts';

test('crawler-visible hrefs carry no tag', () => {
    assert.equal(TM_CLEAN_URL, 'https://www.tradermatrix.pro/');
    assert.equal(tmCleanHref('amd'), 'https://www.tradermatrix.pro/live-flow/AMD');
    assert.equal(tmCleanHref('nvda', 'quality-score'), 'https://www.tradermatrix.pro/quality-score/NVDA');
    assert.equal(tmCleanHref('bad ticker!'), TM_CLEAN_URL);
    assert.equal(tmCleanHref(), TM_CLEAN_URL);
});

test('click-time hrefs say the visit came from here, with no referral code', () => {
    assert.equal(TM_URL, 'https://www.tradermatrix.pro/?utm_source=tickertrace&utm_medium=referral');
    assert.equal(tmHref('amd'), 'https://www.tradermatrix.pro/live-flow/AMD?utm_source=tickertrace&utm_medium=referral');
    assert.equal(tmHref('bad ticker!'), TM_URL);
    for (const t of ['AMD', 'BRK.B', '', undefined]) {
        assert.equal(tmHref(t), `${tmCleanHref(t)}?utm_source=tickertrace&utm_medium=referral`);
    }
});
