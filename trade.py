"""
Runs the crash model on an Alpaca PAPER account (pretend money).

    python trade.py check      test your keys, the price data and the SEC connection. Places no orders
    python trade.py preview    show what "run" would do now. Places no orders
    python trade.py run        place today's paper orders. Meant to run once every weekday
    python trade.py status     show the account and its result against SPY

WHAT A RUN DOES
    1. Sell      any stock whose last close hit the stop loss, profit target or time limit (every day)
    2. Buy       quality stocks that crashed and stopped falling (first trading day of each month)
    3. SPY       put the leftover cash in SPY

All decisions use closing prices of the previous trading day, as in the backtest. The buying and selling
rules themselves are in crash_model.py. Running twice on the same day is safe: orders are not repeated.
"""

import json
import math
import re
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

import sec_data
from alpaca import Alpaca, AlpacaError, AlpacaUnreachable
from crash_model import Data, Position, Settings, find_candidates, load_accounts, quality_companies, reason_to_sell

HERE = Path(__file__).parent
CASH_BUFFER = 0.005          # keep 0.5% in cash, so a small price move cannot make an order fail
BUYING_WINDOW = 5            # if the first trading day of a month is missed, buy within the first five
LABEL = "crash"              # every order of this program has a label that starts with this word


class Stop(Exception):
    """Something looks wrong, so place no (more) orders today."""


class Trader:
    def __init__(self, broker, folder=HERE, settings=Settings(), preview=False, update_accounts=sec_data.update):
        self.broker, self.folder, self.s, self.preview = broker, Path(folder), settings, preview
        self.update_accounts = update_accounts

    # ------------------------------------------------------------- the daily run

    def run(self):
        self.read_account()
        if not self.clock["is_open"] and not self.preview:
            self.say("The market is closed, so there is nothing to do.")
            return
        if self.broker.open_orders():
            raise Stop("Some orders are still open at Alpaca. Waiting until they are finished.")
        if self.preview:
            self.say("PREVIEW: no orders will be placed.")
        self.say(f"Account: ${self.equity:,.0f}. Deciding on closing prices of {self.previous:%Y-%m-%d}.")
        self.record_result()
        sold = self.sell_stocks()
        try:
            self.buy_stocks(sold)
        except (sec_data.SecError, OSError) as problem:
            self.say(f"No stocks bought: {problem}. The next run will try again.")
        self.put_cash_in_spy()
        self.say("Done.")

    def read_account(self):
        account = self.broker.account()
        if account.get("trading_blocked") or account.get("account_blocked"):
            raise Stop("Alpaca has blocked trading on this account. Look at the Alpaca website for the reason.")
        self.cash, self.equity = float(account["cash"]), float(account["equity"])
        self.last_equity = float(account["last_equity"])
        self.positions = self.broker.positions()
        self.clock = self.broker.clock()
        self.today = pd.Timestamp(self.clock["timestamp"][:10])              # the date in New York
        self.days = self.broker.trading_days(self.today - pd.Timedelta(days=1200), self.today)
        self.previous = self.days[self.days < self.today][-1]

    # ------------------------------------------------------------------ 1. sell

    def sell_stocks(self):
        """Check every stock against the sell rules. Returns the symbols that were sold."""
        stocks = [symbol for symbol in self.positions if symbol != "SPY"]
        bought = {}
        for symbol in stocks:
            order = self.broker.last_buy(symbol)
            if order is None or not order["client_order_id"].startswith(LABEL + "-"):
                self.say(f"WARNING: {symbol} was not bought by this program, so it is left alone. Look after it yourself.")
            else:
                bought[symbol] = order
        if not bought:
            return set()

        first_day = min(order["filled_at"][:10] for order in bought.values())
        adjusted = self.broker.closes([*bought, "SPY"], first_day, self.previous)
        paid = self.broker.closes(list(bought), first_day, self.previous, adjustment="raw")
        if pd.Timestamp(first_day) < self.today:
            self.check_prices_are_fresh(adjusted["SPY"])

        sold = set()
        for symbol, order in bought.items():
            day = pd.Timestamp(order["filled_at"][:10])
            if day >= self.today:
                continue                                                     # bought today, nothing to judge yet
            if not {day, self.previous} <= set(adjusted[symbol].dropna().index) or day not in paid.index:
                self.say(f"WARNING: no recent price for {symbol}, so it is left alone. It may have been taken over or halted.")
                continue
            # Growth since the close of the buying day includes dividends and splits.
            # The second part adds the move between the price we paid and that close.
            fill = float(order["filled_avg_price"])
            growth = adjusted.at[self.previous, symbol] / adjusted.at[day, symbol] * paid.at[day, symbol] / fill
            held = int(((self.days > day) & (self.days <= self.previous)).sum())
            reason = reason_to_sell(Position(symbol, day, 1.0, growth, held), growth, self.s)
            if reason:
                self.say(f"{symbol}: {growth - 1:+.1%} after {held} trading days, {reason}.")
                if self.sell(symbol, f"{reason} ({growth - 1:+.1%} at the close of {self.previous:%Y-%m-%d})"):
                    sold.add(symbol)
        return sold

    # ------------------------------------------------------------------- 2. buy

    def buy_stocks(self, sold):
        """Once a month: buy the stocks that passed on the last trading day of the previous month."""
        month = f"{self.today:%Y-%m}"
        days_this_month = self.days[(self.days >= self.today.replace(day=1)) & (self.days <= self.today)]
        due = 1 <= len(days_this_month) <= BUYING_WINDOW and self.read_state().get("last_buy_month") != month
        if not due:
            if self.preview:
                self.show_candidates()
            return

        decided_on = self.days[self.days < self.today.replace(day=1)][-1]
        month_end = decided_on + pd.offsets.MonthEnd(0)
        if self.preview:
            accounts, sizes = load_accounts(self.folder / "data")
        else:
            accounts, sizes = self.update_accounts(month_end, self.folder / "data", settings=self.s, say=self.say)
        candidates = self.candidates(accounts, sizes, decided_on, month_end)
        self.say(f"{len(candidates)} stocks passed on {decided_on:%Y-%m-%d}: {', '.join(candidates.index) or 'none'}")

        free = self.s.max_positions - len([symbol for symbol in self.positions if symbol != "SPY"])
        chosen = []
        for symbol in candidates.index:
            if len(chosen) >= free:
                break
            if symbol in self.positions or symbol in sold:
                continue
            asset = self.broker.asset(symbol)
            if asset.get("tradable"):
                chosen.append((symbol, asset.get("fractionable", False)))
            else:
                self.say(f"{symbol} cannot be traded at Alpaca. Skipped.")

        if chosen:
            amount, buffer = self.equity / self.s.max_positions, self.equity * CASH_BUFFER
            self.free_up_cash(amount * len(chosen) + buffer)
            last = self.broker.closes([symbol for symbol, _ in chosen], self.previous, self.previous, adjustment="raw")
            for symbol, fractional in chosen:
                dollars = min(amount, self.cash - buffer / 2)
                if dollars < 1:
                    self.say("The money is used up.")
                    break
                signal = candidates.loc[symbol]
                reason = f"month-end buy ({signal['drop']:.0%} below its high, {signal['days_since_low']:.0f} days since the low)"
                self.buy(symbol, dollars, f"{LABEL}-{month}-buy-{symbol}", reason, None if fractional else last[symbol].iloc[-1])
        if not self.preview:
            self.write_state({"last_buy_month": month})

    def candidates(self, accounts, sizes, decided_on, published_by):
        """The quality screen and the crash signal, on Alpaca's prices."""
        tickers = quality_companies(Data(None, None, accounts, sizes), published_by, self.s)
        symbols = [t.replace("-", ".") for t in tickers]
        symbols = [t for t in symbols if re.fullmatch(r"[A-Z]{1,5}(\.[A-Z]{1,2})?", t)]
        prices = self.broker.closes([*symbols, "SPY"], decided_on - pd.Timedelta(days=400), decided_on)
        prices = prices[prices["SPY"].notna()]
        self.check_prices_are_fresh(prices["SPY"], decided_on)
        share = prices.iloc[-1].notna().mean()
        if share < 0.9:
            raise Stop(f"Prices are missing for {1 - share:.0%} of the stocks. Not buying on incomplete data.")
        return find_candidates(prices, symbols, self.s)

    def show_candidates(self):
        """For the preview on ordinary days."""
        found = self.candidates(*load_accounts(self.folder / "data"), self.previous, self.previous)
        self.say("Today is not the monthly buying day. "
                 f"For information, stocks that pass right now: {', '.join(found.index) or 'none'}")

    def free_up_cash(self, needed):
        """Sell just enough SPY to have `needed` dollars of cash."""
        spy = self.positions.get("SPY")
        short = needed - self.cash
        if spy is None or short < 1:
            return
        nearly_all = short > 0.98 * float(spy["market_value"])
        if not self.sell("SPY", "cash to buy stocks", None if nearly_all else short):
            raise Stop("SPY could not be sold to pay for the stocks. The next run will try again.")

    # ------------------------------------------------------------------- 3. SPY

    def put_cash_in_spy(self):
        spare = self.cash - self.equity * CASH_BUFFER
        if spare >= max(1, self.equity * CASH_BUFFER):
            self.buy("SPY", spare, f"{LABEL}-{self.today:%Y-%m-%d}-buy-SPY", "leftover cash")

    # ------------------------------------------------------------------- orders

    def buy(self, symbol, dollars, label, reason, whole_share_price=None):
        dollars, shares = math.floor(dollars * 100) / 100, None
        if whole_share_price is not None:                                    # this stock cannot be bought in fractions
            shares = math.floor(dollars / whole_share_price) if whole_share_price > 0 else 0
            if shares < 1:
                self.say(f"One share of {symbol} costs more than ${dollars:,.0f}. Skipped.")
                return False
            dollars = None
        if self.preview:
            self.say(f"Would buy {f'${dollars:,.0f} of' if shares is None else f'{shares} shares of'} {symbol}")
            self.cash -= dollars if shares is None else shares * whole_share_price
            return True
        return self.place(symbol, "buy", label, reason, dollars, shares)

    def sell(self, symbol, reason, dollars=None):
        """Sell the whole position, or only `dollars` of it."""
        position = self.positions[symbol]
        if self.preview:
            self.say(f"Would sell {f'${dollars:,.0f}' if dollars else 'all'} of {symbol}")
            self.cash += dollars or float(position["market_value"])
            if not dollars:
                del self.positions[symbol]
            return True
        label = f"{LABEL}-{self.today:%Y-%m-%d}-sell-{symbol}"
        return self.place(symbol, "sell", label, reason, dollars, None if dollars else position["qty"])

    def place(self, symbol, side, label, reason, dollars, shares):
        """Place one order and wait for it. Returns True if it was filled."""
        try:
            order = self.broker.order(symbol, side, label, dollars=dollars, shares=shares)
        except AlpacaUnreachable:
            raise                                                            # unclear what happened, so stop here
        except AlpacaError as problem:
            self.say(f"WARNING: the order to {side} {symbol} was not accepted. {problem}")
            return False
        if order["status"] not in ("filled", "canceled", "expired", "rejected", "done_for_day"):
            raise Stop(f"The order to {side} {symbol} is taking long. Stopping here. The next run continues.")
        filled = float(order["filled_qty"] or 0)
        if filled:
            price = float(order["filled_avg_price"])
            self.say(f"{'Bought' if side == 'buy' else 'Sold'} {filled:g} {symbol} at ${price:,.2f}")
            self.record_trade(symbol, side, filled, price, reason, label)
        else:
            self.say(f"WARNING: the order to {side} {symbol} was {order['status']}.")
        self.cash = float(self.broker.account()["cash"])
        self.positions = self.broker.positions()
        return order["status"] == "filled"

    # ------------------------------------------------------- checks and records

    def check_prices_are_fresh(self, spy, day=None):
        day = day or self.previous
        last = spy.dropna().index.max()
        if last != day:
            raise Stop(f"The newest price is from {last:%Y-%m-%d} instead of {day:%Y-%m-%d}. Not trading on old prices.")

    def read_state(self):
        file = self.folder / "state.json"
        return json.loads(file.read_text()) if file.exists() else {}

    def write_state(self, state):
        (self.folder / "state.json").write_text(json.dumps(state))

    def record_result(self):
        """Add yesterday's closing value of the account, and SPY's price, to results.csv."""
        if self.preview:
            return
        spy = self.broker.closes(["SPY"], self.previous - pd.Timedelta(days=7), self.previous, adjustment="raw")["SPY"]
        self.check_prices_are_fresh(spy)
        file, day = self.folder / "results.csv", f"{self.previous:%Y-%m-%d}"
        try:
            lines = file.read_text().splitlines() if file.exists() else ["date,account,spy"]
            if lines[-1].split(",")[0] < day or len(lines) == 1:
                file.write_text("\n".join([*lines, f"{day},{self.last_equity:.2f},{spy.iloc[-1]:.2f}"]) + "\n")
        except OSError:
            self.say("WARNING: could not write results.csv. Is it open in Excel?")

    def record_trade(self, symbol, side, shares, price, reason, label):
        """Add one line to paper_trades.csv, so you can always see why something was bought or sold."""
        file = self.folder / "paper_trades.csv"
        try:
            lines = file.read_text().splitlines() if file.exists() else ["date,ticker,side,shares,price,amount,reason,order_id"]
            if not any(line.endswith("," + label) for line in lines):
                line = f'{self.today:%Y-%m-%d},{symbol},{side},{shares:g},{price:.2f},{shares * price:.2f},"{reason}",{label}'
                file.write_text("\n".join([*lines, line]) + "\n")
        except OSError:
            self.say("WARNING: could not write paper_trades.csv. Is it open in Excel?")

    def say(self, message):
        print(message, flush=True)
        if not self.preview:
            try:
                with open(self.folder / "log.txt", "a", encoding="utf-8") as log:
                    log.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {message}\n")
            except OSError:
                pass                                                         # never let the log stop a trade

    # ---------------------------------------------------------- other commands

    def check(self):
        self.preview = True                                                  # makes sure nothing is ordered
        self.read_account()
        self.say(f"Keys:    OK. Paper account with ${self.equity:,.2f}, of which ${self.cash:,.2f} in cash")
        self.say(f"Market:  {'open' if self.clock['is_open'] else 'closed'} now")
        spy = self.broker.closes(["SPY"], self.previous - pd.Timedelta(days=7), self.previous)["SPY"]
        self.check_prices_are_fresh(spy)
        self.say(f"Prices:  OK. SPY closed at ${spy.iloc[-1]:,.2f} on {self.previous:%Y-%m-%d}")
        if not sec_data.Sec().ticker(320193):
            raise Stop("The SEC did not give the expected answer. Try again later.")
        self.say("SEC:     OK")
        others = [symbol for symbol in self.positions if symbol != "SPY"
                  and not ((self.broker.last_buy(symbol) or {}).get("client_order_id", "").startswith(LABEL + "-"))]
        if others:
            self.say(f"NOTE: this account already holds {', '.join(others)}. A fresh paper account gives a cleaner test.")
        self.say("Everything works. No orders were placed.")

    def status(self):
        self.preview = True
        self.read_account()
        self.say(f"Account ${self.equity:,.2f}, cash ${self.cash:,.2f}")
        for symbol, p in sorted(self.positions.items()):
            self.say(f"  {symbol:6} ${float(p['market_value']):>10,.0f}   {float(p['current_price']) / float(p['avg_entry_price']) - 1:+.1%}")
        file = self.folder / "results.csv"
        if file.exists() and len(table := pd.read_csv(file)) > 1:
            gain = table[["account", "spy"]].iloc[-1] / table[["account", "spy"]].iloc[0] - 1
            self.say(f"From {table['date'].iloc[0]} to {table['date'].iloc[-1]}: account {gain['account']:+.1%}, "
                     f"SPY {gain['spy']:+.1%} (both without dividends)")


def main(arguments):
    command = arguments[0] if arguments else ""
    if command not in ("check", "preview", "run", "status"):
        sys.exit("Use: python trade.py check | preview | run | status")
    trader = None
    try:
        trader = Trader(Alpaca(), preview=command != "run")
        trader.run() if command in ("run", "preview") else getattr(trader, command)()
    except (Stop, AlpacaError, sec_data.SecError) as problem:
        (trader.say if trader else print)(f"STOPPED: {problem}")
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
