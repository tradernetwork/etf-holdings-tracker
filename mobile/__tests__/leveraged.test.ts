import { formatDollarVolume, formatLeverage, isThin } from "../lib/leveraged";

describe("leveraged card formatting", () => {
  it("writes dollar volume like the source list", () => {
    expect(formatDollarVolume(554175832)).toBe("$554M");
    expect(formatDollarVolume(12462199404)).toBe("$12.5B");
    expect(formatDollarVolume(4_600_000)).toBe("$4.6M");
    expect(formatDollarVolume(50_000)).toBe("<$0.1M");
    expect(formatDollarVolume(null)).toBe("—");
  });
  it("signs leverage", () => {
    expect(formatLeverage(2)).toBe("+2x");
    expect(formatLeverage(-3)).toBe("-3x");
    expect(formatLeverage(1.25)).toBe("+1.25x");
  });
  it("flags thin funds under the line", () => {
    expect(isThin({ symbol: "X", leverage: 2, avgDollarVolume20d: 1e6 }, 5e6)).toBe(true);
    expect(isThin({ symbol: "X", leverage: 2, avgDollarVolume20d: 6e6 }, 5e6)).toBe(false);
  });
});
