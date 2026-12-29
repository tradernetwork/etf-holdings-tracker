'use client';

import type { AnchorHTMLAttributes, ReactNode, SyntheticEvent } from 'react';
import { TM_CLEAN_URL, TM_URL, tmCleanHref, tmHref, type TmTickerPage } from '@/lib/tm';

declare global {
    interface Window { gtag?: (...args: unknown[]) => void }
}

type Props = Omit<AnchorHTMLAttributes<HTMLAnchorElement>, 'href' | 'target' | 'rel'> & {
    /** Placement id, e.g. "signal_row". Becomes data-placement and the GA4 event param. */
    placement: string;
    ticker?: string;
    /** Which TraderMatrix ticker page to open; live-flow when omitted. */
    page?: TmTickerPage;
    children: ReactNode;
};

/** Every outbound TraderMatrix link goes through this. The rendered href is
 *  the clean URL (no tag), so Google indexes one TraderMatrix URL instead of
 *  every page of this site pointing at a tagged variant. The source tag is put on
 *  the moment a person activates the link (pointer down covers left, middle and
 *  long-press; click covers keyboard; contextmenu covers "open in new tab"), so
 *  TraderMatrix still knows every real visit came from here (funnel-guard).
 *  Also sets target/rel and fires a GA4 outbound_click with the placement id. */
export function TMLink({ placement, ticker, page, children, onClick, onPointerDown, onContextMenu, ...rest }: Props) {
    const cleanHref = ticker ? tmCleanHref(ticker, page) : TM_CLEAN_URL;
    const taggedHref = ticker ? tmHref(ticker, page) : TM_URL;
    const arm = (e: SyntheticEvent<HTMLAnchorElement>) => {
        if (e.currentTarget.href !== taggedHref) e.currentTarget.href = taggedHref;
    };
    return (
        <a
            {...rest}
            href={cleanHref}
            target="_blank"
            rel="noopener noreferrer"
            data-placement={placement}
            onPointerDown={(e) => { arm(e); onPointerDown?.(e); }}
            onContextMenu={(e) => { arm(e); onContextMenu?.(e); }}
            onClick={(e) => {
                arm(e);
                window.gtag?.('event', 'outbound_click', { placement, ticker, page: page ?? 'live-flow', destination: 'tradermatrix' });
                onClick?.(e);
            }}
        >
            {children}
        </a>
    );
}
