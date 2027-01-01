import requests
from bs4 import BeautifulSoup
import pandas as pd
import re
import datetime
import os
import sys
import time
import io
import glob
import json
import sqlite3
import urllib.parse
import yfinance as yf
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from db_setup import setup_database
from cusip_lookup import CusipLookup


# ─── HTTP helpers with retry (review #17) ───────────────────────────
# Transient 5xx / connection errors / read timeouts retry up to 3 times
# with exponential backoff (2s, 4s, 8s capped at 10s). 4xx errors don't
# retry — those mean the URL is wrong, retrying won't help.
_RETRY = retry(
    reraise=True,
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type((
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        requests.exceptions.ChunkedEncodingError,
    )),
)


@_RETRY
def _http_get(url: str, headers: dict | None = None, timeout: int = 30) -> requests.Response:
    """GET with retry on transient network errors. 4xx/5xx still surface to caller."""
    response = requests.get(url, headers=headers, timeout=timeout)
    # 5xx are typically transient — raise so tenacity retries.
    if 500 <= response.status_code < 600:
        response.raise_for_status()
    return response


@_RETRY
def _http_post(url: str, headers: dict | None = None, data: dict | None = None, timeout: int = 30) -> requests.Response:
    """POST with retry on transient network errors."""
    response = requests.post(url, headers=headers, data=data, timeout=timeout)
    if 500 <= response.status_code < 600:
        response.raise_for_status()
    return response

# Configuration
FUNDS = [
    {'ticker': 'AVUV', 'type': 'avantis', 'id': '119'},
    {'ticker': 'AVLV', 'type': 'avantis', 'id': '806'},
    {'ticker': 'AVMV', 'type': 'avantis', 'id': '823'},
    {'ticker': 'AVEM', 'type': 'avantis', 'id': '118'},
    {'ticker': 'AVDV', 'type': 'avantis', 'id': '120'},
    {'ticker': 'AVDE', 'type': 'avantis', 'id': '116'},
    {'ticker': 'AVUS', 'type': 'avantis', 'id': '114'},
    {'ticker': 'AVSC', 'type': 'avantis', 'id': '457'},
    {'ticker': 'AVES', 'type': 'avantis', 'id': '808'},
    {'ticker': 'AVIV', 'type': 'avantis', 'id': '807'},
    {'ticker': 'KYLD', 'type': 'csv', 'url': 'https://web.services.kurvinvest.com/etfdata/KYLD/holdings.csv'},
    {'ticker': 'KQQQ', 'type': 'csv', 'url': 'https://web.services.kurvinvest.com/etfdata/KQQQ/holdings.csv'},
    {'ticker': 'TSLP', 'type': 'csv', 'url': 'https://web.services.kurvinvest.com/etfdata/TSLP/holdings.csv'},
    {'ticker': 'BLOX', 'type': 'csv', 'url': 'https://nicholasx.com/wp-content/uploads/data/TidalFG_Holdings_BLOX.csv'},
    # NestYield froze these fixed `uploads/data/` URLs on 2026-08-14 (they still
    # answer 200 with that day's file) and now publishes dated, versioned media
    # uploads linked from each fund page, e.g.
    # uploads/2026/09/TidalFG_Holdings_EGGQ-10.csv. `page` makes
    # get_holdings_csv discover the current link each run; `url` is the fallback.
    {'ticker': 'EGGQ', 'type': 'csv', 'page': 'https://nestyield.com/fund-eggq.html', 'url': 'https://nestyield.com/m9k.87d.mytemp.website/Tidaldata/TidalFG_Holdings_EGGQ.csv'},
    {'ticker': 'EGGY', 'type': 'csv', 'page': 'https://nestyield.com/fund-eggy.html', 'url': 'https://nestyield.com/m9k.87d.mytemp.website/Tidaldata/TidalFG_Holdings_EGGY.csv'},
    {'ticker': 'EGGS', 'type': 'csv', 'page': 'https://nestyield.com/fund-eggs.html', 'url': 'https://nestyield.com/m9k.87d.mytemp.website/Tidaldata/TidalFG_Holdings_EGGS.csv'},
    {'ticker': 'ULTY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/ULTY/TidalFG_Holdings_ULTY.csv'},
    {'ticker': 'SLTY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/SLTY/TidalFG_Holdings_SLTY.csv'},
    {'ticker': 'CHPY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/CHPY/TidalFG_Holdings_CHPY.csv'},
    {'ticker': 'YMAX', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/YMAX/TidalFG_Holdings_YMAX.csv'},
    {'ticker': 'AMDY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/AMDY/TidalFG_Holdings_AMDY.csv'},
    {'ticker': 'AMZY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/AMZY/TidalFG_Holdings_AMZY.csv'},
    {'ticker': 'GOOY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/GOOY/TidalFG_Holdings_GOOY.csv'},
    {'ticker': 'GDXY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/GDXY/TidalFG_Holdings_GDXY.csv'},

    # ARK Invest
    {'ticker': 'ARKK', 'type': 'csv', 'url': 'https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_INNOVATION_ETF_ARKK_HOLDINGS.csv'},
    {'ticker': 'ARKQ', 'type': 'csv', 'url': 'https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_AUTONOMOUS_TECH._&_ROBOTICS_ETF_ARKQ_HOLDINGS.csv'},
    {'ticker': 'ARKW', 'type': 'csv', 'url': 'https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_NEXT_GENERATION_TECHNOLOGY_ETF_ARKW_HOLDINGS.csv'},
    {'ticker': 'ARKG', 'type': 'csv', 'url': 'https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_GENOMIC_REVOLUTION_ETF_ARKG_HOLDINGS.csv'},
    {'ticker': 'ARKF', 'type': 'csv', 'url': 'https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_BLOCKCHAIN_&_FINTECH_INNOVATION_ETF_ARKF_HOLDINGS.csv'},
    {'ticker': 'ARKX', 'type': 'csv', 'url': 'https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_SPACE_&_DEFENSE_INNOVATION_ETF_ARKX_HOLDINGS.csv'},

    # Corgi Funds — thematic + founder-led (JSON API, one call per fund)
    {'ticker': 'EUV',  'type': 'corgi'},  # Lithography & Semiconductor Photonics
    {'ticker': 'CMAG', 'type': 'corgi'},  # Mag 7
    {'ticker': 'CQTM', 'type': 'corgi'},  # Quantum Computing
    {'ticker': 'XA',   'type': 'corgi'},  # AI Cybersecurity
    {'ticker': 'EYES', 'type': 'corgi'},  # Data & Surveillance
    {'ticker': 'KYC',  'type': 'corgi'},  # Digital Banking & Fintech Infrastructure
    {'ticker': 'GNMX', 'type': 'corgi'},  # Genomics & Precision Medicine
    {'ticker': 'AV',   'type': 'corgi'},  # Aerospace & Commercial Aviation
    {'ticker': 'DOCK', 'type': 'corgi'},  # Ports, Rail & Freight
    {'ticker': 'WATS', 'type': 'corgi'},  # Battery Energy Storage
    {'ticker': 'GLAM', 'type': 'corgi'},  # Beauty, Skincare & Aesthetics
    {'ticker': 'NYNY', 'type': 'corgi'},  # NYC Based
    {'ticker': 'STYL', 'type': 'corgi'},  # Style/Fashion
    {'ticker': 'WNDR', 'type': 'corgi'},  # Wonder/Innovation
    {'ticker': 'FDRS', 'type': 'corgi'},  # Founder-Led ETF
    {'ticker': 'FDRX', 'type': 'corgi'},  # Founder-Led 2x Daily

    # Sprott — actively managed precious metals miners
    {'ticker': 'GBUG', 'type': 'sprott', 'url': 'https://sprottetfs.com/gbug-sprott-active-gold-silver-miners-etf/#secHoldings'},

    # Amplify ETFs — thematic + dividend/income (public Google Firestore feed).
    # Holdings live at funds/{TICKER}/holdings/{YYYY-MM-DD} in the
    # amplify-etfs-data-feed project; see get_holdings_amplify.
    {'ticker': 'BLOK', 'type': 'amplify'},  # Blockchain Technology
    {'ticker': 'AIEQ', 'type': 'amplify'},  # AI Powered Equity
    {'ticker': 'ETHO', 'type': 'amplify'},  # Etho Climate Leadership US
    {'ticker': 'IBUY', 'type': 'amplify'},  # Online Retail
    {'ticker': 'HACK', 'type': 'amplify'},  # Cybersecurity
    {'ticker': 'SILJ', 'type': 'amplify'},  # Junior Silver Miners
    {'ticker': 'BATT', 'type': 'amplify'},  # Lithium & Battery Technology
    {'ticker': 'IPAY', 'type': 'amplify'},  # Digital Payments
    {'ticker': 'ITEQ', 'type': 'amplify'},  # Israel Technology
    {'ticker': 'COWS', 'type': 'amplify'},  # Cash Flow Cow (free cash flow)
    {'ticker': 'DRVR', 'type': 'amplify'},  # Autonomous & Electric Vehicles
    {'ticker': 'AWAY', 'type': 'amplify'},  # Travel Tech
    {'ticker': 'CNBS', 'type': 'amplify'},  # Seymour Cannabis
    {'ticker': 'GAMR', 'type': 'amplify'},  # Video Game Tech
    {'ticker': 'DIVO', 'type': 'amplify'},  # CWP Enhanced Dividend Income
    {'ticker': 'QDVO', 'type': 'amplify'},  # Enhanced Nasdaq-100 Income
    {'ticker': 'IDVO', 'type': 'amplify'},  # International Enhanced Dividend Income
    {'ticker': 'YYY',  'type': 'amplify'},  # High Income (fund of closed-end funds)

    # Roundhill WeeklyPay — bulk CSV filtered by Account column
    {'ticker': 'MSTW', 'type': 'roundhill'},
    {'ticker': 'NVDW', 'type': 'roundhill'},
    {'ticker': 'COIW', 'type': 'roundhill'},
    {'ticker': 'TSLW', 'type': 'roundhill'},
    {'ticker': 'HOOW', 'type': 'roundhill'},
    {'ticker': 'PLTW', 'type': 'roundhill'},
    {'ticker': 'AMDW', 'type': 'roundhill'},
    {'ticker': 'TOPW', 'type': 'roundhill'},
    {'ticker': 'XPAY', 'type': 'roundhill'},
    {'ticker': 'WEEK', 'type': 'roundhill'},
    # Roundhill daily/weekly options ETFs
    {'ticker': 'QDTE', 'type': 'roundhill'},
    {'ticker': 'XDTE', 'type': 'roundhill'},
    {'ticker': 'RDTE', 'type': 'roundhill'},
    {'ticker': 'YBTC', 'type': 'roundhill'},
    # Roundhill actively managed equity — a real stock-picker book, unlike the
    # WeeklyPay/options funds above. 'active_book' runs the normalisation in
    # _prepare_roundhill_active_book (swap consolidation, local-ticker cleanup).
    # DRAM (memory chips) holds ~40% of its book as total-return swaps on
    # names it also holds directly; CHAT (generative AI) is all cash equities.
    {'ticker': 'DRAM', 'type': 'roundhill', 'active_book': True},  # Memory
    {'ticker': 'CHAT', 'type': 'roundhill', 'active_book': True},  # Generative AI & Technology
    # YieldMax single-stock
    {'ticker': 'MSTY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/MSTY/TidalFG_Holdings_MSTY.csv'},
    {'ticker': 'NVDY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/NVDY/TidalFG_Holdings_NVDY.csv'},
    {'ticker': 'CONY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/CONY/TidalFG_Holdings_CONY.csv'},
    {'ticker': 'TSLY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/TSLY/TidalFG_Holdings_TSLY.csv'},
    {'ticker': 'HOOY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/HOOY/TidalFG_Holdings_HOOY.csv'},
    {'ticker': 'PLTY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/PLTY/TidalFG_Holdings_PLTY.csv'},
    {'ticker': 'YMAG', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/YMAG/TidalFG_Holdings_YMAG.csv'},
    {'ticker': 'MSST', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/MSST/TidalFG_Holdings_MSST.csv'},
    {'ticker': 'NVIT', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/NVIT/TidalFG_Holdings_NVIT.csv'},
    # Neos income ETFs: Tidal-style columns but numbers arrive as text ("$1,234", "0.07%").
    {'ticker': 'SPYI', 'type': 'csv', 'url': 'https://www.neosfunds.com/wp-admin/admin-ajax.php?action=download_holdings_csv&ticker=SPYI'},
    {'ticker': 'QQQI', 'type': 'csv', 'url': 'https://www.neosfunds.com/wp-admin/admin-ajax.php?action=download_holdings_csv&ticker=QQQI'},
    {'ticker': 'IWMI', 'type': 'csv', 'url': 'https://www.neosfunds.com/wp-admin/admin-ajax.php?action=download_holdings_csv&ticker=IWMI'},
    {'ticker': 'BTCI', 'type': 'csv', 'url': 'https://www.neosfunds.com/wp-admin/admin-ajax.php?action=download_holdings_csv&ticker=BTCI'},
    {'ticker': 'CSHI', 'type': 'csv', 'url': 'https://www.neosfunds.com/wp-admin/admin-ajax.php?action=download_holdings_csv&ticker=CSHI'},
    {'ticker': 'IAUI', 'type': 'csv', 'url': 'https://www.neosfunds.com/wp-admin/admin-ajax.php?action=download_holdings_csv&ticker=IAUI'},
    # YieldMax additions (2026-10-14): same Tidal CSV feed as above. ABNY, DISO and JPMO
    # were probed but their files are months stale (likely liquidated), so skipped.
    {'ticker': 'AIYY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/AIYY/TidalFG_Holdings_AIYY.csv'},
    {'ticker': 'BABO', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/BABO/TidalFG_Holdings_BABO.csv'},
    {'ticker': 'BIGY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/BIGY/TidalFG_Holdings_BIGY.csv'},
    {'ticker': 'CRSH', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/CRSH/TidalFG_Holdings_CRSH.csv'},
    {'ticker': 'CVNY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/CVNY/TidalFG_Holdings_CVNY.csv'},
    {'ticker': 'DIPS', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/DIPS/TidalFG_Holdings_DIPS.csv'},
    {'ticker': 'FBY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/FBY/TidalFG_Holdings_FBY.csv'},
    {'ticker': 'FIAT', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/FIAT/TidalFG_Holdings_FIAT.csv'},
    {'ticker': 'GPTY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/GPTY/TidalFG_Holdings_GPTY.csv'},
    {'ticker': 'LFGY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/LFGY/TidalFG_Holdings_LFGY.csv'},
    {'ticker': 'MARO', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/MARO/TidalFG_Holdings_MARO.csv'},
    {'ticker': 'MRNY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/MRNY/TidalFG_Holdings_MRNY.csv'},
    {'ticker': 'MSFO', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/MSFO/TidalFG_Holdings_MSFO.csv'},
    {'ticker': 'NFLY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/NFLY/TidalFG_Holdings_NFLY.csv'},
    {'ticker': 'OARK', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/OARK/TidalFG_Holdings_OARK.csv'},
    {'ticker': 'PYPY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/PYPY/TidalFG_Holdings_PYPY.csv'},
    {'ticker': 'RDTY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/RDTY/TidalFG_Holdings_RDTY.csv'},
    {'ticker': 'SDTY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/SDTY/TidalFG_Holdings_SDTY.csv'},
    {'ticker': 'SMCY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/SMCY/TidalFG_Holdings_SMCY.csv'},
    {'ticker': 'SNOY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/SNOY/TidalFG_Holdings_SNOY.csv'},
    {'ticker': 'SOXY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/SOXY/TidalFG_Holdings_SOXY.csv'},
    {'ticker': 'TSMY', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/TSMY/TidalFG_Holdings_TSMY.csv'},
    {'ticker': 'WNTR', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/WNTR/TidalFG_Holdings_WNTR.csv'},
    {'ticker': 'XOMO', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/XOMO/TidalFG_Holdings_XOMO.csv'},
    {'ticker': 'YQQQ', 'type': 'csv', 'url': 'https://yieldmaxetfs.com/wp-content/uploads/funds/YQQQ/TidalFG_Holdings_YQQQ.csv'},
    # REX Shares Growth & Income (weekly pay).
    # MSII/COII/HOII/PLTI were liquidated by REX on 2026-06-16 (trading halted
    # 2026-06-09) — removed from tracking. NVII and TSII were not part of that
    # liquidation and remain live.
    {'ticker': 'NVII', 'type': 'csv', 'url': 'https://www.rexshares.com/nvii/', 'method': 'post', 'data': {'CSV': 'Download CSV', 'symbol': 'NVII'}},
    {'ticker': 'TSII', 'type': 'csv', 'url': 'https://www.rexshares.com/tsii/', 'method': 'post', 'data': {'CSV': 'Download CSV', 'symbol': 'TSII'}},
    # REX income funds added 2026-10-14 (same POST download as ULTI/NVII/TSII)
    {'ticker': 'FEPI', 'type': 'csv', 'url': 'https://www.rexshares.com/fepi/', 'method': 'post', 'data': {'CSV': 'Download CSV', 'symbol': 'FEPI'}},
    {'ticker': 'AIPI', 'type': 'csv', 'url': 'https://www.rexshares.com/aipi/', 'method': 'post', 'data': {'CSV': 'Download CSV', 'symbol': 'AIPI'}},
    {'ticker': 'CEPI', 'type': 'csv', 'url': 'https://www.rexshares.com/cepi/', 'method': 'post', 'data': {'CSV': 'Download CSV', 'symbol': 'CEPI'}},

    # Capital Group — actively managed, multi-manager active-equity ETFs.
    # Daily holdings via a public XLSX download endpoint; see get_holdings_capitalgroup.
    {'ticker': 'CGDV', 'type': 'capitalgroup'},  # Dividend Value
    {'ticker': 'CGGR', 'type': 'capitalgroup'},  # Growth
    {'ticker': 'CGGO', 'type': 'capitalgroup'},  # Global Growth Equity
    {'ticker': 'CGUS', 'type': 'capitalgroup'},  # Core Equity
    {'ticker': 'CGXU', 'type': 'capitalgroup'},  # International Focus Equity

    # First Trust — actively managed (long/short equity, multi-manager small
    # cap, sub-advised international equity, energy infrastructure,
    # crypto-adjacent equity). Holdings page renders server-side; see
    # get_holdings_firsttrust. CIBR (passive, quarterly-rebalanced) and NTRL
    # (swap-based market-neutral, short exposure not cleanly attributable)
    # were deliberately excluded from this pass.
    {'ticker': 'FTLS', 'type': 'firsttrust'},  # Long/Short Equity
    {'ticker': 'WCME', 'type': 'firsttrust'},  # WCM/BNY International Equity
    {'ticker': 'WCMG', 'type': 'firsttrust'},  # WCM/BNY Global Equity
    {'ticker': 'WCMI', 'type': 'firsttrust'},  # WCM/BNY International Small Cap
    {'ticker': 'CRPT', 'type': 'firsttrust'},  # SkyBridge Crypto Industry & Digital Economy
    {'ticker': 'MMSC', 'type': 'firsttrust'},  # Multi Manager Small Cap
    {'ticker': 'EMLP', 'type': 'firsttrust'},  # North American Energy Infrastructure

    # Global X — index covered-call / risk-managed income ETFs (dated full-holdings CSV);
    # see get_holdings_globalx. Added 2026-10-14. RYLG, QCLR, XCLR skipped (under $10M).
    {'ticker': 'QYLD', 'type': 'globalx'},
    {'ticker': 'XYLD', 'type': 'globalx'},
    {'ticker': 'RYLD', 'type': 'globalx'},
    {'ticker': 'QRMI', 'type': 'globalx'},
    {'ticker': 'XRMI', 'type': 'globalx'},
    {'ticker': 'QYLG', 'type': 'globalx'},
    {'ticker': 'XYLG', 'type': 'globalx'},
    {'ticker': 'DJIA', 'type': 'globalx'},

    # VanEck / Tuttle Capital — added 2026-11-04 (TraderMatrix #1408).
    {'ticker': 'WARP', 'type': 'vaneck'},   # VanEck Space ETF (index-tracking)
    {'ticker': 'FOTO', 'type': 'tuttle'},   # Tuttle Capital Pure Play Photonics (active, swap-heavy)

    # State Street actively managed ETFs, added 2026-12-28. The issuer's daily
    # XLSX (same file family as the SPDR sector funds).
    {'ticker': 'DECO', 'type': 'ssga'},     # Galaxy Digital Asset Ecosystem
    {'ticker': 'TEKX', 'type': 'ssga'},     # Galaxy Transformative Tech Accelerators
    {'ticker': 'HECO', 'type': 'ssga'},     # Galaxy Hedged Digital Asset Ecosystem (collars)
    {'ticker': 'SPIN', 'type': 'ssga'},     # US Equity Premium Income (writes SPX calls)
]

AVANTIS_BASE_URL_TEMPLATE = "https://www.avantisinvestors.com/avantis-investments/total-holdings/{id}/?type=etf"
CORGI_API_URL = "https://cmltk98h4m.execute-api.us-east-2.amazonaws.com/api/v1/holdings"
# Amplify ETFs publish holdings via a public Google Firestore project. Their
# website reads it client-side with this (public) API key; read rules are open
# on the funds/* paths, so the Firestore REST API needs no auth. Same call the
# browser makes — see get_holdings_amplify.
AMPLIFY_FIRESTORE_PROJECT = "amplify-etfs-data-feed"
AMPLIFY_FIRESTORE_KEY = "AIzaSyCibhGo4lu8ZALtBvf_ZT351BDMUPqOYjc"
AMPLIFY_FIRESTORE_BASE = (
    f"https://firestore.googleapis.com/v1/projects/{AMPLIFY_FIRESTORE_PROJECT}"
    "/databases/(default)/documents"
)
# Capital Group's holdings page (capitalgroup.com/.../holdings?etf=TICKER) is a
# client-rendered Next.js app with no data in the initial HTML — but the "Download"
# button behind it hits a plain, unauthenticated REST endpoint that returns an XLSX
# workbook directly, no browser required. Discovered via the app's Next.js rewrite
# rules (source: "/api/investment-service/:slug*") and confirmed live. See
# get_holdings_capitalgroup.
CAPITALGROUP_API_URL = "https://www.capitalgroup.com/api/investments/investment-service/v1/etfs"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

# Directory Structure
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(SCRIPT_DIR, "data")
RAW_DIR = os.path.join(DATA_DIR, "raw")
# DB Path
DB_PATH = os.path.join(DATA_DIR, "holdings.db")
LOG_FILE = os.path.join(SCRIPT_DIR, "scraper.log")
DASHBOARD_CSV = os.path.join(SCRIPT_DIR, "normalized_holdings.csv")

# Ensure directories exist
for d in [RAW_DIR]:
    os.makedirs(d, exist_ok=True)

# Column mapping for normalization
COLUMN_MAPPING = {
    'name': 'Name',
    'ticker': 'Ticker',
    'securityType': 'Security Type',
    'shareQuantity': 'Share Quantity',
    'baseMarketValue': 'Market Value',
    'weight': 'Weight',
    'sector': 'Sector',
    'country': 'Country',
    'cusip': 'CUSIP',
    'isin': 'ISIN',
    'sedol': 'SEDOL',
    'coupon': 'Coupon',
    'maturityDate': 'Maturity Date',
    'Description': 'Name',
    'Ticker': 'Ticker',
    'Quantity': 'Share Quantity',
    'Market Value': 'Market Value',
    '% of fund': 'Weight',
    'CUSIP': 'CUSIP',
    'StockTicker': 'Ticker',
    'SecurityName': 'Name',
    'Shares': 'Share Quantity',
    'MarketValue': 'Market Value',
    'Weightings': 'Weight',
    'Symbol': 'Ticker',
    'Shares Held': 'Share Quantity',
    'Net Value': 'Market Value',
    'Weighting': 'Weight',
    'Security Identifier': 'CUSIP',
    'fund': 'ETF Ticker',
    'company': 'Name',
    'shares': 'Share Quantity',
    'market value ($)': 'Market Value',
    'weight (%)': 'Weight',
    'Weight (%)': 'Weight',
    'Account': 'ETF Ticker',
    'Date': 'Date',
    # ARK's header is lowercase. Unmapped, its rows were stamped with the scrape day, so files ARK had
    # abandoned after a fund rename (ARKF/ARKX 2026-01-02, ARKW 2026-10-06) passed as fresh for months.
    'date': 'Date',
    'Stock Ticker': 'Ticker',
    'Security Name': 'Name',
}

def log(message):
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    formatted_msg = f"[{timestamp}] {message}"
    print(formatted_msg)
    with open(LOG_FILE, "a") as f:
        f.write(formatted_msg + "\n")

def parse_option(name, ticker):
    # The leading \d? absorbs the exchange-prefixed OCC roots that Kurv,
    # Roundhill, REX, YieldMax and NicholasX publish — "2MU   260918C00950000",
    # "4NDX  260918C02250000". Without it the root class ([A-Z]+) rejects them
    # and the leg falls through as an untyped equity row. That misfiled RDTE's
    # single largest position (45.8% of the fund) and 44.9% of QDTE.
    occ_regex = r'^\d?([A-Z]+)\s*(\d{2})(\d{2})(\d{2})([CP])(\d{8})$'
    desc_regex = r'^\d?([A-Z]+)\s+(\d{2}/\d{2}/\d{4})\s+(\d+(?:\.\d+)?)\s+([CP])$'
    
    clean_ticker = str(ticker).strip() if ticker else ''
    clean_name = str(name).strip() if name else ''
    
    # Try OCC Pattern
    match = re.match(occ_regex, clean_ticker)
    if match:
        underlying, yy, mm, dd, type_char, strike_str = match.groups()
        strike = float(strike_str) / 1000.0
        expiry = f"20{yy}-{mm}-{dd}"
        return {
            'underlying': underlying,
            'strike': strike,
            'expiry': expiry,
            'type': 'Call' if type_char == 'C' else 'Put'
        }
    
    # Try Descriptive Pattern
    match = re.match(desc_regex, clean_name)
    if match:
        underlying, expiry_str, strike_str, type_char = match.groups()
        try:
            expiry = datetime.datetime.strptime(expiry_str, '%m/%d/%Y').strftime('%Y-%m-%d')
            return {
                'underlying': underlying,
                'strike': float(strike_str),
                'expiry': expiry,
                'type': 'Call' if type_char == 'C' else 'Put'
            }
        except: pass
        
    # Relaxed fallback
    fallback_match = re.match(r'^([A-Z]+)\s+(\d{2}/\d{2}/\d{4})\s+(\d+(?:\.\d+)?)\s+([CP])(?:all|ut)?$', clean_name, re.I)
    if fallback_match:
        underlying, expiry_str, strike_str, type_char = fallback_match.groups()
        try:
            expiry = datetime.datetime.strptime(expiry_str, '%m/%d/%Y').strftime('%Y-%m-%d')
            return {
                'underlying': underlying,
                'strike': float(strike_str),
                'expiry': expiry,
                'type': 'Call' if type_char.upper().startswith('C') else 'Put'
            }
        except: pass

    # REX "US"-style descriptive name: e.g. "CLSK US 06/12/26 C16", "TE US 06/12/26 P7.5".
    # REX intermittently serves this format instead of the OCC option ticker; when it
    # does, the ticker column is blank and these legs used to fall through as untyped
    # "OTHER" equity rows, silently dropping ULTI's whole options book for the day.
    # Format: {UNDERLYING} US {MM/DD/YY} {C|P}{STRIKE}  (2-digit year, type fused to strike)
    # The optional leading digit and trailing " FLX" cover Roundhill's FLEX index
    # options ("4NDX US 09/18/26 C2250 FLX"), which otherwise fall through here too.
    rex_match = re.match(
        r'^\d?([A-Z]+)\s+US\s+(\d{2}/\d{2}/\d{2})\s+([CP])(\d+(?:\.\d+)?)(?:\s+FLX)?$',
        clean_name,
    )
    if rex_match:
        underlying, expiry_str, type_char, strike_str = rex_match.groups()
        try:
            expiry = datetime.datetime.strptime(expiry_str, '%m/%d/%y').strftime('%Y-%m-%d')
            return {
                'underlying': underlying,
                'strike': float(strike_str),
                'expiry': expiry,
                'type': 'Call' if type_char == 'C' else 'Put'
            }
        except: pass

    return None

def get_underlying_prices(tickers):
    if not tickers: return {}
    log(f"Fetching current prices for {len(tickers)} underlyings via yfinance...")
    prices = {}
    ticker_list = list(tickers)
    chunk_size = 50

    for i in range(0, len(ticker_list), chunk_size):
        chunk = ticker_list[i:i + chunk_size]
        try:
            data = yf.download(chunk, period="1d", interval="1m", progress=False)
            if not data.empty and 'Close' in data:
                for t in chunk:
                    try:
                        # enrich_with_analytics() runs per fund, so a single-underlying
                        # fund (MSTY->MSTR, TSLY->TSLA, RDTE->RUT ...) sends a
                        # one-element chunk. yfinance returns MultiIndex columns even
                        # then, so data['Close'] is a DataFrame and .iloc[-1] yields a
                        # Series — pd.isna() on it raises "truth value of a Series is
                        # ambiguous", which the bare except below swallowed. That left
                        # Underlying_Price and Moneyness blank on every option row of
                        # 13 of the 25 option funds. .squeeze() collapses the
                        # single-column frame back to a Series so .iloc[-1] is scalar.
                        close = data['Close']
                        price = close.squeeze().iloc[-1] if len(chunk) == 1 else close[t].iloc[-1]
                        if not pd.isna(price):
                            prices[t] = float(price)
                    except Exception:
                        continue
        except Exception as e:
            log(f"Warning: yfinance fetch failed for chunk: {e}")

        if i + chunk_size < len(ticker_list):
            time.sleep(2)  # Rate limit between chunks

    return prices

def enrich_with_analytics(df):
    if df is None or df.empty: return df
    
    today = datetime.date.today()
    
    # 1. Parse Options
    option_data = []
    underlyings_to_fetch = set()
    
    for _, row in df.iterrows():
        opt = parse_option(row.get('Name'), row.get('Ticker'))
        if opt:
            option_data.append(opt)
            underlyings_to_fetch.add(opt['underlying'])
        else:
            option_data.append(None)
            
    # 2. Fetch prices
    underlying_prices = get_underlying_prices(underlyings_to_fetch)
    
    # 3. Compute Metrics
    df['Underlying_Ticker'] = [o['underlying'] if o else None for o in option_data]
    df['Option_Strike'] = [o['strike'] if o else None for o in option_data]
    df['Option_Expiry'] = [o['expiry'] if o else None for o in option_data]
    df['Option_Type'] = [o['type'] if o else None for o in option_data]
    
    df['Underlying_Price'] = df['Underlying_Ticker'].map(underlying_prices)
    
    dtes = []
    moneyness = []
    
    for idx, (i, row) in enumerate(df.iterrows()):
        opt = option_data[idx]
        if opt and opt['expiry']:
            try:
                expiry_dt = datetime.datetime.strptime(opt['expiry'], '%Y-%m-%d').date()
                dte = (expiry_dt - today).days
                dtes.append(dte)
                
                up = underlying_prices.get(opt['underlying'])
                if up and opt['strike']:
                    # Simple moneyness: Price / Strike for Calls, Strike / Price for Puts?
                    # Or just Price / Strike - 1? Let's do (Price - Strike) / Strike
                    m = (up - opt['strike']) / opt['strike'] if opt['type'] == 'Call' else (opt['strike'] - up) / opt['strike']
                    moneyness.append(m)
                else:
                    moneyness.append(None)
            except:
                dtes.append(None)
                moneyness.append(None)
        else:
            dtes.append(None)
            moneyness.append(None)
            
    df['DTE'] = dtes
    df['Moneyness'] = moneyness
    
    return df

_AVANTIS_FIELDS = ('name', 'ticker', 'securityType', 'cusip', 'isin', 'sedol', 'shareQuantity',
                   'baseMarketValue', 'weight', 'coupon', 'maturityDate', 'sector', 'country')
_AVANTIS_ROW_RE = re.compile(r'\{name:(?:"(?:[^"\\]|\\.)*"|[^"{}])*\}')
_AVANTIS_FIELD_RE = re.compile(r'(\w+):(?:"((?:[^"\\]|\\.)*)"|null)')


def parse_avantis_holdings(script_content: str) -> list[dict]:
    """The holdings rows in an Avantis page script, one dict per security.

    Read one `{...}` row at a time. The old single pattern ran over the end of a
    cash row (`securityType:null`, no quotes) and swallowed the security listed
    after it. Cash moves around the list, so a different stock vanished each day
    and came back the next: about 750 false sales and buys in the 90 days to
    2026-12-29. Cash rows themselves are left out, as before.
    """
    rows = []
    for m in _AVANTIS_ROW_RE.finditer(script_content):
        found = {k: v for k, v in _AVANTIS_FIELD_RE.findall(m.group(0))}
        if not found.get('securityType') and not found.get('ticker'):
            continue
        rows.append({k: found.get(k, '') for k in _AVANTIS_FIELDS})
    return rows


def get_holdings_avantis(fund_config):
    fund_id = fund_config['id']
    fund_ticker = fund_config['ticker']
    url = AVANTIS_BASE_URL_TEMPLATE.format(id=fund_id)
    log(f"Fetching data for {fund_ticker} from {url}...")
    headers = {'User-Agent': USER_AGENT}
    try:
        response = _http_get(url, headers=headers)
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        log(f"Error fetching URL for {fund_ticker} (after retries): {e}")
        return None

    html = response.text
    soup = BeautifulSoup(html, 'html.parser')
    script_content = None
    for script in soup.find_all('script'):
        if script.string and 'ticker:' in script.string and 'shareQuantity:' in script.string:
            script_content = script.string
            break
    
    if not script_content:
        log(f"Could not find script tag with holdings data for {fund_ticker}.")
        return None

    holdings_list = parse_avantis_holdings(script_content)

    if not holdings_list:
        log(f"No holdings extracted for {fund_ticker}.")
        return None
        
    return pd.DataFrame(holdings_list)

# ─── Source-file discovery & validation ─────────────────────────────
_HREF_LINK_RE = r'href=["\']([^"\'<>]*TidalFG_Holdings_{ticker}\.csv)["\']'
_UPLOAD_LINK_RE = r'https?://[^"\'\s<>]*/wp-content/uploads/(\d{{4}})/(\d{{2}})/TidalFG_Holdings_{ticker}(?:-(\d+))?\.csv'


def discover_upload_csv(page_html: str, ticker: str, page_url: str | None = None) -> str | None:
    """Newest `…/uploads/YYYY/MM/TidalFG_Holdings_{ticker}[-N].csv` linked from a
    fund page. Ordered by (year, month, version suffix) so a re-upload that
    WordPress renamed `-11` beats `-10`. None when the page links none."""
    pattern = re.compile(_UPLOAD_LINK_RE.format(ticker=re.escape(ticker)), re.IGNORECASE)
    best = None
    for m in pattern.finditer(page_html or ''):
        key = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
        if best is None or key > best[0]:
            best = (key, m.group(0))
    if best:
        return best[1]
    # 2026-11 redesign: static pages link the file by a RELATIVE href with no
    # scheme ("m9k.87d.mytemp.website/Tidaldata/TidalFG_Holdings_EGGQ.csv"),
    # which a browser resolves against the page URL. The old WordPress paths
    # 404, so EGGQ/EGGS/EGGY were carried forward from 2026-11-12 onwards.
    if page_url:
        href = re.search(_HREF_LINK_RE.format(ticker=re.escape(ticker)), page_html or '', re.IGNORECASE)
        if href:
            return urllib.parse.urljoin(page_url, href.group(1))
    return None


class NotACsvError(ValueError):
    """A 200 response whose body isn't the holdings CSV.

    YieldMax intermittently serves an HTML/challenge page with HTTP 200 (18
    weekdays between 2026-04-14 and 09-23). pandas then fails with
    'Expected 1 fields in line 5, saw 2' — the first line had no commas.
    Raising a named error keeps the log readable and lets the caller retry.
    """


def looks_like_holdings_csv(lines: list[str]) -> bool:
    """Header line has several comma-separated fields and a known column name."""
    if not lines:
        return False
    head = lines[0]
    if head.lstrip().startswith('<'):
        return False
    # Case-insensitive: ARK publishes a lowercase header ("date,fund,company,
    # ticker,...,weight (%)"), which a case-sensitive match rejected as
    # "not a holdings CSV" — all six ARK funds then carried forward silently.
    header_keywords = ['ticker', 'name', 'date', 'symbol', 'weight', 'quantity', 'account']
    head = head.lower()
    return head.count(',') >= 2 and any(kw in head for kw in header_keywords)


def clean_numeric_text(df):
    """Turn "$1,234.50" style text in the money/share columns into numbers.

    Neos publishes Price, NetAssets, SharesOutstanding and CreationUnits as
    formatted strings; the API reads them with float() and would see 0.
    """
    for col in ('Price', 'NetAssets', 'SharesOutstanding', 'CreationUnits'):
        if col in df.columns and not pd.api.types.is_numeric_dtype(df[col]):
            df[col] = pd.to_numeric(df[col].astype(str).str.replace(r'[$,]', '', regex=True), errors='coerce')
    return df


def get_holdings_csv(fund_config):
    url = fund_config['url']
    fund_ticker = fund_config['ticker']
    method = fund_config.get('method', 'get').lower()
    data = fund_config.get('data', None)
    headers = {'User-Agent': USER_AGENT}
    if fund_config.get('page'):
        try:
            page = _http_get(fund_config['page'], headers=headers)
            page.raise_for_status()
            found = discover_upload_csv(page.text, fund_ticker, fund_config['page'])
            if found:
                url = found
            else:
                log(f"No holdings upload linked from {fund_config['page']} — falling back to {url}")
        except Exception as e:
            log(f"Could not read {fund_config['page']} ({e}) — falling back to {url}")
    log(f"Fetching CSV data for {fund_ticker} from {url}...")
    try:
        if method == 'post':
            response = _http_post(url, headers=headers, data=data)
        else:
            response = _http_get(url, headers=headers)
        response.raise_for_status()
        content = response.content.decode('utf-8-sig')
        # Check for empty lines or weird formatting in some CSVs (like ULTY)
        # We strip surrounding whitespace and filter empty lines
        lines = [line.strip() for line in content.splitlines() if line.strip()]
        if not lines:
             return None
        if not looks_like_holdings_csv(lines):
            raise NotACsvError(
                f"response is not a holdings CSV (content-type "
                f"{response.headers.get('content-type', '?')!r}, first line {lines[0][:80]!r})")
             
        # Check if the first line looks like a header (contains common header keywords)
        header_keywords = ['Ticker', 'Name', 'Date', 'Symbol', 'Weight', 'Quantity', 'Account']
        has_header = any(kw in lines[0] for kw in header_keywords)
        
        if has_header:
            df = pd.read_csv(io.StringIO("\n".join(lines)))
        else:
            # If no header, we might have a problem unless we know the format.
            # However, most seem to have headers but might have empty first lines.
            df = pd.read_csv(io.StringIO("\n".join(lines)))
            
        return clean_numeric_text(df)
    except Exception as e:
        log(f"Error processing CSV for {fund_ticker}: {e}")
        return None

# Global cache so we only download the Roundhill bulk CSV once per run
_roundhill_bulk_df = None

def get_holdings_roundhill(fund_config):
    """Download Roundhill's bulk holdings CSV and filter to just the target fund.
    
    Roundhill publishes ALL fund holdings in one CSV at:
    https://www.roundhillinvestments.com/assets/data/FilepointRoundhill.40RU.RU_Holdings_MMDDYYYY.csv
    We download it once, cache in memory, and filter by the Account column.
    """
    global _roundhill_bulk_df
    fund_ticker = fund_config['ticker']
    
    if _roundhill_bulk_df is None:
        # Try today first, then yesterday (CSV may lag by a day)
        for days_back in range(7):
            dt = datetime.date.today() - datetime.timedelta(days=days_back)
            date_str = dt.strftime('%m%d%Y')
            url = f"https://www.roundhillinvestments.com/assets/data/FilepointRoundhill.40RU.RU_Holdings_{date_str}.csv"
            log(f"Fetching Roundhill bulk CSV for {fund_ticker} ({dt.isoformat()})...")
            headers = {'User-Agent': USER_AGENT}
            try:
                response = _http_get(url, headers=headers)
                if response.status_code == 200:
                    content = response.content.decode('utf-8-sig')
                    # Check for soft 404 (HTML instead of CSV)
                    if '<html' in content.lower() or '<title>' in content.lower() or '<body' in content.lower():
                        log(f"Roundhill CSV returned HTML (Soft 404) for {date_str}, trying previous day...")
                        continue

                    lines = [line.strip() for line in content.splitlines() if line.strip()]
                    if lines:
                        _roundhill_bulk_df = pd.read_csv(io.StringIO("\n".join(lines)), on_bad_lines='skip')
                        log(f"Roundhill bulk CSV loaded: {len(_roundhill_bulk_df)} total rows from {date_str}")
                        break
                else:
                    log(f"Roundhill CSV not found for {date_str} (HTTP {response.status_code}), trying previous day...")
            except Exception as e:
                log(f"Error fetching Roundhill bulk CSV: {e}")
                continue
        
        if _roundhill_bulk_df is None:
            log(f"FAILED to fetch Roundhill bulk CSV after 7 attempts")
            return None
    
    # Filter to just this fund's rows
    if 'Account' in _roundhill_bulk_df.columns:
        fund_df = _roundhill_bulk_df[_roundhill_bulk_df['Account'] == fund_ticker].copy()
    else:
        log(f"Roundhill CSV missing 'Account' column, cannot filter for {fund_ticker}")
        return None
    
    if fund_df.empty:
        log(f"No rows found for {fund_ticker} in Roundhill bulk CSV")
        return None
    
    log(f"Filtered {len(fund_df)} rows for {fund_ticker} from Roundhill bulk CSV")
    if fund_config.get('active_book'):
        fund_df = _prepare_roundhill_active_book(fund_df)
    return fund_df


# Foreign-currency cash sweeps Roundhill lists as if they were holdings
# ("KRW  SOUTH KOREA WON"). They pass the ticker-shape filter downstream and
# would surface as tickers, so they are dropped here.
_ROUNDHILL_FX_CASH = frozenset({'USD', 'CNY', 'KRW', 'TWD', 'JPY', 'HKD', 'EUR', 'GBP', 'CAD'})

# Exchange suffixes the shared Bloomberg-suffix strip in main() doesn't cover.
_ROUNDHILL_KRX_RE = re.compile(r'^(\d{6}) KS$')
_ROUNDHILL_EXCH_SUFFIX_RE = re.compile(r'^(\S+) (?:TT|C1|C2)$')

_SWAP_TAIL_RE = re.compile(r'[\s,.\-]*SWAP\b.*$', re.I)
_CORP_WORD_RE = re.compile(r'\b(?:INC|CORP|CORPORATION|CO|LTD|LIMITED|PLC|HOLDINGS|GROUP|NV|SA|SE|AG|COM)\b')


def _roundhill_local_ticker(ticker):
    """Map Roundhill's Bloomberg-style local tickers onto the repo convention.

    Korean codes become 'A000660' (what Avantis and Capital Group already
    publish, so SK hynix / Samsung line up across funds); Taiwan and China-A
    codes just lose the exchange suffix ('2344 TT' -> '2344'), as AVEM's do.
    Anything else is returned untouched for main()'s suffix strip.
    """
    t = str(ticker).strip()
    m = _ROUNDHILL_KRX_RE.match(t)
    if m:
        return 'A' + m.group(1)
    m = _ROUNDHILL_EXCH_SUFFIX_RE.match(t)
    return m.group(1) if m else t


def _swap_underlying_key(name):
    """'MICRON TECHNOLOGY, INC.-SWAP-GOL' and 'Micron Technology Inc' -> 'MICRON TECHNOLOGY'."""
    base = _SWAP_TAIL_RE.sub('', str(name))
    base = re.sub(r"[.,'\u2019]", '', base).upper()
    base = re.sub(r'[^A-Z0-9 ]', ' ', base)
    return ' '.join(_CORP_WORD_RE.sub(' ', base).split())


def _is_roundhill_swap(row):
    return ' TRS ' in str(row['StockTicker']) or 'SWAP' in str(row['SecurityName']).upper()


def _prepare_roundhill_active_book(df):
    """Turn a swap-heavy Roundhill active fund into one row per economic holding.

    Roundhill gets part of DRAM's exposure through total-return swaps and
    reports each as its own row under a CUSIP + 'TRS' identifier. The API
    (correctly) hides every ' TRS ' row as junk, which for DRAM would delete
    ~40% of the book and leave Micron — 25% of the fund — showing as its 0.4%
    direct line. Instead each swap is folded into the direct row for the same
    underlying (matched on the company name, ties going to the largest direct
    row). A swap with no direct row (CXMT is private and has no ticker) keeps
    its own row under a name-derived ticker.

    Shares, MarketValue and Weightings are summed, so downstream price
    (MV / shares) stays a USD figure and share deltas track total exposure.
    Only opted-in funds go through this: the same fold applied retroactively
    to the WeeklyPay funds would read as a phantom multi-hundred-percent buy.
    """
    df = df[~df['StockTicker'].astype(str).str.strip().isin(_ROUNDHILL_FX_CASH)].copy()
    df['StockTicker'] = df['StockTicker'].map(_roundhill_local_ticker)
    df['_swap'] = df.apply(_is_roundhill_swap, axis=1)
    df['_key'] = df['SecurityName'].map(_swap_underlying_key)
    df['_w'] = df['Weightings'].astype(str).str.rstrip('%').astype(float)

    direct = df[~df['_swap']]
    # Largest direct row per company wins the swap's exposure.
    canonical = (direct.sort_values('MarketValue', ascending=False)
                 .drop_duplicates('_key').set_index('_key')['StockTicker'])
    swaps = df['_swap']
    df.loc[swaps, 'StockTicker'] = df.loc[swaps, '_key'].map(canonical).fillna(
        df.loc[swaps, '_key'].str.replace(' ', '-').str[:10])
    df.loc[swaps, 'SecurityName'] = df.loc[swaps, 'SecurityName'].map(
        lambda n: _SWAP_TAIL_RE.sub('', str(n)).strip())

    # Direct rows first so the merged row keeps their name/price/CUSIP.
    df = df.sort_values('_swap', kind='stable')
    agg = {c: 'first' for c in df.columns if c not in ('Shares', 'MarketValue', '_w')}
    agg.update({'Shares': 'sum', 'MarketValue': 'sum', '_w': 'sum'})
    merged = df.groupby(['Account', 'StockTicker'], sort=False, as_index=False).agg(agg)
    merged['Weightings'] = merged['_w'].map(lambda w: f"{w:.2f}%")
    merged = merged.drop(columns=['_swap', '_key', '_w'])
    log(f"Roundhill active book: {len(df)} rows -> {len(merged)} after swap consolidation")
    return merged

def get_holdings_ishares(fund_config):
    url = fund_config['url']
    fund_ticker = fund_config['ticker']
    log(f"Fetching iShares CSV for {fund_ticker}...")
    headers = {'User-Agent': USER_AGENT}
    try:
        response = _http_get(url, headers=headers)
        response.raise_for_status()
        content = response.content.decode('utf-8-sig')
        
        # Skip metadata header (often starts with "Ticker,Name,..." or contains metadata before)
        # We find the line containing "Ticker" and "Name"
        lines = content.splitlines()
        header_idx = 0
        for i, line in enumerate(lines[:20]): # Check first 20 lines
            if "Ticker" in line and "Name" in line:
                header_idx = i
                break
        
        df = pd.read_csv(io.StringIO("\n".join(lines[header_idx:])))
        return df
    except Exception as e:
        log(f"Error processing iShares for {fund_ticker}: {e}")
        return None

def get_holdings_corgi(fund_config):
    """Fetch holdings from Corgi Funds JSON API.

    Corgi Funds exposes all portfolio data via a public AWS API Gateway:
    GET {CORGI_API_URL}?account={TICKER}&limit=1000
    Returns JSON with 'data' list containing stock_ticker, security_name,
    cusip, shares, market_value, weightings, account fields.
    """
    fund_ticker = fund_config['ticker']
    url = f"{CORGI_API_URL}?account={fund_ticker}&limit=1000"
    log(f"Fetching Corgi JSON API for {fund_ticker} from {url}...")
    headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
    try:
        response = _http_get(url, headers=headers)
        response.raise_for_status()
        json_data = response.json()
        data = json_data.get('data', [])
        if not data:
            log(f"No holdings data returned for {fund_ticker}")
            return None
        df = pd.DataFrame(data)
        # Rename API fields to standard normalized columns
        df = df.rename(columns={
            'stock_ticker':  'Ticker',
            'security_name': 'Name',
            'cusip':         'CUSIP',
            'shares':        'Share Quantity',
            'market_value':  'Market Value',
            'weightings':    'Weight',
            'account':       'ETF Ticker',
        })
        # The Corgi API returns the full historical time-series (one row per
        # ticker per day) rather than a single latest-snapshot. Without this
        # dedup, every (fund, ticker) combination appears N times in the daily
        # CSV — breaking cross-fund lookups like /api/v1/ticker/GOOGL. Keep
        # only the row with the most-recent holding_date per (fund, ticker).
        if 'holding_date' in df.columns and not df.empty:
            before = len(df)
            df = (df
                  .sort_values('holding_date', ascending=False)
                  .drop_duplicates(subset=['ETF Ticker', 'Ticker'], keep='first')
                  .reset_index(drop=True))
            if before != len(df):
                log(f"Corgi dedup: {before} → {len(df)} rows for {fund_ticker} "
                    f"(removed {before - len(df)} historical duplicates)")
        log(f"Corgi API returned {len(df)} holdings for {fund_ticker}")
        return df
    except Exception as e:
        log(f"Error fetching Corgi API for {fund_ticker}: {e}")
        return None


def get_holdings_sprott(fund_config):
    """Scrape holdings from a Sprott ETF page.

    Sprott embeds the full holdings CSV inline as a data:application/csv URI
    in the 'Download All Holdings' link. We fetch the page, extract the URI,
    URL-decode it, and parse the resulting CSV.
    Columns: Security, Market Value, Symbol, SEDOL, Quantity, Weight
    """
    url = fund_config['url']
    fund_ticker = fund_config['ticker']
    log(f"Fetching Sprott holdings page for {fund_ticker} from {url}...")
    headers = {'User-Agent': USER_AGENT}
    try:
        response = _http_get(url, headers=headers)
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        log(f"Error fetching Sprott page for {fund_ticker} (after retries): {e}")
        return None

    html = response.text
    # Find the data:application/csv URI embedded in the page
    import urllib.parse
    csv_match = re.search(r'data:application/csv;charset=utf-8,([^"]+)', html)
    if not csv_match:
        log(f"Could not find inline CSV data for {fund_ticker} on Sprott page")
        return None

    csv_text = urllib.parse.unquote(csv_match.group(1))
    # The CSV uses \r\n line endings from the data URI
    lines = [line.strip() for line in csv_text.splitlines() if line.strip()]
    if not lines:
        log(f"Empty CSV data for {fund_ticker}")
        return None

    df = pd.read_csv(io.StringIO("\n".join(lines)))
    # Rename Sprott columns to our standard names
    df = df.rename(columns={
        'Security': 'Name',
        'Symbol': 'Ticker',
        'Market Value': 'Market Value',
        'Quantity': 'Share Quantity',
        'Weight': 'Weight',
        'SEDOL': 'SEDOL',
    })
    log(f"Sprott page returned {len(df)} holdings for {fund_ticker}")
    return df


def get_holdings_firsttrust(fund_config):
    """Scrape holdings from a First Trust ETF's holdings page.

    ftportfolios.com renders the full holdings grid server-side in the initial
    HTML as <table class="fundSilverGrid"> — despite an "Export to Excel" link
    that triggers an ASP.NET __doPostBack, no postback simulation is needed.
    Column header text varies slightly by fund (FTLS says "Market Value /
    Notional Value" instead of plain "Market Value") so columns are matched
    by position, not exact header text — EXCEPT the column count itself
    varies too: MMSC's table has no Classification/Sector column at all
    (6 columns: Name, Identifier, CUSIP, Shares, Market Value, Weighting),
    while every other fund confirmed here has 7 (Classification inserted
    before Shares). The header row's cell count is read per-page to pick the
    right layout instead of assuming a fixed 7 columns.

    Two First Trust-specific quirks are normalized here, before returning,
    so clean_data() (which only strips $/,/% and doesn't understand
    accounting-parens negatives) sees plain values:
      - Short positions (confirmed on FTLS, the long/short fund) use TWO
        different negative formats in the same row: Share Quantity has a
        leading minus ("-91,855") while Market Value uses accounting parens
        ("($626,451.10)"). The parens form is converted to a plain negative
        sign here — left alone, clean_data()'s to_numeric(errors='coerce')
        would silently turn it into 0 instead of a negative number.
      - Cash rows (Identifier like "$USD"/"$CAD") and futures/derivative rows
        (blank CUSIP, non-cash) are dropped — same convention as other
        providers' non-equity row filtering elsewhere in this pipeline.
    """
    ticker = fund_config['ticker']
    url = f"https://www.ftportfolios.com/Retail/Etf/EtfHoldings.aspx?Ticker={ticker}"
    log(f"Fetching First Trust holdings page for {ticker} from {url}...")
    headers = {'User-Agent': USER_AGENT}
    try:
        response = _http_get(url, headers=headers)
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        log(f"Error fetching First Trust page for {ticker} (after retries): {e}")
        return None

    try:
        html = response.text
        soup = BeautifulSoup(html, 'html.parser')
        table = soup.find('table', class_='fundSilverGrid')
        if table is None:
            log(f"Could not find holdings table for {ticker} on First Trust page")
            return None

        rows = table.find_all('tr')
        if len(rows) < 2:
            log(f"First Trust holdings table for {ticker} has no data rows")
            return None

        # Determine layout from the header row's column count. Most funds
        # have 7 columns (Classification present); MMSC has 6 (no
        # Classification/Sector column at all).
        header_cell_count = len(rows[0].find_all('td'))
        has_classification = header_cell_count >= 7
        min_cols = 7 if has_classification else 6
        if header_cell_count not in (6, 7):
            log(f"Unexpected First Trust column count ({header_cell_count}) for {ticker}; "
                f"expected 6 or 7 — attempting best-effort parse anyway")

        records = []
        for tr in rows[1:]:  # skip header row
            cells = [td.get_text(strip=True) for td in tr.find_all('td')]
            if len(cells) < min_cols:
                continue
            if has_classification:
                name, identifier, cusip, classification, shares, market_value, weight = cells[:7]
            else:
                name, identifier, cusip, shares, market_value, weight = cells[:6]
                classification = ''

            # Cash rows: Identifier is "$USD"/"$CAD" — drop.
            if identifier.startswith('$'):
                continue
            # Futures/derivative rows: blank CUSIP and not a cash row — drop.
            if not cusip.strip():
                continue

            # "($X)" accounting-parens negative -> plain "-X" so clean_data()'s
            # numeric cleanup (strip $/,/%, then to_numeric) reads it correctly
            # instead of coercing it to 0.
            market_value = market_value.strip()
            if market_value.startswith('(') and market_value.endswith(')'):
                market_value = '-' + market_value[1:-1]

            records.append({
                'Name': name,
                'Ticker': identifier,
                'CUSIP': cusip,
                'Sector': classification,
                'Share Quantity': shares,
                'Market Value': market_value,
                'Weight': weight,
            })

        if not records:
            log(f"No holdings rows extracted for {ticker} after filtering cash/futures")
            return None

        df = pd.DataFrame(records)
        log(f"First Trust page returned {len(df)} holdings for {ticker}")
        return df
    except Exception as e:
        log(f"Error parsing First Trust page for {ticker}: {e}")
        return None


def _firestore_unwrap(value):
    """Convert a Firestore REST 'typed value' into a plain Python scalar/container.

    Firestore's REST API wraps every field in a type tag, e.g.
    {"stringValue": "..."} / {"integerValue": "10"} / {"doubleValue": 1.37} /
    {"arrayValue": {"values": [...]}} / {"mapValue": {"fields": {...}}}. This
    peels those wrappers off recursively so the holdings array becomes a list of
    plain dicts we can hand straight to pandas.
    """
    if not isinstance(value, dict):
        return value
    if 'stringValue' in value:  return value['stringValue']
    if 'integerValue' in value: return int(value['integerValue'])
    if 'doubleValue' in value:  return value['doubleValue']
    if 'booleanValue' in value: return value['booleanValue']
    if 'timestampValue' in value: return value['timestampValue']
    if 'nullValue' in value:    return None
    if 'mapValue' in value:
        return {k: _firestore_unwrap(v)
                for k, v in value['mapValue'].get('fields', {}).items()}
    if 'arrayValue' in value:
        return [_firestore_unwrap(v)
                for v in value['arrayValue'].get('values', [])]
    # Unknown wrapper (geoPoint, bytes, reference…): return the inner value as-is
    return next(iter(value.values()), None)


def get_holdings_amplify(fund_config):
    """Fetch holdings from Amplify ETFs' public Google Firestore data feed.

    Amplify's holdings pages render client-side from a public Firestore project
    (amplify-etfs-data-feed). Each fund stores one document per trading day at
    funds/{TICKER}/holdings/{YYYY-MM-DD}, whose `holdings` field is an array of
    position maps: StockTicker, SecurityName, CUSIP, Shares, MarketValue,
    Weightings ("1.37%"), Price, holding_type, money_market_flag.

    We hit the Firestore REST API directly, mirroring the browser: list the
    holdings subcollection ordered by document id descending to find the latest
    as-of date, then GET that document and flatten its holdings array. The
    StockTicker column carries Bloomberg-style exchange suffixes (e.g. "3350 JP")
    which the main() normalizer already strips.
    """
    fund_ticker = fund_config['ticker']
    headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}

    # 1. Find the latest as-of document id (YYYY-MM-DD) for this fund.
    list_params = urllib.parse.urlencode({
        'key': AMPLIFY_FIRESTORE_KEY,
        'orderBy': '__name__ desc',
        'pageSize': 1,
        'mask.fieldPaths': 'asOfDate',
    }, quote_via=urllib.parse.quote)
    list_url = f"{AMPLIFY_FIRESTORE_BASE}/funds/{fund_ticker}/holdings?{list_params}"
    log(f"Fetching Amplify Firestore holdings index for {fund_ticker}...")
    try:
        resp = _http_get(list_url, headers=headers)
        resp.raise_for_status()
        docs = resp.json().get('documents', [])
    except Exception as e:
        log(f"Error listing Amplify holdings for {fund_ticker}: {e}")
        return None
    if not docs:
        log(f"No Amplify holdings documents found for {fund_ticker}")
        return None
    as_of_id = docs[0]['name'].split('/')[-1]

    # 2. Fetch the latest holdings document and flatten it.
    doc_url = (f"{AMPLIFY_FIRESTORE_BASE}/funds/{fund_ticker}/holdings/{as_of_id}"
               f"?key={AMPLIFY_FIRESTORE_KEY}")
    log(f"Fetching Amplify holdings for {fund_ticker} as of {as_of_id}...")
    try:
        resp = _http_get(doc_url, headers=headers)
        resp.raise_for_status()
        fields = resp.json().get('fields', {})
    except Exception as e:
        log(f"Error fetching Amplify holdings doc for {fund_ticker}: {e}")
        return None

    holdings = _firestore_unwrap(fields.get('holdings', {})) or []
    if not holdings:
        log(f"No holdings rows in Amplify document for {fund_ticker}")
        return None

    df = pd.DataFrame(holdings)
    log(f"Amplify Firestore returned {len(df)} holdings for {fund_ticker} (as of {as_of_id})")
    return df


def get_holdings_capitalgroup(fund_config):
    """Fetch holdings from Capital Group's public daily-holdings XLSX endpoint.

    Capital Group's holdings page renders client-side (Next.js, no data in the
    initial HTML — confirmed via curl and by inspecting the shipped JS bundles),
    but the "Download" button behind it calls a plain, unauthenticated REST
    endpoint that hands back an XLSX workbook directly:

        GET {CAPITALGROUP_API_URL}/{TICKER}/download/daily-holdings?audience=individual

    The workbook has two sheets: 'Disclosure' (boilerplate) and 'Daily Fund
    Holdings' (the data). The holdings sheet has no fixed header row — row 0
    carries fund name / as-of-date metadata, then a blank row, then the real
    header — so we scan for the row containing 'Security Name' and 'Ticker'
    rather than hardcoding an offset. Columns: Security Name, Ticker, Asset
    Type, Shares or Principal Amount, Market Value, Percent of Net Assets,
    CUSIP, ISIN, SEDOL 1, Notional Value. Cash/other lines (e.g. 'NET OTHER
    ASSETS', 'US DOLLAR') have no Ticker; main()'s generic OTHER/CASH fallback
    handles those like it does for every other provider.
    """
    fund_ticker = fund_config['ticker']
    url = f"{CAPITALGROUP_API_URL}/{fund_ticker}/download/daily-holdings?audience=individual"
    log(f"Fetching Capital Group daily holdings XLSX for {fund_ticker} from {url}...")
    headers = {'User-Agent': USER_AGENT}
    try:
        response = _http_get(url, headers=headers)
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        log(f"Error fetching Capital Group XLSX for {fund_ticker} (after retries): {e}")
        return None

    try:
        raw = pd.read_excel(io.BytesIO(response.content), sheet_name='Daily Fund Holdings', header=None)
    except Exception as e:
        log(f"Error parsing Capital Group XLSX for {fund_ticker}: {e}")
        return None

    header_row_idx = None
    for i in range(min(10, len(raw))):
        row_vals = raw.iloc[i].astype(str).tolist()
        if 'Security Name' in row_vals and 'Ticker' in row_vals:
            header_row_idx = i
            break
    if header_row_idx is None:
        log(f"Could not find header row in Capital Group XLSX for {fund_ticker}")
        return None

    df = raw.iloc[header_row_idx + 1:].copy()
    df.columns = raw.iloc[header_row_idx]
    df = df.dropna(how='all')

    df = df.rename(columns={
        'Security Name': 'Name',
        'Asset Type': 'Security Type',
        'Shares or Principal Amount': 'Share Quantity',
        'Percent of Net Assets': 'Weight',
        'SEDOL 1': 'SEDOL',
    })

    log(f"Capital Group XLSX returned {len(df)} holdings for {fund_ticker}")
    return df


_EXCH_CODE_RE = re.compile(r'\s+[A-Z]{2}$')
VANECK_XLSX_URL = "https://www.vaneck.com/us/en/investments/{slug}/downloads/holdings/"
VANECK_SLUGS = {'WARP': 'space-etf-warp'}


@_RETRY
def _vaneck_get(url, headers):
    """Session GET (cookie jar follows VanEck's set-cookie redirect) with the shared retry."""
    with requests.Session() as sess:
        return sess.get(url, headers=headers, timeout=30)


def get_holdings_vaneck(fund_config):
    """VanEck's daily holdings XLSX.

    The first hit on the download URL 302s to the homepage while setting session
    cookies; a requests.Session keeps them and follows the redirect back, so one
    Session GET lands on the workbook (a cookieless curl never does). The sheet has a title row ("Daily Holdings (%)  11/03/2026"), a blank row, then
    the header (Number, Ticker, Holding Name, Identifier (FIGI), Shares, Asset
    Class, Market Value (US$), Notional Value, % of Net Assets), the rows, and a
    disclaimer. Only 'Stock' rows are kept: cash balances and the 'Other/Cash'
    plug have no ticker and would otherwise ride along as phantom positions.
    Foreign lines carry a Bloomberg exchange code ("SESG FP", "9412 JP"); it is
    stripped so they match the convention used for the other global funds.
    """
    fund_ticker = fund_config['ticker']
    slug = VANECK_SLUGS[fund_ticker]
    headers = {'User-Agent': USER_AGENT}
    log(f"Fetching VanEck holdings XLSX for {fund_ticker}...")
    try:
        response = _vaneck_get(VANECK_XLSX_URL.format(slug=slug), headers)
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        log(f"Error fetching VanEck XLSX for {fund_ticker}: {e}")
        return None
    if not response.content.startswith(b'PK'):  # an HTML redirect page, not a workbook
        log(f"VanEck {fund_ticker}: response is not an XLSX (cookie handshake failed?)")
        return None

    try:
        raw = pd.read_excel(io.BytesIO(response.content), header=None)
    except Exception as e:
        log(f"Error parsing VanEck XLSX for {fund_ticker}: {e}")
        return None

    header_idx = next((i for i in range(min(10, len(raw)))
                       if 'Holding Name' in raw.iloc[i].astype(str).tolist()), None)
    if header_idx is None:
        log(f"VanEck {fund_ticker}: header row not found")
        return None
    as_of = re.search(r'(\d{1,2}/\d{1,2}/\d{4})', str(raw.iloc[0, 0]))

    df = raw.iloc[header_idx + 1:].copy()
    df.columns = [str(c).strip() for c in raw.iloc[header_idx]]
    df = df[df['Asset Class'].astype(str).str.strip() == 'Stock']
    df = df.rename(columns={'Holding Name': 'Name', 'Identifier (FIGI)': 'FIGI',
                            'Market Value (US$)': 'Market Value', '% of Net Assets': 'Weight'})
    df['Ticker'] = df['Ticker'].astype(str).str.strip().str.replace(_EXCH_CODE_RE, '', regex=True)
    df['Date'] = as_of.group(1) if as_of else datetime.date.today().strftime('%m/%d/%Y')
    df = df.drop(columns=['Number', 'Notional Value', 'Asset Class'], errors='ignore')
    log(f"VanEck XLSX returned {len(df)} holdings for {fund_ticker}")
    return df


SSGA_XLSX_URL = ("https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/"
                 "etfs/us/holdings-daily-us-en-{ticker}.xlsx")
_OCC_TICKER_RE = re.compile(r'^[A-Z]+\d{6}[CP]\d{8}$')


def get_holdings_ssga(fund_config):
    """State Street's daily holdings XLSX.

    Four title rows (the third reads "As of 24-Dec-2026"), a header row (Name,
    Ticker, Identifier, SEDOL, Weight, Market Value, Notional Value, Sector,
    Shares Held, Local Currency, Number of Contracts), the rows, a blank row,
    then a disclaimer. Cash, currency and money-market lines carry '-' for a
    ticker and are dropped, like the other XLSX funds.

    Options arrive as unpadded OCC symbols with "Shares Held" counted in
    underlying shares (contracts x 100, negative when written). Every other
    provider reports contracts, so the count is divided back down: left alone,
    one written call would read as 100. "Number of Contracts" says the same but
    is missing from SPIN's sheet, so it is not relied on.
    """
    fund_ticker = fund_config['ticker']
    log(f"Fetching State Street holdings XLSX for {fund_ticker}...")
    try:
        response = _http_get(SSGA_XLSX_URL.format(ticker=fund_ticker.lower()), headers={'User-Agent': USER_AGENT})
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        log(f"Error fetching State Street XLSX for {fund_ticker}: {e}")
        return None
    if not response.content.startswith(b'PK'):
        log(f"State Street {fund_ticker}: response is not an XLSX")
        return None
    try:
        raw = pd.read_excel(io.BytesIO(response.content), header=None)
    except Exception as e:
        log(f"Error parsing State Street XLSX for {fund_ticker}: {e}")
        return None

    header_idx = next((i for i in range(min(12, len(raw)))
                       if {'Name', 'Ticker', 'Shares Held'} <= set(raw.iloc[i].astype(str))), None)
    if header_idx is None:
        log(f"State Street {fund_ticker}: header row not found")
        return None
    # The file's own date is what makes a stale file detectable downstream. Never
    # stand today's date in for it: that would publish an old book as fresh.
    title = ' '.join(str(v) for v in raw.iloc[:header_idx].to_numpy().ravel())
    as_of = re.search(r'As of (\d{1,2}-[A-Za-z]{3}-\d{4})', title)
    if as_of is None:
        log(f"State Street {fund_ticker}: no 'As of' date in the file")
        return None

    df = raw.iloc[header_idx + 1:].copy()
    df.columns = [str(c).strip() for c in raw.iloc[header_idx]]
    df = df[df['Ticker'].notna()]
    df['Ticker'] = df['Ticker'].astype(str).str.strip()
    df = df[~df['Ticker'].isin(['', '-', 'nan'])]
    if df.empty:
        log(f"State Street {fund_ticker}: no holdings rows")
        return None

    df['Shares Held'] = pd.to_numeric(df['Shares Held'], errors='coerce')
    is_option = df['Ticker'].str.match(_OCC_TICKER_RE)
    df.loc[is_option, 'Shares Held'] = df.loc[is_option, 'Shares Held'] / 100
    df['Date'] = datetime.datetime.strptime(as_of.group(1), '%d-%b-%Y').strftime('%m/%d/%Y')
    df = df.rename(columns={'Shares Held': 'Share Quantity', 'Identifier': 'CUSIP'})
    df = df[['Name', 'Ticker', 'CUSIP', 'SEDOL', 'Share Quantity', 'Market Value', 'Weight', 'Date']]
    log(f"State Street XLSX returned {len(df)} holdings for {fund_ticker}")
    return df


NAVSTAR_API_URL = "https://jdkfnvgkfwotjlyovbrk.supabase.co/functions/v1/fund-public-api"
_TUTTLE_RECV_RE = re.compile(r'^RECV \S+ TRS (\S+) EQ$')


def get_holdings_tuttle(fund_config):
    """Tuttle Capital holdings via the Navstar fund-public-api.

    Tuttle has no file download; fotoetf.com renders its table client-side from
    this public Supabase function (`?ticker=FOTO&view=all`), so we read the same
    JSON. FOTO is ~94% cash with most of its stock exposure held through
    total-return swaps, which the feed lists as separate rows:

      - direct stock rows carry `security_ticker` ("LITE", "POET US")
      - "RECV FOTO TRS LITE EQ" is the long equity leg: real exposure, folded
        into the direct row for that ticker (shares and market value summed)
      - "PAYB FOTO TRS LITE EQ" is the financing leg: a negative notional, not a
        position. Dropped; left in, its sign corrupts clean_data's weight recompute.
      - "CASH AND CASH EQUIVALENTS" is dropped.

    Same idea as Roundhill's DRAM fold. A RECV leg with no direct row keeps its
    own row under the ticker parsed from its name.
    """
    fund_ticker = fund_config['ticker']
    log(f"Fetching Tuttle/Navstar holdings JSON for {fund_ticker}...")
    try:
        response = _http_get(f"{NAVSTAR_API_URL}?ticker={fund_ticker}&view=all", headers={'User-Agent': USER_AGENT})
        response.raise_for_status()
        rows = response.json().get('holdings') or []
    except (requests.exceptions.RequestException, ValueError) as e:
        log(f"Error fetching Tuttle holdings for {fund_ticker}: {e}")
        return None
    if not rows:
        log(f"Tuttle {fund_ticker}: feed returned no holdings")
        return None

    book = {}  # ticker -> row dict, direct rows first so they keep name/price
    order = sorted(rows, key=lambda r: bool(_TUTTLE_RECV_RE.match(str(r.get('security_name') or ''))))
    for r in order:
        name = str(r.get('security_name') or '').strip()
        m = _TUTTLE_RECV_RE.match(name)
        raw_t = (r.get('security_ticker') or (m.group(1) if m else '') or '').strip()
        if not raw_t:
            continue  # cash and PAYB financing legs
        t = _EXCH_CODE_RE.sub('', raw_t)
        qty, mv, wt = (float(r.get(k) or 0) for k in ('quantity', 'market_value', 'weight'))
        if t in book:
            book[t]['Share Quantity'] += qty
            book[t]['Market Value'] += mv
            book[t]['Weight'] += wt
        else:
            book[t] = {'Ticker': t, 'Name': name if not m else t, 'Share Quantity': qty,
                       'Market Value': mv, 'Weight': wt, 'Date': r.get('as_of_date')}
    df = pd.DataFrame(list(book.values()))
    log(f"Tuttle feed: {len(rows)} rows -> {len(df)} after swap fold for {fund_ticker}")
    return df if not df.empty else None


def normalize_columns(df):
    if df is None or df.empty: return df
    df = df.rename(columns=COLUMN_MAPPING)
    # Handle duplicate columns by taking the first one (e.g. if 'ticker' and 'Ticker' both existed)
    df = df.loc[:, ~df.columns.duplicated()]
    return df

def clean_data(df):
    if df is None or df.empty: return df
    
    # Strip column names to avoid trailing spaces causing issues
    df.columns = df.columns.str.strip()
    
    for col in ['Weight', 'Market Value', 'Share Quantity']:
        if col in df.columns:
            # Unconditionally cast to string to strip formatting characters (handles both object and string dtypes)
            df[col] = df[col].astype(str)\
                .str.replace('%', '', regex=False)\
                .str.replace('$', '', regex=False)\
                .str.replace(',', '', regex=False)
            df[col] = pd.to_numeric(df[col], errors='coerce').fillna(0)
            
    # Recalculate Weight with high precision if Market Value is available
    if 'Market Value' in df.columns and df['Market Value'].sum() > 0:
        df['Weight'] = (df['Market Value'] / df['Market Value'].sum()) * 100
            
    # Standardize Date to YYYY-MM-DD
    if 'Date' in df.columns:
        try:
            # Try parsing various formats
            df['Date'] = pd.to_datetime(df['Date']).dt.strftime('%Y-%m-%d')
        except Exception as e:
            log(f"Warning: Could not standardize date format: {e}")
            
    return df

def save_to_db(df):
    if df is None or df.empty: return
    conn = sqlite3.connect(DB_PATH)
    # Map DataFrame columns to SQL column names (Share Quantity -> Share_Quantity etc)
    df_db = df.copy()
    df_db.columns = [c.replace(' ', '_') for c in df_db.columns]
    
    # Only keep columns that exist in the DB schema
    valid_cols = [
        'Date', 'ETF_Ticker', 'Name', 'Ticker', 'Weight', 
        'Share_Quantity', 'Market_Value', 'Security_Type', 
        'CUSIP', 'ISIN', 'SEDOL', 'Sector', 'Country',
        'Underlying_Ticker', 'Option_Strike', 'Option_Expiry',
        'Option_Type', 'DTE', 'Underlying_Price', 'Moneyness'
    ]
    df_db = df_db[[c for c in valid_cols if c in df_db.columns]]
    
    # Drop duplicates to prevent IntegrityError
    before_count = len(df_db)
    df_db = df_db.drop_duplicates(subset=['Date', 'ETF_Ticker', 'Ticker'])
    after_count = len(df_db)
    if before_count != after_count:
        log(f"Dropped {before_count - after_count} duplicate rows from insertion.")

    try:
        # 1. Save to temporary table first to handle conflicts gracefully
        df_db.to_sql('TempHoldings', conn, if_exists='replace', index=False)
        
        # 2. Use SQL to Insert or Replace into the main Holdings table
        # This ensures that if we rerun the scraper, it updates existing records instead of failing
        cols_str = ", ".join(df_db.columns)
        placeholders = ", ".join(["?" for _ in df_db.columns])
        
        insert_query = f"INSERT OR REPLACE INTO Holdings ({cols_str}) SELECT {cols_str} FROM TempHoldings"
        conn.execute(insert_query)
        
        # 3. Drop temp table
        conn.execute("DROP TABLE TempHoldings")
        
        conn.commit()
        log(f"Successfully saved {len(df_db)} records to SQLite (idempotent).")
    except Exception as e:
        log(f"Error saving to DB: {e}")
    finally:
        conn.close()

def generate_changes_sql(today):
    conn = sqlite3.connect(DB_PATH)
    
    # Find most recent date before today
    prev_date_row = conn.execute("SELECT MAX(Date) FROM Holdings WHERE Date < ?", (today,)).fetchone()
    prev_date = prev_date_row[0] if prev_date_row else None
    
    if not prev_date:
        log("No previous data found in DB for change tracking.")
        conn.close()
        return

    log(f"Comparing current data with {prev_date} via SQL...")
    
    # Clear existing changes for today if any (idempotency)
    conn.execute("DELETE FROM DailyChanges WHERE Date = ?", (today,))
    
    # Use parameterized queries — no f-string interpolation of dates into SQL
    query = """
    INSERT INTO DailyChanges (Date, ETF_Ticker, Ticker, Name, Prev_Quantity, New_Quantity, Qty_Delta, Weight_Delta)
    SELECT * FROM (
        -- Current holdings LEFT JOIN previous: catches NEW and CHANGED
        SELECT 
            ? as Date,
            curr.ETF_Ticker,
            curr.Ticker,
            curr.Name,
            COALESCE(prev.Share_Quantity, 0) as Prev_Quantity,
            curr.Share_Quantity as New_Quantity,
            curr.Share_Quantity - COALESCE(prev.Share_Quantity, 0) as Qty_Delta,
            curr.Weight - COALESCE(prev.Weight, 0) as Weight_Delta
        FROM 
            (SELECT * FROM Holdings WHERE Date = ?) curr
        LEFT JOIN 
            (SELECT * FROM Holdings WHERE Date = ?) prev
        ON curr.ETF_Ticker = prev.ETF_Ticker AND curr.Ticker = prev.Ticker
        WHERE ABS(curr.Share_Quantity - COALESCE(prev.Share_Quantity, 0)) > 0 
           OR ABS(curr.Weight - COALESCE(prev.Weight, 0)) > 0.0001

        UNION ALL

        -- Previous holdings LEFT JOIN current (where current is NULL): catches REMOVED
        SELECT 
            ? as Date,
            prev.ETF_Ticker,
            prev.Ticker,
            prev.Name,
            prev.Share_Quantity as Prev_Quantity,
            0 as New_Quantity,
            -prev.Share_Quantity as Qty_Delta,
            -prev.Weight as Weight_Delta
        FROM 
            (SELECT * FROM Holdings WHERE Date = ?) prev
        LEFT JOIN 
            (SELECT * FROM Holdings WHERE Date = ?) curr
        ON prev.ETF_Ticker = curr.ETF_Ticker AND prev.Ticker = curr.Ticker
        WHERE curr.Ticker IS NULL
    )
    """
    
    try:
        conn.execute(query, (today, today, prev_date, today, prev_date, today))
        conn.commit()
        count = conn.execute("SELECT COUNT(*) FROM DailyChanges WHERE Date = ?", (today,)).fetchone()[0]
        log(f"Generated {count} changes in DB for {today}.")
    except Exception as e:
        log(f"Error generating changes via SQL: {e}")
        
    conn.close()

def cleanup_old_records():
    log("Running data retention sweep...")
    conn = sqlite3.connect(DB_PATH)
    try:
        # Keep raw holdings for 30 days
        expiry_date = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM Holdings WHERE Date < ?", (expiry_date,))
        deleted_holdings = cursor.rowcount
        
        # Keep changes for 365 days
        expiry_changes = (datetime.date.today() - datetime.timedelta(days=365)).isoformat()
        cursor.execute("DELETE FROM DailyChanges WHERE Date < ?", (expiry_changes,))
        deleted_changes = cursor.rowcount
        
        log(f"Cleaned up {deleted_holdings} old holdings and {deleted_changes} old changes.")
        conn.commit()
    except Exception as e:
        log(f"Error during cleanup: {e}")
    finally:
        conn.close()
    
    # Run VACUUM in a separate non-transaction connection
    try:
        conn_vac = sqlite3.connect(DB_PATH)
        conn_vac.execute("VACUUM")
        conn_vac.close()
    except Exception as vacuum_e:
        log(f"Vacuum warning: {vacuum_e}")

# Retry passes for funds that failed on the first sweep (seconds before each
# pass). Retried at the END of the run, not in place, so a whole-issuer outage
# (14 YieldMax funds) costs ~2 minutes rather than ~20. Override with
# SCRAPE_RETRY_DELAYS="" to disable, e.g. in tests.
FUND_RETRY_DELAYS = [int(x) for x in os.environ.get('SCRAPE_RETRY_DELAYS', '30,90').split(',') if x.strip()]

HISTORY_DIR = os.path.join(SCRIPT_DIR, "etf-dashboard", "public", "data", "history")
SCRAPE_STATUS_JSON = os.path.join(SCRIPT_DIR, "etf-dashboard", "public", "data", "scrape_status.json")

_FLEX_ROOT_RE = re.compile(r'^\d[A-Z]')


def is_flex_option(ticker, name, strike) -> bool:
    """FLEX (customised, OTC-cleared) option — not a listed contract.

    OCC gives FLEX series a root with a leading digit ('2AMAT 261218C00440000').
    That is the primary test: it also catches FLEX legs struck at ordinary
    prices (KQQQ, KYLD). A strike off the $0.25 listing grid (490.01, 95.01) is
    a secondary test in case an issuer ever drops the prefix. On 2026-09-25,
    52 of 615 option rows were FLEX; all 33 off-grid strikes had the prefix.
    """
    for s in (ticker, name):
        if isinstance(s, str) and _FLEX_ROOT_RE.match(s.strip()):
            return True
    try:
        cents = round(float(strike) * 100)
    except (TypeError, ValueError):
        return False
    return cents % 25 != 0


def add_quality_columns(df, refreshed: bool):
    """Additive columns: Refreshed, Source_Date, Is_Flex (see README)."""
    df['Refreshed'] = refreshed
    if 'Source_Date' not in df.columns or refreshed:
        df['Source_Date'] = df['Date'] if 'Date' in df.columns else None
    if 'Option_Type' in df.columns:
        is_opt = df['Option_Type'].notna() & (df['Option_Type'].astype(str).str.strip() != '')
        df['Is_Flex'] = [
            is_flex_option(t, n, k) if o else None
            for t, n, k, o in zip(df.get('Ticker'), df.get('Name'), df.get('Option_Strike'), is_opt)
        ]
    return df


def get_holdings_globalx(fund_config):
    """Global X publishes one dated full-holdings CSV per fund:
    assets.globalxetfs.com/funds/holdings/{ticker}_full-holdings_{YYYYMMDD}.csv

    Two title lines (fund name, "Fund Holdings Data as of M/D/YYYY") precede the
    header and a legal disclaimer trails the table. Written option legs have a
    blank ticker and a "NDX US 10/16/26 C29475" name, which parse_option_ticker
    already understands. The file lags by a day, so walk back up to a week.
    """
    fund_ticker = fund_config['ticker']
    for days_back in range(7):
        dt = datetime.date.today() - datetime.timedelta(days=days_back)
        url = f"https://assets.globalxetfs.com/funds/holdings/{fund_ticker.lower()}_full-holdings_{dt.strftime('%Y%m%d')}.csv"
        try:
            response = _http_get(url, headers={'User-Agent': USER_AGENT})
        except Exception as e:
            log(f"Global X fetch error for {fund_ticker} ({dt}): {e}")
            continue
        if response.status_code != 200:
            continue
        lines = [l for l in response.content.decode('utf-8-sig').splitlines() if l.strip()]
        if len(lines) < 4 or not lines[2].startswith('% of Net Assets'):
            log(f"Global X {fund_ticker}: unexpected layout, trying earlier date")
            continue
        as_of = re.search(r'as of (\d{1,2}/\d{1,2}/\d{4})', lines[1])
        df = pd.read_csv(io.StringIO(chr(10).join(lines[2:])), on_bad_lines='skip')
        df = df[df['Shares Held'].notna()]  # drops the trailing disclaimer
        df = df.rename(columns={'% of Net Assets': 'Weight', 'Market Price ($)': 'Price', 'Market Value ($)': 'Market Value'})
        df['Date'] = as_of.group(1) if as_of else dt.strftime('%m/%d/%Y')
        return df
    log(f"FAILED to fetch Global X holdings for {fund_ticker} after 7 attempts")
    return None


def fetch_fund(fund):
    """Dispatch one fund to its provider fetcher. Returns a DataFrame or None."""
    kind = fund['type']
    if kind == 'avantis':
        return get_holdings_avantis(fund)
    if kind == 'ishares':
        return get_holdings_ishares(fund)
    if kind == 'roundhill':
        return get_holdings_roundhill(fund)
    if kind == 'corgi':
        return get_holdings_corgi(fund)
    if kind == 'sprott':
        return get_holdings_sprott(fund)
    if kind == 'amplify':
        return get_holdings_amplify(fund)
    if kind == 'capitalgroup':
        return get_holdings_capitalgroup(fund)
    if kind == 'firsttrust':
        return get_holdings_firsttrust(fund)
    if kind == 'globalx':
        return get_holdings_globalx(fund)
    if kind == 'vaneck':
        return get_holdings_vaneck(fund)
    if kind == 'tuttle':
        return get_holdings_tuttle(fund)
    if kind == 'ssga':
        return get_holdings_ssga(fund)
    return get_holdings_csv(fund)


def process_fund_frame(df, ticker, today):
    """Normalise, clean and enrich one fund's freshly fetched rows."""
    log(f"Extracted {len(df)} rows for {ticker}")
    df = normalize_columns(df)
    # Always set ETF Ticker to our config ticker (source CSVs may use different names like REX_ULTI)
    df['ETF Ticker'] = ticker
    
    if 'Ticker' in df.columns:
        df['Ticker'] = df['Ticker'].astype(str).str.strip().replace('nan', '')
        # Strip Bloomberg exchange suffixes (e.g. "RKLB UQ" → "RKLB", "NU UN" → "NU")
        # ARK fund CSVs use Bloomberg-style tickers with exchange codes appended
        BLOOMBERG_SUFFIXES = r'\s+(?:UQ|UN|UW|UP|UA|FP|LN|GY|SJ|AU|CT|CN|JP|HK|SW|SS|IT|SM|NA|BB|PL|DC|NO|AV|ID|MK|TB|PM|IJ)$'
        df['Ticker'] = df['Ticker'].str.replace(BLOOMBERG_SUFFIXES, '', regex=True)
        mask = (df['Ticker'] == '') | (df['Ticker'].isnull())
        if mask.any():
            df.loc[mask, 'Ticker'] = df.loc[mask, 'Name'].apply(lambda x: 'CASH' if 'CASH' in str(x).upper() or 'GOVT' in str(x).upper() else 'OTHER')
    
    # CUSIP lookup: resolve 'OTHER' tickers using CUSIP→ticker mapping
    if 'Ticker' in df.columns and 'CUSIP' in df.columns:
        other_mask = df['Ticker'] == 'OTHER'
        if other_mask.any():
            cusips_to_resolve = df.loc[other_mask, 'CUSIP'].dropna().unique().tolist()
            cusips_to_resolve = [c for c in cusips_to_resolve if c.strip()]
            if cusips_to_resolve:
                resolved = cusip_resolver.resolve_batch(cusips_to_resolve)
                if resolved:
                    for idx in df[other_mask].index:
                        cusip = str(df.at[idx, 'CUSIP']).strip()
                        if cusip in resolved:
                            df.at[idx, 'Ticker'] = resolved[cusip]
                    resolved_count = sum(1 for c in cusips_to_resolve if c in resolved)
                    log(f"CUSIP lookup resolved {resolved_count}/{len(cusips_to_resolve)} tickers for {ticker}")
    
    # Filter out disclaimers (e.g. iShares puts disclaimers in the Ticker column)
    if 'Ticker' in df.columns:
        df = df[df['Ticker'].astype(str).str.len() < 30]
    
    if 'Name' in df.columns:
        df = df.dropna(subset=['Name'])
        
    if 'Date' not in df.columns:
        df['Date'] = today
        
    df = clean_data(df)
    # Enrich with option analytics and real-time prices
    df = enrich_with_analytics(df)
    
    raw_date_dir = os.path.join(RAW_DIR, today)
    os.makedirs(raw_date_dir, exist_ok=True)
    df.to_csv(os.path.join(raw_date_dir, f"{ticker}_{today}.csv"), index=False)
    return add_quality_columns(df, refreshed=True)


def carry_forward_rows(ticker, today, history_dir=None):
    """The fund's rows from the newest history file, marked not refreshed.

    Source_Date keeps the date the data is really from — if those rows were
    themselves carried, their original Source_Date survives, so a fund that
    has been failing for a week still says so. DTE is recomputed for today;
    everything else is exactly what the issuer last published.
    """
    history_dir = history_dir or HISTORY_DIR
    files = sorted(glob.glob(os.path.join(history_dir, "holdings_*.csv")))
    files = [f for f in files if os.path.basename(f) < f"holdings_{today}.csv"]
    if not files:
        return None
    prev = pd.read_csv(files[-1], dtype=str, keep_default_na=False)
    rows = prev[prev.get('ETF Ticker', pd.Series(dtype=str)) == ticker].copy()
    if rows.empty:
        return None
    src = rows['Source_Date'] if 'Source_Date' in rows.columns else pd.Series('', index=rows.index)
    fallback = rows['Date'] if 'Date' in rows.columns else pd.Series(os.path.basename(files[-1])[9:19], index=rows.index)
    rows['Source_Date'] = src.where(src.astype(str).str.strip() != '', fallback)
    for col in ('Weight', 'Market Value', 'Share Quantity'):
        if col in rows.columns:
            rows[col] = pd.to_numeric(rows[col], errors='coerce').fillna(0)
    if 'Option_Expiry' in rows.columns:
        t = datetime.date.fromisoformat(today)
        def _dte(exp):
            try:
                return (datetime.date.fromisoformat(str(exp)[:10]) - t).days
            except ValueError:
                return None
        rows['DTE'] = [(_dte(e) if str(e).strip() else None) for e in rows['Option_Expiry']]
    rows['Refreshed'] = False
    if 'Option_Type' in rows.columns:
        rows['Is_Flex'] = [
            is_flex_option(tk, nm, k) if str(o).strip() else None
            for tk, nm, k, o in zip(rows.get('Ticker'), rows.get('Name'), rows.get('Option_Strike'), rows['Option_Type'])
        ]
    return rows


def same_day_fresh_rows(ticker, day, history_dir=None):
    """The fund's fresh rows from an earlier attempt at the same snapshot, if any.

    The preflight re-scrapes a session whose late funds had not rolled yet. A
    fund that was fresh on the first attempt and fails on the retry keeps the
    good rows instead of falling back to the previous session's book."""
    path = os.path.join(history_dir or HISTORY_DIR, f"holdings_{day}.csv")
    if not os.path.isfile(path):
        return None
    prev = pd.read_csv(path, dtype=str, keep_default_na=False)
    if 'ETF Ticker' not in prev.columns or 'Refreshed' not in prev.columns:
        return None
    rows = prev[prev['ETF Ticker'] == ticker].copy()
    if rows.empty or not (rows['Refreshed'].str.strip().str.lower() == 'true').all():
        return None
    for col in ('Weight', 'Market Value', 'Share Quantity'):
        if col in rows.columns:
            rows[col] = pd.to_numeric(rows[col], errors='coerce').fillna(0)
    rows['Refreshed'] = True
    return rows


def previous_snapshot_sources(day, history_dir=None) -> dict:
    """fund -> Source_Date in the newest history snapshot strictly before `day`."""
    history_dir = history_dir or HISTORY_DIR
    files = sorted(glob.glob(os.path.join(history_dir, "holdings_*.csv")))
    files = [f for f in files if os.path.basename(f) < f"holdings_{day}.csv"]
    if not files:
        return {}
    prev = pd.read_csv(files[-1], dtype=str, keep_default_na=False)
    if 'ETF Ticker' not in prev.columns:
        return {}
    src = prev['Source_Date'] if 'Source_Date' in prev.columns else pd.Series('', index=prev.index)
    if 'Date' in prev.columns:
        src = src.where(src.str.strip() != '', prev['Date'])
    out = {}
    for fund, d in zip(prev['ETF Ticker'], src):
        d = str(d).strip()[:10]
        if d and d > out.get(fund, ''):
            out[fund] = d
    return out


def mark_unchanged_files(frames, day, history_dir=None) -> list:
    """Flag funds whose issuer file has not moved since the previous snapshot.

    A fund fetched fine but still serving the file the previous snapshot already
    holds has not published this session yet (YieldMax and Global X roll theirs
    after 22:30 New York; 53 funds on 2026-12-03). Its rows are the old book
    under a new date: a flat day now, then two sessions of trades reported as
    one tomorrow. Mark the whole fund Refreshed=False, exactly like a carried
    fund, so api.data._catch_up_funds drops the two-session pair and the
    preflight knows to scrape again (scripts/scrape_schedule.py).

    Compares the issuer's own Source_Date, never date arithmetic: issuers date
    files differently (next session, close date, calendar day).
    Returns the funds marked, as "FUND@date".
    """
    prev = previous_snapshot_sources(day, history_dir)
    marked = []
    for df in frames:
        if df is None or df.empty or 'ETF Ticker' not in df.columns:
            continue
        if not (df['Refreshed'] == True).all():  # noqa: E712 - carried already
            continue
        fund = str(df['ETF Ticker'].iloc[0])
        srcs = {str(x).strip()[:10] for x in df['Source_Date'] if str(x).strip()}
        if fund in prev and srcs and max(srcs) <= prev[fund]:
            df['Refreshed'] = False
            marked.append(f"{fund}@{max(srcs)}")
    return marked


def write_scrape_status(day, stale, path=None):
    """Sidecar the preflight reads to decide whether to scrape `day` again.

    `stale` maps each fund that is not this session's book (carried forward or
    unchanged issuer file) to the date its rows are really from."""
    path = path or SCRAPE_STATUS_JSON
    status = {}
    try:
        with open(path) as f:
            status = json.load(f)
    except (OSError, ValueError):
        status = {}
    attempts = status.get('attempts', []) if status.get('snapshot') == day else []
    attempts.append(datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'))
    with open(path, 'w') as f:
        json.dump({'snapshot': day, 'attempts': attempts, 'stale': dict(sorted(stale.items()))}, f, indent=1)
        f.write('\n')


def main():
    # Ensure DB is setup correctly
    setup_database()
    
    # Initialize CUSIP→ticker resolver (seeds from existing data)
    global cusip_resolver
    cusip_resolver = CusipLookup()
    log(f"CUSIP lookup ready: {cusip_resolver.stats()['cached_mappings']} cached mappings")
    
    today = datetime.date.today().isoformat()
    log(f"--- Starting Daily Scrape: {today} ---")
    all_holdings = []
    
    failed_funds = []
    
    pending = list(FUNDS)
    for attempt, delay in enumerate([0] + FUND_RETRY_DELAYS):
        if not pending:
            break
        if attempt:
            log(f"Retry pass {attempt}: {len(pending)} fund(s) after {delay}s — {[f['ticker'] for f in pending]}")
            time.sleep(delay)
        still_failing = []
        for fund in pending:
            ticker = fund['ticker']
            try:
                df = fetch_fund(fund)
            except Exception as e:
                log(f"CRITICAL ERROR for {ticker}: {e}")
                df = None
            if df is None or df.empty:
                log(f"FAILED to extract data for {ticker}")
                still_failing.append(fund)
            else:
                all_holdings.append(process_fund_frame(df, ticker, today))
            time.sleep(1)
        pending = still_failing
    failed_funds = [f['ticker'] for f in pending]

    # Never silently drop a fund. Anything that still failed is carried forward
    # from the newest history file, marked Refreshed=False with the date its
    # data is actually from — downstream sees a stale fund, not a vanished one
    # (a vanished fund also reads as a full exit today and a full re-entry
    # tomorrow in every day-over-day diff).
    # INVARIANT: a fund is carried forward whole — every one of its rows gets
    # Refreshed=False, never a subset. api/data.py's catch-up guard
    # (_catch_up_funds) treats a half-carried fund as fresh, so a partial
    # carry-forward would put the issuer-gap's trades back into one day's
    # changes. tests/test_catch_up.py pins this.
    # The session the issuers' files hold (scripts/scrape_schedule.py). The
    # runner's UTC date is the next day for any run after 19:00 New York.
    snapshot = os.environ.get('SNAPSHOT_DATE') or today

    unchanged = mark_unchanged_files(all_holdings, snapshot)
    if unchanged:
        log(f"Issuer file unchanged since previous snapshot (Refreshed=False): {unchanged}")
        print(f"::warning title=Issuer files not rolled yet::{', '.join(unchanged)}")

    kept = []
    for ticker in list(failed_funds):
        rows = same_day_fresh_rows(ticker, snapshot)
        if rows is not None:
            all_holdings.append(rows)
            failed_funds.remove(ticker)
            kept.append(ticker)
    if kept:
        log(f"Kept this session's rows from the earlier attempt: {kept}")

    carried = []
    for ticker in failed_funds:
        cf = carry_forward_rows(ticker, snapshot)
        if cf is not None and not cf.empty:
            all_holdings.append(cf)
            carried.append(f"{ticker}@{cf['Source_Date'].iloc[0]}")
    if carried:
        log(f"Carried forward (Refreshed=False): {carried}")
        # Surfaces on the Actions run summary instead of only in the log.
        print(f"::warning title=Funds not refreshed::{', '.join(carried)}")
    
    if all_holdings:
        final_df = pd.concat(all_holdings, ignore_index=True)
        
        # 1. Save to SQLite — fresh rows only; carried-forward rows are not a
        #    new observation and must not overwrite history with old values.
        save_to_db(final_df[final_df['Refreshed'] != False])  # noqa: E712
        
        # 2. Generate Changes in DB
        generate_changes_sql(today)
        
        # 3. Cleanup Old Data
        cleanup_old_records()
        
        # 4. Update Dashboard Source
        final_df.to_csv(DASHBOARD_CSV, index=False)
        log(f"Updated global dashboard file: {DASHBOARD_CSV}")

        # 5. Which funds are not this session's book (carried or unchanged).
        old = final_df[final_df['Refreshed'] == False]  # noqa: E712
        stale = {}
        for fund, src in zip(old['ETF Ticker'].astype(str), old['Source_Date'].astype(str)):
            stale[fund] = max(stale.get(fund, ''), src.strip()[:10])
        write_scrape_status(snapshot, stale)
        
    else:
        log("No data collected today.")
        if failed_funds:
            log(f"Process failed for: {failed_funds}")
            sys.exit(1)
    
    if failed_funds:
        log(f"Scrape completed with {len(failed_funds)} failures: {failed_funds}")
        failure_rate = len(failed_funds) / len(FUNDS)
        if failure_rate > 0.25:
            log(f"CRITICAL: {len(failed_funds)}/{len(FUNDS)} funds failed ({failure_rate:.0%}). Aborting to protect data integrity.")
            sys.exit(1)
        else:
            log(f"WARNING: {len(failed_funds)} fund(s) failed but within acceptable range. Committing available data.")
        
    log("--- Scrape Complete ---")

if __name__ == "__main__":
    main()

