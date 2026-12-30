import { TM_URL, tmFundHref, tmHref } from "@/lib/tm";

describe("links to TraderMatrix", () => {
  const TAG = "?utm_source=tickertrace&utm_medium=app";
  it("say where the visit came from and never carry a referral code", () => {
    for (const u of [TM_URL, tmHref("NVDA"), tmHref("$$"), tmFundHref(), tmFundHref("ARKK")]) {
      expect(u).toContain(TAG);
      expect(u).not.toContain("ref=");
    }
  });
  it("open the fund's own page, or the list when there is no usable fund", () => {
    expect(tmFundHref("arkk")).toBe(`https://www.tradermatrix.pro/funds/ARKK${TAG}`);
    expect(tmFundHref()).toBe(`https://www.tradermatrix.pro/funds${TAG}`);
    expect(tmFundHref("a/b")).toBe(`https://www.tradermatrix.pro/funds${TAG}`);
  });
});
