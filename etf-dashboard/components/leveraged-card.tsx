import Link from 'next/link';
import type { ApiLeveragedDetail, ApiLeveragedFund } from '@/lib/api';

/** "$554M", "$4.6M", "<$0.1M" — average daily dollar volume, as the source list writes it. */
export function formatDollarVolume(v: number | null | undefined): string {
    if (v == null) return '—';
    if (v >= 1e9) return `$${(v / 1e9).toFixed(1)}B`;
    if (v >= 1e8) return `$${Math.round(v / 1e6)}M`;
    if (v >= 1e5) return `$${(v / 1e6).toFixed(1)}M`;
    return '<$0.1M';
}

export function formatLeverage(l: number | null | undefined): string {
    if (l == null) return '';
    return `${l > 0 ? '+' : ''}${Number.isInteger(l) ? l : l.toFixed(2)}x`;
}

export function formatAsOf(asOf: string | null): string {
    if (!asOf) return '';
    const d = new Date(`${asOf}T00:00:00Z`);
    return isNaN(d.getTime()) ? asOf : d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
}

function Pick({ side, f, others, thin }: { side: 'long' | 'short'; f: ApiLeveragedFund | null; others: string[]; thin: number }) {
    const tone = side === 'long' ? 'text-buy border-buy/30 bg-buy/5' : 'text-sell border-sell/30 bg-sell/5';
    if (!f) {
        return (
            <div className="rounded-lg border border-rule px-3 py-2.5">
                <p className="text-[10px] uppercase tracking-wider text-slate-500">{side === 'long' ? 'Long' : 'Short'}</p>
                <p className="text-sm text-slate-500 mt-1">No {side === 'long' ? 'leveraged long' : 'inverse'} fund</p>
            </div>
        );
    }
    const isThin = (f.avgDollarVolume20d ?? 0) < thin;
    return (
        <div className={`rounded-lg border px-3 py-2.5 ${tone}`}>
            <p className="text-[10px] uppercase tracking-wider text-slate-500">{side === 'long' ? 'Long' : 'Short'}</p>
            <p className="font-mono font-black text-lg leading-tight mt-0.5">
                {f.symbol} <span className="text-sm font-semibold">{formatLeverage(f.leverage)}</span>
            </p>
            <p className="text-[11px] text-slate-400 font-mono">
                {formatDollarVolume(f.avgDollarVolume20d)}/day{isThin && <span className="text-warning"> · thin, wide spreads</span>}
            </p>
            {others.length > 0 && <p className="text-[11px] text-slate-500 mt-1">Also: {others.join(', ')}</p>}
        </div>
    );
}

/** Leveraged long / inverse pick for one underlying. Renders nothing when there is none. */
export function LeveragedCard({ data, ticker }: { data: ApiLeveragedDetail | null; ticker: string }) {
    if (!data || (!data.long && !data.short)) return null;
    const via = data.matchedVia === 'fund'
        ? `${ticker} is itself a leveraged fund on ${data.underlying}. `
        : data.matchedVia === 'alias' ? `Mapped to ${data.underlying}. ` : '';
    return (
        <section className="bg-surface border border-rule rounded-xl p-4 space-y-3" aria-label={`Leveraged ETFs on ${data.underlying}`}>
            <div className="flex flex-wrap items-baseline justify-between gap-2">
                <h2 className="text-sm font-bold">Trade {data.underlying} levered</h2>
                <Link href="/leveraged" className="text-xs text-slate-500 hover:text-white transition-colors">All leveraged ETFs →</Link>
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <Pick side="long" f={data.long} others={data.otherLongs} thin={data.thinBelowUsd} />
                <Pick side="short" f={data.short} others={data.otherShorts} thin={data.thinBelowUsd} />
            </div>
            <p className="text-[11px] text-slate-500">
                {via}Pick = most traded fund by 20-day average dollar volume, as of {formatAsOf(data.asOf)}.
                Leveraged funds reset daily and decay when held.
            </p>
        </section>
    );
}
