import { test } from 'node:test';
import assert from 'node:assert/strict';
import { clientIp, slowDownHtml, symbolFromPath, trafficLogLine, visitorKind } from './traffic.ts';

const h = (o: Record<string, string>) => ({ get: (k: string) => o[k.toLowerCase()] ?? null });

test('visitorKind sorts search crawlers, other bots and browsers', () => {
    assert.equal(visitorKind('Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)'), 'search');
    assert.equal(visitorKind('Mozilla/5.0 (compatible; bingbot/2.0)'), 'search');
    assert.equal(visitorKind('Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; GPTBot/1.2)'), 'bot');
    assert.equal(visitorKind('python-requests/2.32.3'), 'bot');
    assert.equal(visitorKind('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36'), 'browser');
    assert.equal(visitorKind(''), 'unknown');
    assert.equal(visitorKind(null), 'unknown');
});

test('clientIp takes the first forwarded address', () => {
    assert.equal(clientIp(h({ 'x-forwarded-for': '203.0.113.7, 10.0.0.1' })), '203.0.113.7');
    assert.equal(clientIp(h({ 'x-real-ip': '198.51.100.2' })), '198.51.100.2');
    assert.equal(clientIp(h({})), null);
});

test('trafficLogLine is one searchable JSON line', () => {
    const line = trafficLogLine('/stocks/AMD', h({
        'user-agent': 'curl/8.4.0',
        'x-forwarded-for': '203.0.113.7',
        'x-vercel-ip-country': 'SG',
        'x-vercel-ip-city': 'S%C3%A3o%20Paulo',
    }), 'pass');
    assert.ok(line.startsWith('[traffic] '));
    const o = JSON.parse(line.slice('[traffic] '.length));
    assert.equal(o.path, '/stocks/AMD');
    assert.equal(o.kind, 'bot');
    assert.equal(o.ip, '203.0.113.7');
    assert.equal(o.country, 'SG');
    assert.equal(o.city, 'São Paulo');
    assert.equal(o.outcome, 'pass');
    assert.equal(o.ja4, null);
});

test('symbolFromPath only returns ticker-shaped symbols', () => {
    assert.equal(symbolFromPath('/stocks/raymondr'), 'RAYMONDR');
    assert.equal(symbolFromPath('/fund/AVEM'), 'AVEM');
    assert.equal(symbolFromPath('/stocks/BRK.B'), 'BRK.B');
    assert.equal(symbolFromPath('/stocks/%3Cscript%3E'), null);
    assert.equal(symbolFromPath('/stocks'), null);
});

test('slowDownHtml links TraderMatrix with the source tag and is noindex', () => {
    const html = slowDownHtml('/stocks/AMD');
    assert.ok(html.includes('https://www.tradermatrix.pro/live-flow/AMD?utm_source=tickertrace&utm_medium=referral'));
    assert.ok(html.includes('noindex'));
    assert.ok(html.includes('href="/stocks/AMD"'));
    const odd = slowDownHtml('/stocks/"><script>');
    assert.ok(!odd.includes('<script>'));
    assert.ok(odd.includes('https://www.tradermatrix.pro/?utm_source=tickertrace&utm_medium=referral'));
});
