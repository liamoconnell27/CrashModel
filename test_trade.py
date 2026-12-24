"""
Tests for trade.py. They run against a small imitation of Alpaca on your own computer,
so they need no keys, no internet, and cannot place an order.   Run with: .\\crash test
"""

import json
import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlparse

import numpy as np
import pandas as pd
import pytest

import alpaca
from alpaca import Alpaca, AlpacaError
from crash_model import Settings, backtest, load_accounts, load_data
from sec_data import SecError
from trade import Stop, Trader, main

DATA = Path(__file__).parent / "data"


class FakeAlpaca:
    """Answers the same web addresses as Alpaca, with prices and a calendar we choose. Orders fill at today's close."""

    def __init__(self, prices, today, cash=100_000.0):
        self.prices, self.today, self.cash = prices, pd.Timestamp(today), cash
        self.held, self.orders, self.is_open = {}, [], True
        self.not_fractional, self.not_tradable, self.reject, self.stuck = set(), set(), set(), set()
        self.prices_end = None                                   # set a date to imitate a price feed that is behind
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, code, content):
                body = json.dumps(content).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.headers["APCA-API-KEY-ID"] != "PKTEST":
                    return self.reply(401, {"message": "unauthorized."})
                url = urlparse(self.path)
                self.reply(*fake.get(url.path, {k: v[0] for k, v in parse_qs(url.query).items()}))

            def do_POST(self):
                self.reply(*fake.new_order(json.loads(self.rfile.read(int(self.headers["Content-Length"])))))

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.address = f"http://127.0.0.1:{self.server.server_port}"

    def price(self, symbol):
        return float(self.prices.at[self.today, symbol])

    def equity(self, day=None):
        row = self.prices.loc[day or self.today]
        return self.cash + sum(quantity * float(row[symbol]) for symbol, quantity in self.held.items())

    def get(self, path, ask):
        if path == "/v2/account":
            before = self.prices.index[self.prices.index < self.today][-1]
            return 200, {"cash": f"{self.cash:.2f}", "equity": f"{self.equity():.2f}", "last_equity": f"{self.equity(before):.2f}",
                         "trading_blocked": False, "account_blocked": False}
        if path == "/v2/clock":
            return 200, {"is_open": self.is_open, "timestamp": f"{self.today:%Y-%m-%d}T10:00:00.123-05:00"}
        if path == "/v2/calendar":
            days = self.prices.index[(self.prices.index >= ask["start"]) & (self.prices.index <= ask["end"])]
            return 200, [{"date": f"{d:%Y-%m-%d}", "open": "09:30", "close": "16:00"} for d in days]
        if path == "/v2/positions":
            return 200, [{"symbol": s, "qty": f"{q:.9f}", "market_value": f"{q * self.price(s):.2f}", "current_price": str(self.price(s)),
                          "avg_entry_price": "1"} for s, q in self.held.items()]
        if path == "/v2/orders":
            if ask["status"] == "open":
                return 200, [o for o in self.orders if o["status"] == "new"]
            return 200, [o for o in reversed(self.orders) if o["symbol"] == ask["symbols"] and o["side"] == ask["side"] and o["status"] != "new"]
        if path == "/v2/orders:by_client_order_id":
            found = [o for o in self.orders if o["client_order_id"] == ask["client_order_id"]]
            return (200, found[0]) if found else (404, {"message": "order not found"})
        if path.startswith("/v2/orders/"):
            return 200, self.orders[int(path.split("/")[-1])]
        if path.startswith("/v2/assets/"):
            symbol = path.split("/")[-1]
            return 200, {"tradable": symbol not in self.not_tradable, "fractionable": symbol not in self.not_fractional}
        if path == "/v2/stocks/bars":
            return self.bars(ask)
        return 404, {"message": f"unknown address {path}"}

    def bars(self, ask):
        symbols = ask["symbols"].split(",")
        if "BAD.X" in symbols:
            return 400, {"message": "invalid symbol: BAD.X"}
        end = min(pd.Timestamp(ask["end"]), self.prices_end or pd.Timestamp.max)
        assert pd.Timestamp(ask["end"]) < self.today, "the free plan does not give today's prices"
        table = self.prices.loc[ask["start"]:end, [s for s in sorted(symbols) if s in self.prices]]
        rows = [(s, d, p) for s in table for d, p in table[s].dropna().items()]
        start, size = int(ask.get("page_token", 0)), 7000
        page = {}
        for s, d, p in rows[start:start + size]:
            page.setdefault(s, []).append({"t": f"{d:%Y-%m-%d}T05:00:00Z", "c": p})
        return 200, {"bars": page, "next_page_token": str(start + size) if start + size < len(rows) else None}

    def new_order(self, body):
        symbol, side, label = body["symbol"], body["side"], body["client_order_id"]
        if any(o["client_order_id"] == label for o in self.orders):
            return 422, {"message": "client_order_id must be unique"}
        price = self.price(symbol)
        if "notional" in body and symbol in self.not_fractional:
            return 403, {"message": f"asset {symbol} is not fractionable"}
        quantity = float(body["notional"]) / price if "notional" in body else float(body["qty"])
        if side == "buy" and quantity * price > self.cash:
            return 403, {"message": "insufficient buying power"}
        if side == "sell" and quantity > self.held.get(symbol, 0) + 1e-6:
            return 403, {"message": "insufficient qty available"}
        status = "new" if symbol in self.stuck else "rejected" if symbol in self.reject else "filled"
        order = {"id": len(self.orders), "client_order_id": label, "symbol": symbol, "side": side, "status": status, "filled_qty": "0",
                 "filled_avg_price": None, "filled_at": None}
        if status == "filled":
            change = quantity if side == "buy" else -quantity
            self.cash -= change * price
            self.held[symbol] = self.held.get(symbol, 0) + change
            if abs(self.held[symbol]) < 1e-6:
                del self.held[symbol]
            order.update(filled_qty=str(quantity), filled_avg_price=str(price), filled_at=f"{self.today:%Y-%m-%d}T15:00:01Z")
        self.orders.append(order)
        return 200, order

    def list(self):
        return [(o["side"], o["symbol"]) for o in self.orders if o["status"] == "filled"]


# ------------------------------------------------------------- a small made-up market

QUALITY = ["CRSH", "DEEP", *[f"Q{letter}" for letter in "ABCDEFGHIJ"]]
DAYS = pd.bdate_range("2024-06-03", "2026-02-27")


def market():
    """CRSH fell 50% and DEEP 60%, then both paused. The other stocks and SPY rise slowly."""
    rising = 100 * 1.0002 ** np.arange(len(DAYS))
    prices = pd.DataFrame({name: rising for name in [*QUALITY, "SPY"]}, index=DAYS)
    fall = DAYS.get_loc("2025-12-10")
    for name, left in (("CRSH", 0.5), ("DEEP", 0.4)):
        prices.loc[DAYS[fall]:, name] = 100 * left * (1 + 0.0005 * np.arange(len(DAYS) - fall))
    return prices


def accounts_for(tickers):
    years = pd.to_datetime(["2022-12-31", "2023-12-31", "2024-12-31"])
    accounts = pd.DataFrame([{"company_id": i, "company": t, "ticker": t, "year_end": y, "net_income": 20.0, "operating_cash": 25.0,
                              "equity": 100.0, "assets": 150.0} for i, t in enumerate(tickers) for y in years])
    sizes = pd.DataFrame([{"company_id": i, "date": pd.Timestamp("2024-06-30"), "public_float": 1e9 + i} for i in range(len(tickers))])
    return accounts, sizes


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Returns a function that starts the imitation and a trader connected to it."""
    monkeypatch.setattr(alpaca.time, "sleep", lambda seconds: None)
    started = []

    def start(today, prices=None, tickers=QUALITY, **options):
        fake = FakeAlpaca(market() if prices is None else prices, today)
        started.append(fake)
        options.setdefault("update_accounts", lambda *_, **__: accounts_for(tickers))
        trader = Trader(Alpaca("PKTEST", "secret", fake.address, fake.address), tmp_path, **options)
        return fake, trader

    yield start
    for fake in started:
        fake.server.shutdown()
        fake.server.server_close()


def log(trader):
    return (trader.folder / "log.txt").read_text()


# ----------------------------------------------------------------------------- tests

def test_first_run_in_the_middle_of_a_month_only_buys_spy(world):
    fake, trader = world("2025-12-22")
    trader.run()
    assert fake.list() == [("buy", "SPY")]
    assert 0 < fake.cash < 600


def test_first_day_of_a_month_buys_the_crashed_stocks_biggest_drop_first(world):
    fake, trader = world("2025-12-22")
    trader.run()
    fake.today = pd.Timestamp("2026-01-01")                          # the first weekday of January in this made-up calendar
    trader.run()
    assert fake.list() == [("buy", "SPY"), ("sell", "SPY"), ("buy", "DEEP"), ("buy", "CRSH")]
    for symbol in ("DEEP", "CRSH"):
        assert fake.held[symbol] * fake.price(symbol) == pytest.approx(fake.equity() / 20, rel=0.001)
    assert fake.cash > 0


def test_running_again_changes_nothing(world):
    fake, trader = world("2026-01-01")
    trader.run()
    before = len(fake.orders)
    trader.run()
    (trader.folder / "state.json").unlink()                          # even if the program forgets that it already bought
    trader.run()
    assert len(fake.orders) == before


def test_a_missed_first_day_is_caught_up_but_not_late_in_the_month(world):
    fake, trader = world("2026-01-06")
    trader.run()
    assert "DEEP" in fake.held
    fake, trader = world("2026-02-20")
    (trader.folder / "state.json").unlink()
    trader.run()
    assert "DEEP" not in fake.held


@pytest.mark.parametrize("change, reason", [(0.89, "stop loss"), (1.52, "profit target"), (0.95, None)])
def test_sell_rules_use_the_previous_close(world, change, reason):
    prices = market()
    move = pd.Timestamp("2026-01-15")
    bought_at = prices.at[pd.Timestamp("2026-01-01"), "DEEP"]
    prices.loc[move:, "DEEP"] = bought_at * change
    fake, trader = world("2026-01-01", prices)
    trader.run()
    fake.today = move
    trader.run()
    assert "DEEP" in fake.held                                       # today's price is not a closing price yet
    fake.today = move + pd.offsets.BDay()
    trader.run()
    assert ("DEEP" in fake.held) == (reason is None)
    assert reason is None or reason in log(trader)


def test_time_limit(world):
    fake, trader = world("2026-01-01", settings=Settings(max_days_held=5))
    trader.run()
    fake.today = pd.Timestamp("2026-01-08")                          # yesterday was the 4th day after buying
    trader.run()
    assert "DEEP" in fake.held
    fake.today = pd.Timestamp("2026-01-09")
    trader.run()
    assert "DEEP" not in fake.held


def test_closed_market_and_preview_place_no_orders(world, capsys):
    fake, trader = world("2026-01-01")
    fake.is_open = False
    trader.run()
    assert fake.orders == []
    fake, trader = world("2025-12-22", preview=True)
    (trader.folder / "data").mkdir()
    for table, name in zip(accounts_for(QUALITY), ("accounts.csv", "company_sizes.csv")):
        table.to_csv(trader.folder / "data" / name, index=False)
    trader.run()
    fake.today = pd.Timestamp("2026-01-01")
    trader.run()
    assert fake.orders == [] and "Would buy" in capsys.readouterr().out
    assert not (trader.folder / "state.json").exists() and not (trader.folder / "results.csv").exists()


def test_old_prices_stop_everything(world):
    fake, trader = world("2026-01-01")
    fake.prices_end = pd.Timestamp("2025-12-29")
    with pytest.raises(Stop, match="old prices"):
        trader.run()
    assert fake.orders == []


def test_missing_prices_stop_the_buying(world):
    prices = market().drop(columns=["QA", "QB", "QC"])
    fake, trader = world("2026-01-01", prices)
    with pytest.raises(Stop, match="incomplete"):
        trader.run()
    assert fake.orders == []


def test_when_the_sec_does_not_answer_buying_is_tried_again_the_next_day(world):
    fake, trader = world("2026-01-01")
    working = trader.update_accounts

    def broken(*_, **__):
        raise SecError("The SEC did not answer")
    trader.update_accounts = broken
    trader.run()
    assert fake.list() == [("buy", "SPY")]
    trader.update_accounts, fake.today = working, pd.Timestamp("2026-01-02")
    trader.run()
    assert {"DEEP", "CRSH"} < set(fake.held)


def test_stocks_the_program_did_not_buy_are_left_alone(world):
    prices = market()
    prices.loc["2026-01-20":, "QA"] = 10.0
    fake, trader = world("2026-01-22", prices)
    fake.held["QA"] = 5.0
    trader.run()
    assert fake.held["QA"] == 5.0 and "QA was not bought by this program" in log(trader)


def test_whole_shares_untradable_and_rejected_stocks(world):
    fake, trader = world("2026-01-01")
    fake.not_fractional = {"DEEP"}
    trader.run()
    assert fake.held["DEEP"] == math.floor(5000 / fake.price("DEEP"))

    for trouble in ("not_tradable", "reject"):
        fake, trader = world("2026-01-01")
        (trader.folder / "state.json").unlink()
        getattr(fake, trouble).add("DEEP")
        trader.run()
        assert "DEEP" not in fake.held and "CRSH" in fake.held


def test_an_order_that_hangs_stops_the_run_and_the_next_one_waits(world, monkeypatch):
    fake, trader = world("2026-01-01")
    clock = iter(range(0, 100_000, 30))
    monkeypatch.setattr(alpaca.time, "monotonic", lambda: next(clock))
    fake.stuck = {"DEEP"}
    with pytest.raises(Stop, match="taking long"):
        trader.run()
    assert "CRSH" not in fake.held
    with pytest.raises(Stop, match="still open"):
        trader.run()


def test_one_unknown_symbol_does_not_block_the_others(world):
    fake, trader = world("2026-01-01", tickers=[*QUALITY, "BAD-X"])
    trader.run()
    assert {"DEEP", "CRSH"} < set(fake.held)


def test_results_are_recorded_once_a_day(world):
    fake, trader = world("2025-12-22")
    trader.run()
    trader.run()
    fake.today = pd.Timestamp("2025-12-23")
    trader.run()
    table = pd.read_csv(trader.folder / "results.csv")
    assert list(table["date"]) == ["2025-12-19", "2025-12-22"]
    assert table["account"].iloc[0] == 100_000


def test_every_trade_is_recorded_once_with_its_reason(world):
    prices = market()
    prices.loc["2026-01-15":, "DEEP"] *= 0.8
    fake, trader = world("2026-01-01", prices)
    for day in ("2026-01-01", "2026-01-16", "2026-01-16"):
        fake.today = pd.Timestamp(day)
        trader.run()
    table = pd.read_csv(trader.folder / "paper_trades.csv")
    assert list(zip(table["side"], table["ticker"])) == fake.list()
    reason = table.set_index("order_id")["reason"]
    assert reason["crash-2026-01-buy-DEEP"].startswith("month-end buy (63% below its high, ")
    assert reason["crash-2026-01-16-sell-DEEP"].startswith("stop loss (-")


def test_keys(world, tmp_path, monkeypatch):
    fake, _ = world("2026-01-01")
    with pytest.raises(AlpacaError, match="did not accept the keys"):
        Alpaca("WRONG", "secret", fake.address, fake.address).account()
    for name in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    file = tmp_path / ".env"
    file.write_text("# my keys\nALPACA_API_KEY = PKTEST\nALPACA_SECRET_KEY=\"abc=\"\n")
    assert alpaca.read_settings_file(file) == {"ALPACA_API_KEY": "PKTEST", "ALPACA_SECRET_KEY": "abc="}
    monkeypatch.setattr(alpaca, "read_settings_file", lambda: {"ALPACA_API_KEY": "paste-your-key-here", "ALPACA_SECRET_KEY": "x"})
    with pytest.raises(AlpacaError, match="No keys found"):
        Alpaca()
    with pytest.raises(SystemExit):
        main(["run"])


def test_only_the_paper_address_is_used():
    assert alpaca.TRADING == "https://paper-api.alpaca.markets"
    for file in ("alpaca.py", "trade.py", "sec_data.py"):
        assert "https://api.alpaca" not in (Path(__file__).parent / file).read_text(encoding="utf-8")


def test_daily_runs_make_the_same_trades_as_the_backtest(world):
    """Replay seven real months, one run a day, and compare with the backtest."""
    data = load_data(DATA)
    start, end = "2020-02-24", "2020-09-30"
    _, expected = backtest(data, start, end)
    prices = pd.concat([data.prices, data.spy], axis=1).loc["2018-06-01":"2020-10-01"]
    prices.columns = [c.replace("-", ".") for c in prices.columns]
    fake, trader = world(start, prices, update_accounts=lambda *_, **__: load_accounts(DATA))
    for day in prices.loc[start:end].index:
        fake.today = day
        trader.run()
    finished = {(o["symbol"], o["filled_at"][:10]) for o in fake.orders if o["side"] == "sell" and o["symbol"] != "SPY"}
    assert len(expected) > 20
    assert finished == {(t.ticker.replace("-", "."), f"{t.sold:%Y-%m-%d}") for t in expected.itertuples()}
