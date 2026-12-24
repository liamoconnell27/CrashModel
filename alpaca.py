"""
A small connection to Alpaca's PAPER trading account (pretend money).

It can only reach the paper address below. There is no setting for real money.
Your keys are read from the file named .env in this folder and are only ever sent to Alpaca.
"""

import os
import re
import time
from pathlib import Path

import pandas as pd
import requests

TRADING = "https://paper-api.alpaca.markets"
PRICES = "https://data.alpaca.markets"
FINISHED = {"filled", "canceled", "expired", "rejected", "done_for_day"}


class AlpacaError(Exception):
    pass


class AlpacaUnreachable(AlpacaError):
    """No clear answer, so we cannot know whether a request went through."""


def read_settings_file(path=None):
    """Read NAME=value lines from .env. Lines starting with # are ignored."""
    path = Path(path or Path(__file__).parent / ".env")
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                name, value = line.split("=", 1)
                values[name.strip()] = value.strip().strip("\"'")
    return values


class Alpaca:
    def __init__(self, key=None, secret=None, trading=TRADING, prices=PRICES):
        saved = read_settings_file()
        key = key or os.environ.get("ALPACA_API_KEY") or saved.get("ALPACA_API_KEY", "")
        secret = secret or os.environ.get("ALPACA_SECRET_KEY") or saved.get("ALPACA_SECRET_KEY", "")
        if not key or not secret or "paste" in (key + secret).lower():
            raise AlpacaError("No keys found. Open the file .env in this folder and fill in both keys (see README, step 3).")
        self.trading, self.prices_url = trading, prices
        self.session = requests.Session()
        self.session.headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})

    # ---- talking to Alpaca

    def _ask(self, method, url, **details):
        """Send one request. Reading is retried if the service is busy. Orders are never blindly repeated."""
        attempts = 4 if method == "GET" else 1
        for attempt in range(attempts):
            last_try = attempt == attempts - 1
            try:
                answer = self.session.request(method, url, timeout=30, **details)
            except requests.RequestException as problem:
                if last_try:
                    raise AlpacaUnreachable(f"Could not reach Alpaca: {type(problem).__name__}") from None
            else:
                if answer.ok:
                    return answer.json() if answer.content else {}
                if answer.status_code == 401 or (answer.status_code == 403 and url.endswith("/v2/account")):
                    raise AlpacaError("Alpaca did not accept the keys. Check that they are the PAPER keys and were copied in full.")
                busy = answer.status_code in (429, 500, 502, 503, 504)
                if busy and last_try:
                    raise AlpacaUnreachable(f"Alpaca is busy or down ({answer.status_code}). Try again later.")
                if not busy:
                    raise AlpacaError(f"Alpaca answered {answer.status_code}: {answer.text[:200]}")
            time.sleep(2 ** attempt)

    def _get(self, path, **params):
        return self._ask("GET", self.trading + path, params=params)

    # ---- reading the account

    def account(self):
        return self._get("/v2/account")

    def clock(self):
        return self._get("/v2/clock")

    def trading_days(self, start, end):
        """Every day the market was or will be open between two dates."""
        return pd.DatetimeIndex([d["date"] for d in self._get("/v2/calendar", start=str(start)[:10], end=str(end)[:10])])

    def positions(self):
        return {p["symbol"]: p for p in self._get("/v2/positions")}

    def open_orders(self):
        return self._get("/v2/orders", status="open", limit=500)

    def last_buy(self, symbol):
        """The most recent filled buy order for a stock, or None."""
        orders = self._get("/v2/orders", status="closed", symbols=symbol, side="buy", limit=100, direction="desc")
        filled = [o for o in orders if o["symbol"] == symbol and o["side"] == "buy" and float(o["filled_qty"] or 0) > 0]
        return filled[0] if filled else None

    def asset(self, symbol):
        try:
            return self._get(f"/v2/assets/{symbol}")
        except AlpacaUnreachable:
            raise
        except AlpacaError:                               # Alpaca does not know this symbol
            return {"tradable": False, "fractionable": False}

    # ---- prices

    def closes(self, symbols, start, end, adjustment="all"):
        """
        Daily closing prices: one row per day, one column per stock.
        "all" adjusts for dividends and splits, like the prices in the backtest. "raw" is what people paid.
        """
        rows, symbols = [], sorted(set(symbols))
        for i in range(0, len(symbols), 100):
            params = {"symbols": ",".join(symbols[i:i + 100]), "timeframe": "1Day", "start": str(start)[:10], "end": str(end)[:10],
                      "adjustment": adjustment, "feed": "sip", "limit": 10000}
            while True:
                try:
                    page = self._ask("GET", self.prices_url + "/v2/stocks/bars", params=params)
                except AlpacaError as problem:
                    # One symbol Alpaca does not know must not block all the others: drop it and ask again
                    unknown = re.search(r"invalid symbol: ([\w./-]+)", str(problem))
                    asked = params["symbols"].split(",")
                    if not unknown or unknown[1] not in asked or len(asked) == 1:
                        raise
                    params["symbols"] = ",".join(x for x in asked if x != unknown[1])
                    continue
                for symbol, bars in (page.get("bars") or {}).items():
                    rows += [(bar["t"][:10], symbol, bar["c"]) for bar in bars]
                if not page.get("next_page_token"):
                    break
                params["page_token"] = page["next_page_token"]
        table = pd.DataFrame(rows, columns=["date", "symbol", "close"])
        table["date"] = pd.to_datetime(table["date"])
        return table.pivot_table(index="date", columns="symbol", values="close", aggfunc="last").reindex(columns=symbols)

    # ---- orders

    def order(self, symbol, side, order_id, dollars=None, shares=None):
        """
        Place a market order for today and wait until it is done.
        `order_id` is our own label. Alpaca refuses to use a label twice, so a repeated run cannot repeat an order.
        """
        body = {"symbol": symbol, "side": side, "type": "market", "time_in_force": "day", "client_order_id": order_id}
        body.update({"notional": f"{dollars:.2f}"} if dollars is not None else {"qty": str(shares)})
        try:
            order = self._ask("POST", self.trading + "/v2/orders", json=body)
        except AlpacaError as problem:
            order = self._find_order(order_id)            # did it arrive anyway, now or in an earlier run?
            if order is None:
                raise problem
        return self._wait(order)

    def _find_order(self, order_id):
        try:
            return self._get("/v2/orders:by_client_order_id", client_order_id=order_id)
        except AlpacaError:
            return None

    def _wait(self, order, seconds=90):
        deadline = time.monotonic() + seconds
        while order["status"] not in FINISHED and time.monotonic() < deadline:
            time.sleep(1)
            order = self._get(f"/v2/orders/{order['id']}")
        return order
