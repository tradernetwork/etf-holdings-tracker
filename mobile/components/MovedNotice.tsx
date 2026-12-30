import { Linking, Pressable, StyleSheet, Text } from "react-native";
import { Card } from "@/components/ui";
import type { Follow } from "@/lib/follows";
import { tmFundHref } from "@/lib/tm";
import { fonts, MIN_TAP, radii, spacing, type Palette } from "@/lib/theme";
import { useStyles } from "@/lib/theme-context";

/** TickerTrace moved into TraderMatrix (2026-12-29). Follows live only on this phone, so the Following tab
 *  passes them in and each followed fund gets a link to the page where it can be followed again. */
export function MovedNotice({ follows = [] }: { follows?: Follow[] }) {
  const styles = useStyles(makeStyles);
  const funds = follows.filter((f) => f.kind === "fund").map((f) => f.symbol);
  return (
    <Card style={styles.card}>
      <Text style={styles.title}>We moved to TraderMatrix</Text>
      <Text style={styles.body}>
        {funds.length > 0
          ? "Your follows are saved only on this phone. Open each fund on TraderMatrix and press Follow to keep your alerts. It is free."
          : "Every fund is there now, free. Follow one and we tell you when it buys or sells. This app still works for now, but new things go there."}
      </Text>
      {(funds.length > 0 ? funds : [undefined]).map((fund) => (
        <Pressable key={fund ?? "all"} onPress={() => void Linking.openURL(tmFundHref(fund))} accessibilityRole="link" style={styles.cta}>
          <Text style={styles.ctaText}>{fund ? `Open ${fund} on TraderMatrix` : "See the funds on TraderMatrix"}</Text>
        </Pressable>
      ))}
    </Card>
  );
}

const makeStyles = (c: Palette) =>
  StyleSheet.create({
    card: { gap: spacing.sm, borderColor: c.accent },
    title: { color: c.textPrimary, fontFamily: fonts.bodyBold, fontSize: 16 },
    body: { color: c.textSecondary, fontFamily: fonts.body, fontSize: 14, lineHeight: 20 },
    cta: { minHeight: MIN_TAP, borderRadius: radii.pill, backgroundColor: c.accent, alignItems: "center", justifyContent: "center", paddingHorizontal: spacing.md },
    ctaText: { color: c.onAccent, fontFamily: fonts.bodyBold, fontSize: 14 },
  });
