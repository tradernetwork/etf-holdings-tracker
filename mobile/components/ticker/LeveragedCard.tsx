import { StyleSheet, Text, View } from "react-native";
import { Card, Hint, Mono, SectionHeader } from "@/components/ui";
import { useLeveraged } from "@/lib/fundQueries";
import { formatDollarVolume, formatLeverage, isThin, type LeveragedDetail, type LeveragedFund } from "@/lib/leveraged";
import { fonts, spacing, type Palette } from "@/lib/theme";
import { useStyles, useTheme } from "@/lib/theme-context";

/**
 * "Trade it levered": the most traded leveraged long and inverse fund on this ticker
 * (/api/v1/leveraged/{symbol}). Optional: renders nothing while loading, on a 404 or an error.
 */
export function LeveragedCard({ symbol }: { symbol: string }) {
  const q = useLeveraged(symbol);
  const d = q.data;
  if (!d || (!d.long && !d.short)) return null;
  return <LeveragedView d={d} symbol={symbol} />;
}

export function LeveragedView({ d, symbol }: { d: LeveragedDetail; symbol: string }) {
  const via = d.matchedVia === "fund" ? `${symbol} is itself a leveraged fund on ${d.underlying}. ` : d.matchedVia === "alias" ? `Mapped to ${d.underlying}. ` : "";
  return (
    <>
      <SectionHeader title={`Trade ${d.underlying} levered`} />
      <Card style={{ gap: spacing.sm }}>
        <View style={{ flexDirection: "row", gap: spacing.md }}>
          <Side label="Long" f={d.long} others={d.otherLongs} thin={d.thinBelowUsd} side="long" />
          <Side label="Short" f={d.short} others={d.otherShorts} thin={d.thinBelowUsd} side="short" />
        </View>
        <Hint>{via}Most traded fund by 20-day average dollar volume{d.asOf ? `, as of ${d.asOf}` : ""}. Leveraged funds reset daily and decay when held.</Hint>
      </Card>
    </>
  );
}

function Side({ label, f, others, thin, side }: { label: string; f: LeveragedFund | null; others: string[]; thin: number; side: "long" | "short" }) {
  const c = useTheme();
  const styles = useStyles(makeStyles);
  return (
    <View style={{ flex: 1, gap: 2 }}>
      <Hint>{label.toUpperCase()}</Hint>
      {f ? (
        <>
          <Text style={[styles.symbol, { color: side === "long" ? c.buy : c.sell }]}>
            {f.symbol} <Text style={styles.lev}>{formatLeverage(f.leverage)}</Text>
          </Text>
          <Mono style={{ fontSize: 11, color: c.textSecondary }}>{formatDollarVolume(f.avgDollarVolume20d)}/day</Mono>
          {isThin(f, thin) ? <Hint>Thin: wide spreads</Hint> : null}
          {others.length > 0 ? <Hint>Also {others.join(", ")}</Hint> : null}
        </>
      ) : (
        <Hint>No {side === "long" ? "leveraged long" : "inverse"} fund</Hint>
      )}
    </View>
  );
}

const makeStyles = (c: Palette) =>
  StyleSheet.create({
    symbol: { fontFamily: fonts.bodyBold, fontSize: 18 },
    lev: { fontFamily: fonts.body, fontSize: 13, color: c.textSecondary },
  });
