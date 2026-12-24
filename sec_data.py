"""
Keeps the company accounts up to date, from the SEC's free filings.

Run once a month by trade.py, just before buying. It takes a minute or two.
It adds new yearly reports to data/accounts.csv and data/company_sizes.csv. Rows already there are not changed.
"""

import os
import time
from pathlib import Path

import pandas as pd
import requests

from alpaca import read_settings_file
from crash_model import Data, Settings, load_accounts, quality_table

ADDRESS = "https://data.sec.gov"
# The SEC files each figure under a tag. Some companies use the second one.
TAGS = {
    "net_income": ["NetIncomeLoss", "ProfitLoss"],
    "operating_cash": ["NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"],
    "equity": ["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"],
    "assets": ["Assets"],
}


class SecError(Exception):
    pass


class Sec:
    def __init__(self, address=ADDRESS):
        contact = read_settings_file().get("SEC_CONTACT", "")
        self.address, self.session = address, requests.Session()
        self.session.headers["User-Agent"] = f"crash-model personal research {contact}".strip()

    def get(self, path):
        for attempt in range(4):
            try:
                answer = self.session.get(self.address + path, timeout=60)
            except requests.RequestException:
                answer = None
            if answer is not None and answer.status_code == 404:
                return None                                       # nothing filed for that period yet
            if answer is not None and answer.ok:
                time.sleep(0.15)                                  # stay well under the SEC's speed limit
                return answer.json()
            time.sleep(3 * (attempt + 1))
        raise SecError(f"The SEC did not answer for {path}")

    def figures(self, tag, periods, taxonomy="us-gaap"):
        """One figure for every company, for each period."""
        found = []
        for period in periods:
            answer = self.get(f"/api/xbrl/frames/{taxonomy}/{tag}/USD/{period}.json")
            if answer:
                found.append(pd.DataFrame(answer["data"])[["cik", "entityName", "end", "val"]])
        table = pd.concat(found) if found else pd.DataFrame(columns=["cik", "entityName", "end", "val"])
        table["end"] = pd.to_datetime(table["end"])
        return table

    def ticker(self, company_id):
        answer = self.get(f"/submissions/CIK{int(company_id):010d}.json")
        return ((answer or {}).get("tickers") or [""])[0]


def update(today, folder="data", sec=None, settings=Settings(), say=print):
    """Fetch recent filings, merge them into the saved files, and return the accounts and sizes."""
    folder, sec, today = Path(folder), sec or Sec(), pd.Timestamp(today)
    accounts, sizes = load_accounts(folder)
    years = [f"CY{y}" for y in range(today.year - 4, today.year + 1)]
    quarters = [f"CY{y}Q{q}I" for y in range(today.year - 4, today.year + 1) for q in (1, 2, 3, 4)
                if pd.Timestamp(y, 3 * q - 2, 1) <= today]

    say("Reading company sizes from the SEC...")
    new_sizes = sec.figures("EntityPublicFloat", quarters, "dei").rename(columns={"cik": "company_id", "end": "date", "val": "public_float"})
    new_sizes = new_sizes[(new_sizes["public_float"] > 0) & (new_sizes["public_float"] < 4e12)]
    known = sizes.set_index(["company_id", "date"]).index
    new_sizes = new_sizes[~pd.MultiIndex.from_frame(new_sizes[["company_id", "date"]]).isin(known)]
    sizes = drop_typing_errors(pd.concat([sizes, new_sizes[sizes.columns]]).drop_duplicates(["company_id", "date"]))

    say("Reading yearly accounts from the SEC...")
    new = None
    for name, tags in TAGS.items():
        periods = years if name in ("net_income", "operating_cash") else quarters
        table = pd.concat([sec.figures(tag, periods) for tag in tags]).drop_duplicates(["cik", "end"]).rename(columns={"val": name})
        new = table if new is None else new.merge(table[["cik", "end", name]], on=["cik", "end"], how="left")
    new = new.rename(columns={"cik": "company_id", "entityName": "company", "end": "year_end"})

    # Companies too small to ever qualify would only slow things down
    latest_size = sizes.sort_values("date").groupby("company_id")["public_float"].last()
    large = set(latest_size.nlargest(2 * settings.largest_companies).index) | set(accounts["company_id"])
    new = new[new["company_id"].isin(large)].assign(ticker="")
    accounts = pd.concat([accounts, new[accounts.columns]]).drop_duplicates(["company_id", "year_end"]).sort_values(["company_id", "year_end"])
    gap = accounts.groupby("company_id")["year_end"].diff().dt.days
    accounts = accounts[gap.isna() | (gap > 300)].reset_index(drop=True)      # one report a year

    say("Looking up the stock symbols of the quality companies...")
    passing = quality_table(Data(None, None, accounts, sizes.sort_values("date")), today, settings)
    if len(passing) < 40:
        raise SecError(f"Only {len(passing)} companies passed the quality test, where about 130 is normal. The SEC data looks incomplete.")
    symbols = {company: sec.ticker(company) for company in passing.index}
    symbols = {company: symbol for company, symbol in symbols.items() if symbol}      # no answer: keep the saved symbol
    current = accounts["company_id"].map(symbols)
    accounts["ticker"] = current.where(current.notna(), accounts["ticker"])

    for table, name in ((accounts, "accounts.csv"), (sizes, "company_sizes.csv")):
        table.to_csv(folder / (name + ".new"), index=False)            # write fully first, then swap in
        os.replace(folder / (name + ".new"), folder / name)
    say(f"{len(passing)} companies pass the quality test")
    return accounts, sizes.sort_values("date")


def drop_typing_errors(sizes):
    """Some filings give a size thousands of times too big. Drop any that is 50 times the ones around it."""
    sizes = sizes.sort_values(["company_id", "date"])
    by_company = sizes.groupby("company_id")["public_float"]
    before, after = by_company.shift(1), by_company.shift(-1)
    wrong = (sizes["public_float"] > 50 * before) & ((sizes["public_float"] > 50 * after) | after.isna())
    return sizes[~wrong]
