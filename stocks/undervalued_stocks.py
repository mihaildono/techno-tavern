#!/usr/bin/env python3
"""
Undervalued US Stock Screener (model v2)
========================================
Value + quality + shareholder return. Dividends are no longer required:
a company that returns cash through buybacks, or retains it, can score fully.

Scoring model weights (sum to 1.0):
  Value (55%)
    - Earnings yield (EBIT / EV)            15%
    - FCF yield (3y avg FCF / EV)            15%
    - DCF margin of safety                   10%
    - P/E vs sector                          10%
    - EV/EBITDA vs sector (P/B for fin/REIT)  5%
  Quality (25%)
    - Return on capital (ROIC; ROE for fin)  10%
    - Balance sheet (net debt/EBITDA, interest cover, vs sector)  8%
    - Piotroski F-score                       7%
  Shareholder return (15%)
    - Shareholder yield (dividend + net buyback)  10%
    - Payout safety (non-payers score 1.0)         5%
  Trend (5%)
    - 12-1 month price momentum               5%

Scoring method:
  Each metric is turned into a 0-1 percentile rank across the universe
  (or within the sector for P/E, EV/EBITDA, P/B and balance sheet).
  Metrics that do not apply (EV/FCF/DCF/leverage for banks and insurers)
  are left out and the remaining weights rescaled. Metrics that should
  exist but are missing score 0, so missing data never helps a stock.
  Companies listed for under MIN_LISTED_YEARS are filtered out.

Runs:
  Full scan (statements + prices, slow):
    python3 undervalued_stocks.py --output data/weekly.json
  Quick price refresh (reuses fundamentals from the last full scan):
    python3 undervalued_stocks.py --quick --base data/weekly.json --output data/daily.json
"""

import argparse
import datetime
import json
import math
import os
import sys
import time
import warnings
from concurrent.futures import ThreadPoolExecutor

warnings.filterwarnings("ignore")

try:
    import yfinance as yf
    import pandas as pd
    import numpy as np
    from tabulate import tabulate
except ImportError as e:
    sys.exit(f"Missing dependency: {e}. Run: pip3 install yfinance pandas numpy tabulate")

MODEL_VERSION = 2

# ── Configuration ────────────────────────────────────────────────────────────

TICKER_UNIVERSE = [
    # Technology
    "AAPL","MSFT","GOOGL","META","INTC","CSCO","IBM","HPQ","TXN","QCOM","ORCL","ADBE","CRM","NVDA",
    "AMD","AVGO","MU","AMAT","LRCX","ACN","ADSK",
    # Financials
    "JPM","BAC","WFC","GS","MS","AXP","BRK-B","BLK","USB","PNC","TFC","COF","MRSH",
    "V","MA","SCHW","MET","PRU","AIG","ALL","TRV","CB","PYPL",
    # Healthcare
    "JNJ","PFE","MRK","ABT","MDT","UNH","CVS","HUM","CI","AMGN","BMY","LLY","ABBV","GILD",
    "REGN","VRTX","BIIB","ELV","CNC","MOH",
    # Consumer Staples
    "PG","KO","PEP","MO","PM","CL","GIS","HRL","SJM","CPB","CAG","CLX","CHD",
    # Consumer Discretionary
    "MCD","YUM","DPZ","SBUX","NKE","TGT","COST","LOW","HD","TJX","ROST","BBY","WHR",
    "AMZN","BKNG","AZO","ORLY","EBAY","GM","F",
    # Energy
    "XOM","CVX","COP","PSX","VLO","MPC","OKE","KMI","WMB","EOG","HAL","SLB",
    # Industrials
    "GE","HON","MMM","CAT","DE","EMR","ETN","ROK","PH","ITW","DOV","GWW","MSI","ROP",
    "CPRT","DAL","UAL",
    # Utilities
    "NEE","DUK","SO","AEP","EXC","XEL","ED","WEC","ES","ETR","PPL","FE","CNP",
    # Materials
    "LIN","APD","ECL","DD","PPG","SHW","NEM","FCX","NUE","VMC","MLM",
    # Real Estate
    "PLD","AMT","CCI","EQIX","O","SPG","PSA","EQR","AVB","VTR",
    # Communication
    "VZ","T","CMCSA","DIS","NFLX","CHTR","TMUS","LUMN",
]

# DCF assumptions
WACC = 0.09
TERMINAL_GROWTH = 0.025
FCF_GROWTH_YEARS = 5
FCF_GROWTH_MIN, FCF_GROWTH_MAX, FCF_GROWTH_DEFAULT = -0.05, 0.12, 0.03

MIN_MARKET_CAP = 1e9
MIN_LISTED_YEARS = 10
SECTOR_MIN_PEERS = 4   # below this, sector-relative metrics fall back to universe rank

WEIGHTS = {
    "earnings_yield":    0.15,
    "fcf_yield":         0.15,
    "dcf_margin":        0.10,
    "pe_relative":       0.10,
    "multiple_relative": 0.05,
    "return_on_capital": 0.10,
    "balance_sheet":     0.08,
    "fscore":            0.07,
    "shareholder_yield": 0.10,
    "payout_safety":     0.05,
    "momentum":          0.05,
}
GROUPS = {
    "value":   ["earnings_yield", "fcf_yield", "dcf_margin", "pe_relative", "multiple_relative"],
    "quality": ["return_on_capital", "balance_sheet", "fscore"],
    "returns": ["shareholder_yield", "payout_safety"],
    "trend":   ["momentum"],
}
# Metrics that don't apply to banks/insurers (no EBIT, debt is their raw material)
FINANCIAL_NA = {"earnings_yield", "fcf_yield", "dcf_margin", "balance_sheet"}

assert abs(sum(WEIGHTS.values()) - 1.0) < 1e-9

# ── Helpers ──────────────────────────────────────────────────────────────────

def num(v):
    """Return a finite float or None."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def stmt_series(df, *names):
    """Values for the first matching row, most recent year first, NaNs dropped."""
    if df is None or df.empty:
        return []
    for n in names:
        if n in df.index:
            return [x for x in (num(v) for v in df.loc[n].tolist()) if x is not None]
    return []


def stmt_at(df, col, *names):
    """Value at a column position (0 = latest year) for the first matching row."""
    if df is None or df.empty or col >= df.shape[1]:
        return None
    for n in names:
        if n in df.index:
            return num(df.loc[n].iloc[col])
    return None


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def clip01(x):
    return max(0.0, min(1.0, x))


def retry(fn, tries=3):
    for i in range(tries):
        try:
            return fn()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2 + 3 * i)


# ── Fundamentals (slow: three annual statements) ────────────────────────────

def piotroski(inc, bal, cf):
    """Return (passed, available) over the 9 Piotroski signals."""
    g = stmt_at
    ni0, ni1 = g(inc, 0, "Net Income"), g(inc, 1, "Net Income")
    ta0, ta1 = g(bal, 0, "Total Assets"), g(bal, 1, "Total Assets")
    ocf0 = g(cf, 0, "Operating Cash Flow")
    ltd0, ltd1 = g(bal, 0, "Long Term Debt"), g(bal, 1, "Long Term Debt")
    ca0, ca1 = g(bal, 0, "Current Assets"), g(bal, 1, "Current Assets")
    cl0, cl1 = g(bal, 0, "Current Liabilities"), g(bal, 1, "Current Liabilities")
    sh0, sh1 = g(bal, 0, "Ordinary Shares Number"), g(bal, 1, "Ordinary Shares Number")
    gp0, gp1 = g(inc, 0, "Gross Profit"), g(inc, 1, "Gross Profit")
    rv0, rv1 = g(inc, 0, "Total Revenue"), g(inc, 1, "Total Revenue")

    checks = []
    roa0 = ni0 / ta0 if ni0 is not None and ta0 else None
    roa1 = ni1 / ta1 if ni1 is not None and ta1 else None
    if roa0 is not None:
        checks.append(roa0 > 0)                                  # profitable
    if ocf0 is not None:
        checks.append(ocf0 > 0)                                  # cash generative
    if roa0 is not None and roa1 is not None:
        checks.append(roa0 > roa1)                               # ROA improving
    if ocf0 is not None and ni0 is not None:
        checks.append(ocf0 > ni0)                                # earnings backed by cash
    if ltd0 is not None and ltd1 is not None and ta0 and ta1:
        checks.append(ltd0 / ta0 <= ltd1 / ta1)                  # leverage not rising
    if ca0 and ca1 and cl0 and cl1:
        checks.append(ca0 / cl0 > ca1 / cl1)                     # liquidity improving
    if sh0 and sh1:
        checks.append(sh0 <= sh1 * 1.005)                        # no dilution
    if gp0 is not None and gp1 is not None and rv0 and rv1:
        checks.append(gp0 / rv0 > gp1 / rv1)                     # margin improving
    if rv0 and rv1 and ta0 and ta1:
        checks.append(rv0 / ta0 > rv1 / ta1)                     # asset turnover improving
    return sum(checks), len(checks)


def fetch_fundamentals(tk):
    inc, bal, cf = tk.financials, tk.balance_sheet, tk.cashflow

    ebit = stmt_at(inc, 0, "EBIT", "Operating Income")
    tax = stmt_at(inc, 0, "Tax Rate For Calcs")
    tax = min(max(tax, 0.0), 0.35) if tax is not None else 0.21
    interest = stmt_at(inc, 0, "Interest Expense", "Interest Expense Non Operating")
    invested = stmt_at(bal, 0, "Invested Capital")

    fcf_hist = stmt_series(cf, "Free Cash Flow")[:4]
    fcf_avg = mean(fcf_hist[:3])
    fcf_growth = FCF_GROWTH_DEFAULT
    if len(fcf_hist) >= 3 and fcf_hist[0] > 0 and fcf_hist[-1] > 0:
        cagr = (fcf_hist[0] / fcf_hist[-1]) ** (1 / (len(fcf_hist) - 1)) - 1
        fcf_growth = min(max(cagr, FCF_GROWTH_MIN), FCF_GROWTH_MAX)

    divs_paid = mean([abs(x) for x in stmt_series(cf, "Cash Dividends Paid")[:3]])
    repurchase = stmt_series(cf, "Repurchase Of Capital Stock")[:3]
    issuance = stmt_series(cf, "Issuance Of Capital Stock")[:3]
    net_buyback = None
    if cf is not None and not cf.empty:
        net_buyback = (mean([-x for x in repurchase]) or 0.0) - (mean(issuance) or 0.0)

    passed, avail = piotroski(inc, bal, cf)

    return {
        "has_ebit": ebit is not None,
        "ebit": ebit,
        "tax_rate": tax,
        "interest_expense": abs(interest) if interest is not None else None,
        "invested_capital": invested,
        "fcf_avg3": fcf_avg,
        "fcf_growth": fcf_growth,
        "dividends_paid_avg3": divs_paid or 0.0,
        "net_buyback_avg3": net_buyback,
        "fscore": passed,
        "fscore_max": avail,
    }


# ── Market data (fast: info + 13 months of prices) ──────────────────────────

def fetch_market(tk):
    info = tk.info or {}
    price = num(info.get("currentPrice")) or num(info.get("regularMarketPrice")) or num(info.get("previousClose"))

    momentum = None
    hist = tk.history(period="13mo", auto_adjust=True)
    if hist is not None and len(hist) > 230:
        close = hist["Close"]
        start = close[close.index >= close.index[-1] - pd.Timedelta(days=365)].iloc[0]
        momentum = float(close.iloc[-22] / start - 1)  # 12-1 month: skip the last month

    first_trade = num(info.get("firstTradeDateMilliseconds"))
    listed_years = None
    if first_trade is not None:
        listed = datetime.datetime.fromtimestamp(first_trade / 1000, datetime.UTC)
        listed_years = (datetime.datetime.now(datetime.UTC) - listed).days / 365.25

    # yfinance's dividendYield is a percent in some builds and a decimal in others;
    # dividendRate / price is unambiguous.
    div_rate = num(info.get("dividendRate")) or 0.0
    return {
        "name": info.get("shortName") or info.get("longName"),
        "sector": info.get("sector") or "Unknown",
        "industry": info.get("industry") or "",
        "price": price,
        "market_cap": num(info.get("marketCap")),
        "ev": num(info.get("enterpriseValue")),
        "ebitda_ttm": num(info.get("ebitda")),
        "total_debt": num(info.get("totalDebt")) or 0.0,
        "total_cash": num(info.get("totalCash")) or 0.0,
        "shares": num(info.get("sharesOutstanding")),
        "pe": num(info.get("trailingPE")) or num(info.get("forwardPE")),
        "pb": num(info.get("priceToBook")),
        "roe": num(info.get("returnOnEquity")),
        "payout_ratio": num(info.get("payoutRatio")),
        "div_yield": (div_rate / price) if price else 0.0,
        "listed_years": listed_years,
        "momentum": momentum,
    }


# ── Raw metrics per ticker ───────────────────────────────────────────────────

def dcf_per_share(fcf, growth, net_debt, shares):
    """5-year FCF projection + terminal value, minus net debt, per share."""
    pv, cf = 0.0, fcf
    for yr in range(1, FCF_GROWTH_YEARS + 1):
        cf *= 1 + growth
        pv += cf / (1 + WACC) ** yr
    pv += cf * (1 + TERMINAL_GROWTH) / (WACC - TERMINAL_GROWTH) / (1 + WACC) ** FCF_GROWTH_YEARS
    return (pv - net_debt) / shares


def analyse_ticker(symbol, fundamentals=None):
    """Return (row, None) or (None, skip_reason)."""
    try:
        tk = yf.Ticker(symbol)
        m = retry(lambda: fetch_market(tk))
        if not m["price"] or not m["market_cap"]:
            return None, "no price / market cap (delisted?)"
        if m["market_cap"] < MIN_MARKET_CAP:
            return None, "market cap under $1B"
        if m["listed_years"] is not None and m["listed_years"] < MIN_LISTED_YEARS:
            return None, f"listed {m['listed_years']:.1f} yrs (< {MIN_LISTED_YEARS})"
        f = fundamentals or retry(lambda: fetch_fundamentals(tk))
    except Exception as e:
        return None, f"fetch error: {e}"

    is_fin = m["sector"] == "Financial Services" and not f["has_ebit"]
    uses_pb = is_fin or m["sector"] == "Real Estate"
    mc, price = m["market_cap"], m["price"]
    net_debt = m["total_debt"] - m["total_cash"]
    ev = m["ev"] or (mc + net_debt)
    ebitda = m["ebitda_ttm"]

    r = {
        "symbol": symbol,
        "name": (m["name"] or symbol)[:32],
        "sector": m["sector"],
        "industry": m["industry"],
        "is_financial": is_fin,
        "price": round(price, 2),
        "market_cap_b": round(mc / 1e9, 1),
        "listed_years": round(m["listed_years"]) if m["listed_years"] is not None else None,
        "pe": m["pe"] if m["pe"] and m["pe"] > 0 else None,
        "pb": m["pb"] if m["pb"] and m["pb"] > 0 else None,
        "ev_ebitda": None,
        "earnings_yield": None,
        "fcf_yield": None,
        "intrinsic_dcf": None,
        "margin_of_safety": None,
        "fcf_growth": f["fcf_growth"],
        "return_on_capital": None,
        "net_debt_ebitda": None,
        "interest_coverage": None,
        "fscore": f["fscore"] if f["fscore_max"] >= 6 else None,
        "fscore_max": f["fscore_max"],
        "div_yield": m["div_yield"],
        "buyback_yield": None,
        "shareholder_yield": None,
        "div_coverage": None,
        "payout_safety": None,
        "momentum": m["momentum"],
    }

    if not is_fin:
        if ev and ev > 0:
            if f["ebit"] is not None:
                r["earnings_yield"] = f["ebit"] / ev
            if f["fcf_avg3"] is not None:
                r["fcf_yield"] = f["fcf_avg3"] / ev
            if ebitda and ebitda > 0:
                r["ev_ebitda"] = ev / ebitda
        if f["fcf_avg3"] is not None and m["shares"]:
            if f["fcf_avg3"] > 0:
                iv = dcf_per_share(f["fcf_avg3"], f["fcf_growth"], net_debt, m["shares"])
                if iv > 0:
                    r["intrinsic_dcf"] = round(iv, 2)
                    r["margin_of_safety"] = max((iv - price) / iv, -1.0)
                else:
                    r["margin_of_safety"] = -1.0   # debt exceeds value of cash flows
            else:
                r["margin_of_safety"] = -1.0       # burning cash
        if f["ebit"] is not None and f["invested_capital"] and f["invested_capital"] > 0:
            r["return_on_capital"] = f["ebit"] * (1 - f["tax_rate"]) / f["invested_capital"]
        if ebitda and ebitda > 0:
            r["net_debt_ebitda"] = net_debt / ebitda
        if f["ebit"] is not None:
            ie = f["interest_expense"]
            r["interest_coverage"] = min(f["ebit"] / ie, 100.0) if ie else (100.0 if f["ebit"] > 0 else None)
    else:
        r["return_on_capital"] = m["roe"]

    if f["net_buyback_avg3"] is not None:
        r["buyback_yield"] = f["net_buyback_avg3"] / mc
        r["shareholder_yield"] = r["div_yield"] + r["buyback_yield"]

    # Payout safety: non-payers have nothing to cut → 1.0
    if r["div_yield"] <= 0 or f["dividends_paid_avg3"] <= 0:
        r["payout_safety"] = 1.0
    elif not is_fin and f["fcf_avg3"] is not None:
        cov = f["fcf_avg3"] / f["dividends_paid_avg3"]
        r["div_coverage"] = cov
        r["payout_safety"] = clip01((cov - 0.5) / 1.5)               # 0.5x → 0, 2x+ → 1
    elif m["payout_ratio"] is not None:
        r["payout_safety"] = clip01((1.0 - m["payout_ratio"]) / 0.6)  # ≤40% → 1, 100% → 0

    r["_uses_pb"] = uses_pb
    r["fundamentals"] = f
    return r, None


# ── Scoring ──────────────────────────────────────────────────────────────────

def pct_rank(df, col, higher_better=True, by_sector=False):
    s = pd.to_numeric(df[col], errors="coerce")
    if not higher_better:
        s = -s
    overall = s.rank(pct=True)
    if not by_sector:
        return overall
    peers = s.groupby(df["sector"]).transform("count")
    sector = s.groupby(df["sector"]).rank(pct=True)
    return sector.where(peers >= SECTOR_MIN_PEERS, overall)


def score(df):
    sub = pd.DataFrame(index=df.index)
    sub["earnings_yield"] = pct_rank(df, "earnings_yield")
    sub["fcf_yield"] = pct_rank(df, "fcf_yield")
    sub["dcf_margin"] = pct_rank(df, "margin_of_safety")
    sub["pe_relative"] = pct_rank(df, "pe", higher_better=False, by_sector=True)

    df["_multiple"] = [r["pb"] if r["_uses_pb"] else r["ev_ebitda"] for _, r in df.iterrows()]
    sub["multiple_relative"] = pct_rank(df, "_multiple", higher_better=False, by_sector=True)

    sub["return_on_capital"] = pct_rank(df, "return_on_capital")
    lev = pct_rank(df, "net_debt_ebitda", higher_better=False, by_sector=True)
    cov = pct_rank(df, "interest_coverage", by_sector=True)
    sub["balance_sheet"] = pd.concat([lev, cov], axis=1).mean(axis=1, skipna=True)
    sub["fscore"] = pd.to_numeric(df["fscore"], errors="coerce") / df["fscore_max"].replace(0, np.nan)

    sub["shareholder_yield"] = pct_rank(df, "shareholder_yield")
    sub["payout_safety"] = pd.to_numeric(df["payout_safety"], errors="coerce")
    sub["momentum"] = pct_rank(df, "momentum")

    def weighted(i, metrics):
        fin = bool(df.at[i, "is_financial"])
        total, den = 0.0, 0.0
        for k in metrics:
            if fin and k in FINANCIAL_NA:
                continue
            v = sub.at[i, k]
            total += WEIGHTS[k] * (0.0 if pd.isna(v) else float(v))
            den += WEIGHTS[k]
        return round(total / den, 4) if den else None

    df["score"] = [weighted(i, WEIGHTS) for i in df.index]
    for g, metrics in GROUPS.items():
        df[f"{g}_score"] = [weighted(i, metrics) for i in df.index]
    df["sub_scores"] = [
        {k: (None if (df.at[i, "is_financial"] and k in FINANCIAL_NA) or pd.isna(sub.at[i, k])
             else round(float(sub.at[i, k]), 3)) for k in WEIGHTS}
        for i in df.index
    ]
    return df.sort_values("score", ascending=False).reset_index(drop=True)


def _na(v):
    return v is None or (isinstance(v, float) and math.isnan(v))


def to_output_rows(df):
    pct = lambda v, d=2: None if _na(v) else round(float(v) * 100, d)
    rnd = lambda v, d=2: None if _na(v) else round(float(v), d)
    rows = []
    for _, r in df.iterrows():
        rows.append({
            "symbol": r["symbol"], "name": r["name"], "sector": r["sector"], "industry": r["industry"],
            "is_financial": bool(r["is_financial"]),
            "price": r["price"], "market_cap_b": r["market_cap_b"],
            "listed_years": None if _na(r["listed_years"]) else int(r["listed_years"]),
            "pe": rnd(r["pe"], 1), "pb": rnd(r["pb"]), "ev_ebitda": rnd(r["ev_ebitda"], 1),
            "earnings_yield_pct": pct(r["earnings_yield"]), "fcf_yield_pct": pct(r["fcf_yield"]),
            "intrinsic_dcf": rnd(r["intrinsic_dcf"]), "margin_of_safety": pct(r["margin_of_safety"]),
            "fcf_growth_pct": pct(r["fcf_growth"], 1),
            "return_on_capital_pct": pct(r["return_on_capital"], 1),
            "net_debt_ebitda": rnd(r["net_debt_ebitda"]), "interest_coverage": rnd(r["interest_coverage"], 1),
            "fscore": None if _na(r["fscore"]) else int(r["fscore"]), "fscore_max": int(r["fscore_max"]),
            "div_yield_pct": pct(r["div_yield"]), "buyback_yield_pct": pct(r["buyback_yield"]),
            "shareholder_yield_pct": pct(r["shareholder_yield"]), "div_coverage": rnd(r["div_coverage"]),
            "momentum_pct": pct(r["momentum"], 1),
            "value_score": r["value_score"], "quality_score": r["quality_score"],
            "returns_score": r["returns_score"], "trend_score": r["trend_score"],
            "sub_scores": r["sub_scores"], "score": r["score"],
            "fundamentals": r["fundamentals"],
        })
    return rows


# ── Entry point ──────────────────────────────────────────────────────────────

def main():
    here = os.path.dirname(os.path.abspath(__file__))
    p = argparse.ArgumentParser(description="Undervalued US Stock Screener (model v2)")
    p.add_argument("--quick", action="store_true",
                   help="Refresh prices only; reuse fundamentals from --base")
    p.add_argument("--base", default=os.path.join(here, "data", "weekly.json"),
                   help="Full-scan JSON to take fundamentals from in --quick mode")
    p.add_argument("--top", type=int, default=15)
    p.add_argument("--universe", nargs="+", help="Override ticker universe")
    p.add_argument("--output", help="Save full results to JSON (e.g. data/weekly.json)")
    p.add_argument("--workers", type=int, default=4)
    args = p.parse_args()

    universe = args.universe or TICKER_UNIVERSE
    base_fund = {}
    if args.quick:
        with open(args.base) as fh:
            base = json.load(fh)
        if base.get("model_version") != MODEL_VERSION:
            sys.exit(f"--quick needs a model v{MODEL_VERSION} full scan in {args.base}")
        base_fund = {r["symbol"]: r["fundamentals"] for r in base["results"]}
        universe = [s for s in universe if s in base_fund]

    print(f"\n  Undervalued US Stock Screener v{MODEL_VERSION}  |  {datetime.date.today()}  |  "
          f"{len(universe)} tickers  |  {'quick' if args.quick else 'full'} scan\n")

    done = 0
    def work(sym):
        nonlocal done
        res = analyse_ticker(sym, base_fund.get(sym))
        done += 1
        print(f"  [{done:>3}/{len(universe)}] {sym:<8}", end="\r", flush=True)
        return sym, res

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        outcomes = list(ex.map(work, universe))
    print(" " * 40, end="\r")

    rows, skipped = [], []
    for sym, (row, reason) in outcomes:
        if row:
            rows.append(row)
        else:
            skipped.append({"symbol": sym, "reason": reason})
    if not rows:
        sys.exit("No results returned. Check network / API limits.")

    df = score(pd.DataFrame(rows))
    out_rows = to_output_rows(df)

    def f(v, fmt, mul=1):
        return "—" if _na(v) else format(float(v) * mul, fmt)
    table = [[i + 1, r["symbol"], r["name"][:22], r["sector"][:16],
              f(r["margin_of_safety"], ".0f", 100), f(r["earnings_yield"], ".1f", 100),
              f(r["fcf_yield"], ".1f", 100), f(r["pe"], ".1f"),
              f(r["return_on_capital"], ".0f", 100),
              "—" if _na(r["fscore"]) else f"{int(r['fscore'])}/{int(r['fscore_max'])}",
              f(r["div_yield"], ".1f", 100), f(r["shareholder_yield"], ".1f", 100),
              f"{r['score']:.3f}"] for i, (_, r) in enumerate(df.head(args.top).iterrows())]
    print(tabulate(table, headers=["#", "Sym", "Name", "Sector", "MoS%", "EY%", "FCF%", "P/E",
                                   "ROIC%", "F", "Div%", "ShY%", "Score"], tablefmt="rounded_outline"))
    if skipped:
        print("\n  Skipped: " + ", ".join(f"{s['symbol']} ({s['reason']})" for s in skipped))

    if args.output:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        payload = {
            "generated_at": datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z"),
            "model_version": MODEL_VERSION,
            "run_type": "daily" if args.quick else "weekly",
            "universe_size": len(universe),
            "weights": WEIGHTS,
            "groups": GROUPS,
            "model": {
                "wacc": WACC,
                "terminal_growth": TERMINAL_GROWTH,
                "fcf_growth_years": FCF_GROWTH_YEARS,
                "fcf_growth_range": [FCF_GROWTH_MIN, FCF_GROWTH_MAX],
                "min_listed_years": MIN_LISTED_YEARS,
                "min_market_cap_b": MIN_MARKET_CAP / 1e9,
            },
            "skipped": skipped,
            "results": out_rows,
        }

        def clean(o):
            if isinstance(o, (np.floating, np.integer, np.bool_)):
                o = o.item()
            if isinstance(o, float):
                return o if math.isfinite(o) else None
            if isinstance(o, dict):
                return {k: clean(v) for k, v in o.items()}
            if isinstance(o, list):
                return [clean(v) for v in o]
            return o

        with open(args.output, "w") as fh:
            json.dump(clean(payload), fh, indent=1)
        print(f"\n  Saved → {args.output}")


if __name__ == "__main__":
    main()
