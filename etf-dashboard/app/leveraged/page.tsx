import type { Metadata } from 'next';
import Link from 'next/link';
import { api } from '@/lib/api';
import type { ApiLeveragedFund, ApiLeveragedRow } from '@/lib/api';
import { SiteNav } from '@/components/site-nav';
import { formatAsOf, formatDollarVolume, formatLeverage } from '@/components/leveraged-card';

// Re-priced once a night (scripts/refresh_leveraged.py): an hour of ISR is plenty.
export const revalidate = 3600;

export const metadata: Metadata = {
    title: 'Leveraged & inverse ETFs, mapped to the underlying · TickerTrace',
    description: 'One 2x/3x long and one inverse pick per stock, index, sector and commodity: the most traded fund by 20-day average dollar volume.',
};

const GROUPS: { key: string; label: string }[] = [
    { key: 'index', label: 'Broad index' },
    { key: 'sector', label: 'Sector' },
    { key: 'single-stock', label: 'Single stock' },
    { key: 'crypto', label: 'Crypto' },
    { key: 'commodity', label: 'Commodity' },
    { key: 'bond', label: 'Bond' },
    { key: 'country', label: 'Country / region' },
    { key: 'currency', label: 'Currency' },
    { key: 'volatility', label: 'Volatility' },
];

function Cell({ f, others, side, thin }: { f: ApiLeveragedFund | null; others: string[]; side: 'long' | 'short'; thin: number }) {
    if (!f) return <span className="text-slate-600">—</span>;
    const tone = side === 'long' ? 'text-buy' : 'text-sell';
    const isThin = (f.avgDollarVolume20d ?? 0) < thin;
    return (
        <div className="min-w-0">
            <span className={`font-mono font-bold ${tone}`}>{f.symbol}</span>{' '}
            <span className="font-mono text-xs text-slate-400">{formatLeverage(f.leverage)}</span>
            <span className={`block font-mono text-[11px] ${isThin ? 'text-slate-600' : 'text-slate-500'}`}>
                {formatDollarVolume(f.avgDollarVolume20d)}/day
            </span>
            {others.length > 0 && <span className="hidden md:block text-[11px] text-slate-600 truncate">also {others.join(', ')}</span>}
        </div>
    );
}

function Row({ r, thin }: { r: ApiLeveragedRow; thin: number }) {
    // Single stocks link to the stock page, which carries the same card plus the fund flow.
    const name = r.group === 'single-stock'
        ? <Link href={`/stocks/${encodeURIComponent(r.underlying)}`} className="font-mono font-bold hover:text-meta-bright hover:underline">{r.underlying}</Link>
        : <span className="font-semibold">{r.underlying}</span>;
    return (
        <div className="grid grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)_minmax(0,1fr)] gap-3 px-3 py-2 border-t border-rule text-sm items-start">
            <div className="min-w-0 break-words">{name}</div>
            <Cell f={r.long} others={r.otherLongs} side="long" thin={thin} />
            <Cell f={r.short} others={r.otherShorts} side="short" thin={thin} />
        </div>
    );
}

export default async function LeveragedPage() {
    const data = await api.leveragedList({ throwOnError: false });
    return (
        <div className="min-h-dvh bg-canvas text-foreground p-4 sm:p-6 space-y-6 font-sans">
            <SiteNav />
            <header className="max-w-4xl mx-auto space-y-2">
                <h1 className="text-2xl sm:text-3xl font-black tracking-tight">Leveraged &amp; inverse ETFs, mapped to the underlying</h1>
                <p className="text-sm text-slate-400">
                    One long and one short pick per underlying: the fund with the highest average daily dollar volume
                    over 20 sessions. Leverage 1.5x or more either way.
                    {data?.asOf && <> Volume as of {formatAsOf(data.asOf)}.</>}
                </p>
                <p className="text-xs text-slate-500">
                    Under ~{formatDollarVolume(data?.thinBelowUsd ?? 5e6)} a day, spreads get wide: treat those as watch-only.
                    Leveraged and inverse funds reset daily and decay when held.
                </p>
            </header>

            {!data ? (
                <p className="max-w-4xl mx-auto text-sm text-slate-400">Couldn&apos;t reach the API. Try again in a minute.</p>
            ) : (
                <div className="max-w-4xl mx-auto space-y-6">
                    {GROUPS.map(({ key, label }) => {
                        const rows = data.underlyings.filter(r => r.group === key);
                        if (rows.length === 0) return null;
                        return (
                            <section key={key} className="bg-surface border border-rule rounded-xl overflow-hidden">
                                <h2 className="px-3 py-2.5 text-sm font-bold flex items-baseline justify-between">
                                    {label} <span className="text-xs text-slate-500 font-normal">{rows.length}</span>
                                </h2>
                                <div className="grid grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)_minmax(0,1fr)] gap-3 px-3 py-1.5 text-[10px] uppercase tracking-wider text-slate-500 border-t border-rule">
                                    <span>Underlying</span><span>Long</span><span>Short</span>
                                </div>
                                {rows.map(r => <Row key={r.underlying} r={r} thin={data.thinBelowUsd} />)}
                            </section>
                        );
                    })}
                    <p className="text-[11px] text-slate-500 text-center">
                        {data.count} underlyings. Source: Nasdaq ETF list, fund names checked against Yahoo, volume from daily bars.
                    </p>
                </div>
            )}
        </div>
    );
}
