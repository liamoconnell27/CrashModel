"""
Crash model: buy quality companies after their own share price crash.

THE IDEA
    Good companies sometimes fall much further than their business deserves.
    We wait until the fall seems to have stopped, buy, and sell on fixed rules.
    Money that is not in one of these stocks sits in SPY.

HOW THE FILE IS ORGANIZED
    1. Settings        every number you can change, in one place
    2. Data            read the saved files (nothing here goes online)
    3. Quality screen  which companies are good enough to consider?
    4. Crash signal    which of those have crashed and stopped falling?
    5. Sell rules      when do we get out?
    6. Backtest        replay history one day at a time using parts 3 to 5
    7. Results         turn the replay into numbers you can judge
    8. Command line    what runs when you start this file

HOW TO RUN IT
    python crash_model.py backtest                      2018 to 2026
    python crash_model.py backtest 2011-07-01 2017-12-31
    python crash_model.py picks                         what passes on the last day of data

This file never goes online. trade.py uses the same rules to trade a paper account.
"""

import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd


# ---------------------------------------------------------------- 1. Settings

@dataclass(frozen=True)
class Settings:
    # When to buy. The first two were chosen on 2011-2017 data.
    min_drop: float = 0.40             # X: at least 40% below the one-year high
    days_without_new_low: int = 5      # Y: trading days since the lowest close after that high
    lookback_days: int = 252           # one year of trading days

    # When to sell
    stop_loss: float = 0.10            # A: sell at a 10% loss. Chosen on 2011-2017 data
    take_profit: float = 0.50          # sell at a 50% gain (Benjamin Graham's rule)
    max_days_held: int = 504           # sell after about two years (also Graham's)

    # How much to buy
    max_positions: int = 20            # up to 20 stocks, so 5% of the money in each
    trading_cost: float = 0.001        # assume 0.1% is lost on every buy and sell

    # What counts as a quality company
    profitable_years: int = 3          # a profit in each of the last three years
    min_return_on_equity: float = 0.10 # profit is at least 10% of shareholders' money
    min_equity_share: float = 0.50     # shareholders own at least half of the assets (low debt)
    largest_companies: int = 1000      # only the 1,000 largest by value of public shares

    # How long before we may use a figure. This prevents peeking at unpublished accounts.
    accounts_delay_days: int = 120
    size_delay_days: int = 270


# -------------------------------------------------------------------- 2. Data

@dataclass
class Data:
    prices: pd.DataFrame     # one row per day, one column per stock, adjusted closing prices
    spy: pd.Series           # the same for SPY
    accounts: pd.DataFrame   # one row per company per year, from SEC filings
    sizes: pd.DataFrame      # value of each company's publicly held shares, by date


def load_accounts(folder="data"):
    folder = Path(folder)
    accounts = pd.read_csv(folder / "accounts.csv", parse_dates=["year_end"], keep_default_na=False,
                           na_values={c: [""] for c in ["net_income", "operating_cash", "equity", "assets"]})
    sizes = pd.read_csv(folder / "company_sizes.csv", parse_dates=["date"])
    return accounts.sort_values(["company_id", "year_end"]), sizes.sort_values("date")


def load_data(folder="data"):
    prices = pd.read_csv(Path(folder) / "prices.csv", index_col="date", parse_dates=True)
    return Data(prices.drop(columns="SPY"), prices["SPY"], *load_accounts(folder))


# ---------------------------------------------------------- 3. Quality screen

def quality_companies(data, today, s):
    """Tickers of the companies that pass every quality test, using only what was public by `today`."""
    return sorted(set(quality_table(data, today, s)["ticker"]) - {""})


def quality_table(data, today, s):
    """The latest yearly accounts of every company that passes, one row per company."""
    today = pd.Timestamp(today)

    # The largest companies
    age = today - data.sizes["date"]
    known = data.sizes[(age >= pd.Timedelta(days=s.size_delay_days)) & (age < pd.Timedelta(days=760))]
    size = known.groupby("company_id")["public_float"].last()
    large = size.index[size.rank(ascending=False) <= s.largest_companies]

    # Their most recent yearly accounts that were already published
    accounts = data.accounts
    published = accounts[(accounts["year_end"] + pd.Timedelta(days=s.accounts_delay_days) <= today)
                         & accounts["company_id"].isin(large)]
    recent = published.groupby("company_id").tail(s.profitable_years)
    by_company = recent.groupby("company_id")
    latest = by_company.tail(1).set_index("company_id")
    span = (by_company["year_end"].last() - by_company["year_end"].first()).dt.days

    passes = (
        (by_company.size() == s.profitable_years)
        & (span < 365 * (s.profitable_years - 1) + 100)                  # the years are consecutive
        & (today - latest["year_end"] < pd.Timedelta(days=500))          # the accounts are not stale
        & (by_company["net_income"].min() > 0)                           # a profit every year
        & (latest["operating_cash"] > 0)                                 # the business brings in cash
        & (latest["equity"] > 0)
        & (latest["net_income"] >= s.min_return_on_equity * latest["equity"])
        & (latest["equity"] >= s.min_equity_share * latest["assets"])
    )
    return latest.loc[passes[passes].index]


# ------------------------------------------------------------ 4. Crash signal

def measure_crash(closes):
    """
    For one stock's last year of closing prices, return:
      drop      how far the latest close is below the year's high (0.40 means 40%)
      days      trading days since the lowest close that came after that high
    """
    closes = np.asarray(closes, dtype=float)
    last = len(closes) - 1
    high_day = last - int(np.argmax(closes[::-1]))                   # the most recent day at the high
    after_high = closes[high_day:]
    low_day = last - int(np.argmin(after_high[::-1]))                # the most recent day at the low
    return 1 - closes[last] / closes[high_day], last - low_day


def find_candidates(prices, companies, s):
    """
    Quality companies that crashed and then stopped falling, biggest drop first.
    `prices` must end on the day of the decision, so the future cannot leak in.
    """
    year = prices.iloc[-s.lookback_days:]
    if len(year) < s.lookback_days:
        return pd.DataFrame(columns=["drop", "days_since_low"])
    found = {}
    for ticker in companies:
        if ticker not in year or year[ticker].isna().any():          # needs a full year of prices
            continue
        drop, days = measure_crash(year[ticker])
        if drop >= s.min_drop and days >= s.days_without_new_low:
            found[ticker] = {"drop": drop, "days_since_low": days}
    table = pd.DataFrame.from_dict(found, orient="index", columns=["drop", "days_since_low"])
    return table.sort_values("drop", ascending=False, kind="stable")


# -------------------------------------------------------------- 5. Sell rules

@dataclass
class Position:
    ticker: str
    bought_on: pd.Timestamp
    buy_price: float
    value: float             # what the position is worth today
    days_held: int = 0


def reason_to_sell(position, price, s):
    """Return why we should sell, or None to keep holding."""
    gain = price / position.buy_price - 1
    if gain <= -s.stop_loss:
        return "stop loss"
    if gain >= s.take_profit:
        return "profit target"
    if position.days_held >= s.max_days_held:
        return "time limit"
    return None


# ---------------------------------------------------------------- 6. Backtest

def backtest(data, start, end, s=Settings()):
    """
    Replay history one day at a time. Each day has three steps:
      1. Update what everything is worth.
      2. Fill the orders decided yesterday, at today's close.
      3. Look at today's close and decide tomorrow's orders.
    Returns the daily value of $1 and a table of finished trades.
    """
    prices, spy = data.prices, data.spy
    days = prices.index[(prices.index >= start) & (prices.index <= end)]
    in_spy, positions = 1.0, {}              # start with $1, all of it in SPY
    to_sell, to_buy = {}, []                 # orders waiting for tomorrow
    curve, trades = {}, []

    for today in days:
        row = prices.index.get_loc(today)
        price, before = prices.iloc[row], prices.iloc[row - 1]

        # 1. Update values
        if today != days[0]:
            in_spy *= spy.iloc[row] / spy.iloc[row - 1]
        for p in positions.values():
            p.value *= price[p.ticker] / before[p.ticker]
            p.days_held += 1

        # 2. Fill yesterday's orders: sells first, to free up money
        for ticker, reason in to_sell.items():
            p = positions.pop(ticker)
            in_spy += p.value * (1 - s.trading_cost)
            gain = price[ticker] / p.buy_price * (1 - s.trading_cost) ** 2 - 1
            trades.append({"ticker": ticker, "bought": p.bought_on, "sold": today, "gain": gain, "reason": reason})
        total = in_spy + sum(p.value for p in positions.values())
        for ticker in to_buy:
            amount = min(total / s.max_positions, in_spy)
            if amount > 0:
                in_spy -= amount
                positions[ticker] = Position(ticker, today, price[ticker], amount * (1 - s.trading_cost))
        curve[today] = in_spy + sum(p.value for p in positions.values())

        # 3. Decide tomorrow's orders. Selling is checked daily, buying only at month end
        to_sell = {t: why for t, p in positions.items() if (why := reason_to_sell(p, price[t], s))}
        to_buy = []
        if is_month_end(prices.index, row):
            # Orders fill next month, so anything published by the calendar month end is fair to use
            companies = quality_companies(data, today + pd.offsets.MonthEnd(0), s)
            candidates = find_candidates(prices.iloc[:row + 1], companies, s)
            free = s.max_positions - (len(positions) - len(to_sell))
            to_buy = [t for t in candidates.index if t not in positions][:free]

    return pd.Series(curve), pd.DataFrame(trades, columns=["ticker", "bought", "sold", "gain", "reason"])


def is_month_end(calendar, row):
    """True on the last trading day of a month. The final day of data does not count, as we cannot be sure."""
    return row + 1 < len(calendar) and calendar[row + 1].month != calendar[row].month


# ----------------------------------------------------------------- 7. Results

def summarize(curve):
    """Yearly return, how bumpy the ride was, and the worst fall from a peak."""
    daily = curve / curve.shift(1).fillna(1.0) - 1
    peak = curve.cummax().clip(lower=1.0)
    return {"yearly return": curve.iloc[-1] ** (252 / len(curve)) - 1,
            "volatility": daily.std(ddof=0) * 252 ** 0.5,
            "worst drop": (curve / peak - 1).min()}


def print_report(data, curve, trades):
    spy = data.spy[curve.index] / data.spy[curve.index[0]]
    table = pd.DataFrame({"Crash model": summarize(curve), "SPY": summarize(spy)}).T
    print(f"\n{curve.index[0]:%Y-%m-%d} to {curve.index[-1]:%Y-%m-%d}\n")
    print(table.map("{:.1%}".format).to_string())
    if len(trades):
        print(f"\nFinished trades: {len(trades)} | made money: {(trades['gain'] > 0).mean():.0%} | average: {trades['gain'].mean():+.1%}")
        print(trades.groupby("reason")["gain"].agg(trades="count", average="mean").to_string(formatters={"average": "{:+.1%}".format}))


# ------------------------------------------------------------ 8. Command line

def main(arguments):
    command = arguments[0] if arguments else "backtest"
    if command not in ("backtest", "picks"):
        sys.exit("Use: python crash_model.py backtest [start end]   or   python crash_model.py picks")
    settings = Settings()
    data = load_data(Path(__file__).parent / "data")

    if command == "backtest":
        start, end = arguments[1:3] if len(arguments) >= 3 else ("2018-01-01", "2026-12-18")
        curve, trades = backtest(data, start, end, settings)
        print_report(data, curve, trades)
        trades.to_csv("trades.csv", index=False)
        print("\nEvery trade is listed in trades.csv")
    else:
        today = data.prices.index[-1]
        companies = quality_companies(data, today, settings)
        picks = find_candidates(data.prices, companies, settings)
        print(f"\n{today:%Y-%m-%d}: {len(companies)} quality companies, {len(picks)} pass the crash test")
        print(picks.to_string(formatters={"drop": "{:.0%}".format}) if len(picks) else "Nothing to buy")
        print("\nThe model only buys at month end. This is a test output, not advice.")


if __name__ == "__main__":
    main(sys.argv[1:])
