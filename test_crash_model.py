"""
Tests for the crash model. Each one checks a single rule on a small made-up example
where the right answer is known. Run them with:  python -m pytest
"""

import numpy as np
import pandas as pd
import pytest

from crash_model import (Data, Position, Settings, backtest, find_candidates, is_month_end,
                         measure_crash, quality_companies, reason_to_sell)

S = Settings()


# ------------------------------------------------------------- crash signal

def test_drop_and_days_since_low():
    drop, days = measure_crash([80, 100, 70, 50, 55, 60])
    assert drop == pytest.approx(0.40)       # 60 is 40% below the high of 100
    assert days == 2                         # the low of 50 was two days ago


def test_a_low_before_the_high_does_not_count():
    # The lowest price (10) came before the high. Since the high, the stock is still falling
    drop, days = measure_crash([10, 100, 90, 80, 60])
    assert days == 0


def price_table(**stocks):
    length = len(next(iter(stocks.values())))
    return pd.DataFrame(stocks, index=pd.bdate_range("2020-01-01", periods=length))


def crashed(final, days_after_low, length=252):
    """A stock at 100 that falls to just under `final`, then holds at `final`."""
    return [100.0] * (length - days_after_low - 1) + [final - 1] + [final] * days_after_low


def test_candidates_need_a_big_drop_and_a_pause():
    prices = price_table(GOOD=crashed(50, 10), SMALL=crashed(70, 10), FALLING=crashed(50, 2), DEEPER=crashed(40, 10))
    found = find_candidates(prices, ["GOOD", "SMALL", "FALLING", "DEEPER"], S)
    assert list(found.index) == ["DEEPER", "GOOD"]      # biggest drop first


def test_candidates_must_be_quality_and_have_a_full_year_of_prices():
    new = [np.nan] * 100 + crashed(50, 10)[100:]
    prices = price_table(NEW=new, OTHER=crashed(50, 10))
    assert find_candidates(prices, ["NEW"], S).empty


# --------------------------------------------------------------- sell rules

@pytest.mark.parametrize("price, days, expected", [
    (91, 10, None),
    (89, 10, "stop loss"),
    (149, 10, None),
    (151, 10, "profit target"),
    (100, 503, None),
    (100, 504, "time limit"),
])
def test_sell_rules(price, days, expected):
    position = Position("ABC", pd.Timestamp("2020-01-01"), buy_price=100, value=1, days_held=days)
    assert reason_to_sell(position, price, S) == expected


# ----------------------------------------------------------- quality screen

def company(number, ticker, profit=(20, 20, 20), cash=20, equity=100, assets=150):
    years = pd.to_datetime(["2017-12-31", "2018-12-31", "2019-12-31"])
    return pd.DataFrame({"company_id": number, "ticker": ticker, "year_end": years, "net_income": profit,
                         "operating_cash": cash, "equity": equity, "assets": assets})


def quality_data():
    accounts = pd.concat([
        company(1, "GOOD"),
        company(2, "LOSS", profit=(20, -5, 20)),        # lost money in one of the three years
        company(3, "DEBT", assets=300),                 # shareholders own only a third
        company(4, "WEAK", profit=(5, 5, 5)),           # 5% return on shareholders' money
        company(5, "NOCASH", cash=-1),
        company(6, "TINY"),                             # too small, see the settings below
    ])
    sizes = pd.DataFrame({"company_id": range(1, 7), "date": pd.Timestamp("2019-06-30"), "public_float": [9, 8, 7, 6, 5, 1]})
    return Data(prices=None, spy=None, accounts=accounts, sizes=sizes)


def test_only_the_good_company_passes():
    assert quality_companies(quality_data(), "2020-06-30", Settings(largest_companies=5)) == ["GOOD"]


def test_accounts_are_not_used_before_they_are_public():
    # 2019 accounts count from 120 days after year end. In March only 2017 and 2018 are known: too few years
    data = quality_data()
    data.sizes["date"] = pd.Timestamp("2018-12-31")
    assert quality_companies(data, "2020-03-31", S) == []
    assert "GOOD" in quality_companies(data, "2020-04-30", S)


# ----------------------------------------------------------------- backtest

def market(days=600, seed=0):
    """Made-up data: 8 quality companies with random prices, some of which will crash."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2018-06-01", periods=days)
    tickers = [f"S{i}" for i in range(8)]
    prices = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(-0.001, 0.04, (days, 8)), axis=0)), index=dates, columns=tickers)
    spy = pd.Series(100 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, days))), index=dates)
    accounts = pd.concat([company(i, t).assign(year_end=lambda d: d["year_end"] + pd.DateOffset(years=shift))
                          for i, t in enumerate(tickers) for shift in (-3, 0)]).drop_duplicates(["company_id", "year_end"])
    sizes = pd.DataFrame([{"company_id": i, "date": pd.Timestamp(d), "public_float": 10 - i} for i in range(8) for d in ("2017-12-31", "2018-12-31", "2019-12-31")])
    return Data(prices, spy, accounts.sort_values(["company_id", "year_end"]), sizes.sort_values("date"))


def test_with_nothing_to_buy_the_model_simply_owns_spy():
    data = market()
    curve, trades = backtest(data, "2019-07-01", "2020-06-30", Settings(min_drop=0.999))
    assert trades.empty
    assert np.allclose(curve, data.spy[curve.index] / data.spy[curve.index[0]])


def test_the_future_cannot_change_the_past():
    data = market()
    cutoff = pd.Timestamp("2020-01-15")
    before, trades = backtest(data, "2019-07-01", "2020-06-30", Settings(max_positions=4))
    assert len(trades) > 0                              # otherwise this test would prove nothing
    changed = data.prices.copy()
    changed.loc[changed.index > cutoff] *= 3
    after, _ = backtest(Data(changed, data.spy, data.accounts, data.sizes), "2019-07-01", "2020-06-30", Settings(max_positions=4))
    assert np.allclose(before[:cutoff], after[:cutoff])
    assert not np.allclose(before, after)


def test_orders_fill_the_day_after_a_month_end():
    data = market()
    _, trades = backtest(data, "2019-07-01", "2020-06-30")
    calendar = data.prices.index
    assert len(trades) > 0
    for bought in trades["bought"]:
        assert is_month_end(calendar, calendar.get_loc(bought) - 1)


def test_costs_reduce_the_result():
    data = market()
    cheap, _ = backtest(data, "2019-07-01", "2020-06-30", Settings(trading_cost=0))
    costly, _ = backtest(data, "2019-07-01", "2020-06-30", Settings(trading_cost=0.01))
    assert costly.iloc[-1] < cheap.iloc[-1]
