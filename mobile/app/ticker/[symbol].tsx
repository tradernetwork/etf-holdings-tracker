import { StockHistory } from "@/components/stock-history";
import { Action } from "@/components/discovery-ui";
import { Ionicons } from "@expo/vector-icons";
import { router, useLocalSearchParams } from "expo-router";
import { useState } from "react";
import { Pressable, StyleSheet, Text, View } from "react-native";
import { FlowBridge } from "@/components/FlowBridge";
import { OptionHolders } from "@/components/ticker/OptionHolders";
import { MinorAdjustments } from "@/components/minor-adjustments";
import { TickerOptions } from "@/components/options/TickerOptions";
import { LeveragedCard } from "@/components/ticker/LeveragedCard";
import { Badge, Card, ErrorNote, FreshnessLabel, Hint, Loading, Monogram, Mono, Note, QueryStatus, Screen, SectionHeader, Tappable } from "@/components/ui";
import { useAppState } from "@/lib/app-state";
import { ApiError } from "@/lib/api";
import { inFile, latestFileDate } from "@/lib/when";
import { deltaLabel } from "@/lib/deltaPeriod";
import { evidenceNote, tickerEvidence } from "@/lib/derive";
import { isSignificant } from "@/lib/significance";
import { cleanName, formatPp, formatShareMove, formatUsd, formatUsdValue, formatWeight, freshnessLabel, sectorLabel } from "@/lib/format";
import { useTicker } from "@/lib/queries";
import { useStock } from "@/lib/discovery/api";
import { changeFlowUsd, evidenceTitle, hasReportingFunds, sharesUnchanged, tickerVerdict } from "@/lib/tickerView";
import { deltaColor, display, fonts, MIN_TAP, radii, spacing, type Palette } from "@/lib/theme";
import { useStyles, useTheme } from "@/lib/theme-context";
import type { Moved } from "@/lib/types";

const HOLDERS_COLLAPSED = 8;
const EVIDENCE_PER_SIDE = 3;

export default function TickerScreen() {
  const c = useTheme();
  const styles = useStyles(makeStyles);
  const { symbol: raw } = useLocalSearchParams<{ symbol: string }>();
  const symbol = String(raw ?? "").toUpperCase();
  const q = useTicker(symbol);
  const stock = useStock(symbol);
  const { isFollowing, toggleFollow } = useAppState();
  const [showAll, setShowAll] = useState(true);

  if (q.isLoading) return <Screen topInset={false}><Loading /></Screen>;
  if (!q.data) {
    const notFound = q.error instanceof ApiError && q.error.status === 404;
    return (
      <Screen topInset={false}>
        {notFound ? (
          <Card>
            <Text style={styles.symbol}>{symbol}</Text>
            <Note>No tracked fund holds {symbol}. Check the symbol, or browse funds in Explore.</Note>
          </Card>
        ) : (
          <ErrorNote onRetry={() => q.refetch()} />
        )}
      </Screen>
    );
  }

  const t = q.data;
  const holdings = t.holdings.filter((h) => !h.isOption).sort((a, b) => b.weight - a.weight);
  const providerByFund = new Map(t.holdings.map((h) => [h.fund, h.provider]));
  const { added, reduced, minor } = tickerEvidence(t.changes);
  const evidence = [...added.slice(0, EVIDENCE_PER_SIDE), ...reduced.slice(0, EVIDENCE_PER_SIDE)];
  const hiddenEvidence = added.length + reduced.length - evidence.length;
  const changeByFund = new Map(t.changes.filter((ch) => !ch.isOption).map((ch) => [ch.fund, ch]));
  const shown = showAll ? holdings : holdings.slice(0, HOLDERS_COLLAPSED);
  const following = isFollowing("ticker", symbol);
  const spanLabel = deltaLabel("Δ weight and shares", t);
  const reporting = hasReportingFunds(holdings.length);
  const inst = stock.data?.institutional;
  const quietText = `No change ${inFile(latestFileDate(t.holdings))}.`;
  // Zero reporting funds (e.g. an option-leg name that collides with an ETF ticker): never a direction.
  const verdict = !reporting
    ? "No change."
    : tickerVerdict({
        addedCount: added.length,
        reducedCount: reduced.length,
        institutional: inst ? { signal: inst.signal, daily: inst.daily, streak: inst.streak } : null,
        quietText,
      });
  return (
    <Screen topInset={false}>
      <QueryStatus q={q} />
      <View>
        <Text style={styles.eyebrow}>{sectorLabel(t.sector).toUpperCase() || "STOCK ACTIVITY"}</Text>
        <View style={{ flexDirection: "row", alignItems: "flex-end", gap: spacing.md, marginTop: spacing.xs }}>
          <Text style={styles.symbol}>{t.ticker}</Text>
          <Text style={styles.name} numberOfLines={1}>{cleanName(t.name)}</Text>
        </View>
        <Text style={styles.verdict}>{verdict}</Text>
        <View style={{ flexDirection: "row", alignItems: "center", gap: spacing.sm, marginTop: spacing.md }}>
          <View style={styles.pill}>
            <Text style={styles.pillText}>{holdings.length} reporting {holdings.length === 1 ? "fund" : "funds"}</Text>
          </View>
          <Pressable
            onPress={() => toggleFollow("ticker", symbol)}
            accessibilityRole="button"
            accessibilityState={{ selected: following }}
            style={[styles.follow, following && { backgroundColor: c.accent + "22", borderColor: c.accent }]}
          >
            <Ionicons name={following ? "star" : "star-outline"} size={15} color={following ? c.accent : c.textSecondary} />
            <Text style={[styles.followText, following && { color: c.accent }]}>{following ? "Following" : "Follow"}</Text>
          </Pressable>
        </View>
      </View>

      {reporting ? <StockHistory symbol={symbol} /> : null}
      {spanLabel ? <Hint>{spanLabel}</Hint> : null}
      <SectionHeader title={evidenceTitle(added.length, reduced.length)} right={<Action onPress={() => router.push(`/evidence/${encodeURIComponent(symbol)}`)}>View all →</Action>} />
      {evidence.length === 0 ? (
        <Card><Note>No fund made a significant move in {symbol} in the latest files. Older disclosures are marked below.</Note></Card>
      ) : (
        evidence.map((ch) => (
          <EvidenceCard key={ch.fund} change={ch} provider={providerByFund.get(ch.fund)} />
        ))
      )}
      {hiddenEvidence > 0 && <Hint>+{hiddenEvidence} more significant {hiddenEvidence === 1 ? "move" : "moves"} not shown</Hint>}
      <MinorAdjustments rows={minor} labelKey="fund" />

      <SectionHeader title="Who holds it" right={holdings.length > HOLDERS_COLLAPSED ? (
        <Pressable onPress={() => setShowAll((v) => !v)} accessibilityRole="button" style={{ minHeight: MIN_TAP, justifyContent: "center" }}>
          <Text style={{ color: c.accent, fontFamily: fonts.bodyBold, fontSize: 12 }}>{showAll ? "Show fewer" : `View all ${holdings.length} ↗`}</Text>
        </Pressable>
      ) : undefined} />
      <View>
        {shown.map((h) => {
          const ch = changeByFund.get(h.fund);
          const shares = (h as typeof h & { shares?: number | null }).shares;
          return (
            <Tappable key={h.fund} onPress={() => router.push(`/fund/${encodeURIComponent(h.fund)}`)} style={styles.holderRow}>
              <Monogram label={h.fund} />
              <View style={{ flex: 1, gap: 2 }}>
                <View style={{ flexDirection: "row", alignItems: "center", gap: 6 }}>
                  <Text style={styles.holderTitle}>{h.fund}</Text>
                  {ch?.type === "NEW" ? <Badge label="NEW" color={c.isNew} /> : ch?.type === "REMOVED" ? <Badge label="EXIT" color={c.sell} /> : null}
                </View>
                <View style={{ flexDirection: "row", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
                  <Hint>{h.provider} · {shares == null ? "Shares unknown" : `${shares.toLocaleString()} shares`}</Hint>
                  <FreshnessLabel freshness={freshnessLabel({ stale: h.stale, date: h.fileDate })} />
                </View>
              </View>
              <View style={{ alignItems: "flex-end" }}>
                <Mono bold style={{ fontSize: 15 }}>{formatWeight(h.weight)}</Mono>
                {h.positionUsd != null ? <Hint>est. {formatUsd(h.positionUsd)}</Hint> : null}
                {ch && isSignificant(ch.fund, ch.activeWeightDelta)
                  ? <Mono style={{ fontSize: 11, color: deltaColor(ch.activeWeightDelta, c) }}>{formatPp(ch.activeWeightDelta)}</Mono>
                  : <Hint>fund allocation</Hint>}
              </View>
            </Tappable>
          );
        })}
      </View>

      <OptionHolders symbol={symbol} holdings={t.holdings} changes={t.changes} />

      <TickerOptions symbol={symbol} />

      <LeveragedCard symbol={symbol} />

      <Hint style={{ marginTop: spacing.md }}>Source name: {t.name}</Hint>
      <FlowBridge ticker={symbol} />
    </Screen>
  );
}

function EvidenceCard({ change, provider }: { change: Moved; provider?: string }) {
  const c = useTheme();
  const styles = useStyles(makeStyles);
  const up = change.activeWeightDelta > 0;
  const color = up ? c.buy : c.sell;
  // Same per-share price as the exposure card (the fund's own market value / shares), never weight x AUM.
  const flowUsd = changeFlowUsd(change);
  const usd = { usd: flowUsd, estimated: true };
  return (
    <Tappable onPress={() => router.push(`/fund/${encodeURIComponent(change.fund)}`)}>
      <Card style={{ gap: spacing.sm }}>
        <View style={{ flexDirection: "row", alignItems: "center", justifyContent: "space-between" }}>
          <Text style={styles.cardFund}>
            {change.fund}
            {provider ? <Text style={{ color: c.textMuted, fontFamily: fonts.body }}> / {provider}</Text> : null}
          </Text>
          <View style={{ flexDirection: "row", gap: 6, alignItems: "center" }}>
            {change.type === "NEW" && <Badge label="NEW" color={c.isNew} />}
            {sharesUnchanged(change)
              ? <Badge label="WEIGHT DRIFT" color={c.textMuted} />
              : <Badge label={up ? "ADDED" : "REDUCED"} color={color} />}
          </View>
        </View>
        <View style={{ flexDirection: "row", alignItems: "baseline", gap: 6 }}>
          <Text style={[styles.bigDelta, { color }]}>{formatPp(change.activeWeightDelta)}</Text>
          <Hint>active weight</Hint>
        </View>
        <Text style={styles.step}>
          Fund weight <Text style={styles.stepVal}>{formatWeight(change.previousWeight)}</Text> → <Text style={[styles.stepVal, { color: c.textPrimary }]}>{formatWeight(change.currentWeight)}</Text>
          {flowUsd != null ? <Text style={{ color: c.textMuted }}>  ·  {formatUsdValue(usd)} flow</Text> : null}
        </Text>
        {formatShareMove(change.previousShares, change.currentShares) ? <Hint>{formatShareMove(change.previousShares, change.currentShares)}</Hint> : null}
        <Text style={styles.evNote}>{evidenceNote(change)}</Text>
      </Card>
    </Tappable>
  );
}

const makeStyles = (c: Palette) =>
  StyleSheet.create({
    eyebrow: { color: c.textMuted, fontFamily: fonts.bodyBold, fontSize: 11, letterSpacing: 1.4 },
    symbol: { ...display, color: c.textPrimary, fontSize: 56, lineHeight: 60 },
    name: { color: c.textMuted, fontFamily: fonts.body, fontSize: 15, flex: 1, paddingBottom: 10 },
    verdict: { ...display, color: c.textPrimary, fontSize: 24, letterSpacing: -0.8, marginTop: spacing.xs },
    pill: { borderColor: c.border, borderWidth: 1, borderRadius: radii.pill, paddingHorizontal: 12, minHeight: 32, justifyContent: "center", backgroundColor: c.card },
    pillText: { color: c.textSecondary, fontFamily: fonts.bodyMedium, fontSize: 12 },
    follow: {
      flexDirection: "row", alignItems: "center", gap: 6, minHeight: MIN_TAP, paddingHorizontal: spacing.md,
      borderWidth: 1, borderColor: c.border, borderRadius: radii.pill, backgroundColor: c.card,
    },
    followText: { color: c.textSecondary, fontFamily: fonts.bodyBold, fontSize: 13 },
    cardFund: { color: c.textPrimary, fontFamily: fonts.bodyBold, fontSize: 15, flexShrink: 1 },
    bigDelta: { fontFamily: fonts.monoBold, fontSize: 32, letterSpacing: -1 },
    step: { color: c.textMuted, fontFamily: fonts.body, fontSize: 13 },
    stepVal: { fontFamily: fonts.mono, color: c.textSecondary },
    evNote: { color: c.textMuted, fontFamily: fonts.body, fontSize: 12, lineHeight: 17, borderTopColor: c.border, borderTopWidth: 1, paddingTop: spacing.sm },
    holderRow: { flexDirection: "row", alignItems: "center", gap: spacing.md, paddingVertical: spacing.sm, borderBottomColor: c.border, borderBottomWidth: 1 },
    holderTitle: { color: c.textPrimary, fontFamily: fonts.bodyBold, fontSize: 15 },
  });
