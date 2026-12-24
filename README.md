# Crash model: paper trading with Alpaca

This program runs the crash model on an Alpaca **paper** account, which uses pretend money. It has no setting for real money.

Every weekday it checks whether any stock should be sold. On the first trading day of each month it also looks for stocks to buy. All other money stays in SPY.

## Set it up (about 15 minutes, once)

**1. Install two programs**
- Python 3.11 or newer: https://www.python.org/downloads/. If the installer offers "Add python.exe to PATH", tick it.
- VS Code: https://code.visualstudio.com/

**2. Open this folder in VS Code**
- Right-click the zip file, choose *Extract All*, and pick a place outside OneDrive, such as `C:\crash`.
- In VS Code choose *File > Open Folder* and pick the `crash-trader` folder that contains this README. Click *Yes, I trust the authors*.
- Choose *Terminal > New Terminal*. A command line opens at the bottom. Type this and press Enter:

```
.\setup
```

If Windows shows a security warning, that is because the files were downloaded. Choose to run it.

**3. Add your keys**
- Sign in at https://app.alpaca.markets and switch to the **Paper** account (top left).
- On the overview page find *API Keys* and generate a pair. The secret is shown only once.
- In VS Code open the file `.env`, paste the two keys after the `=` signs, and save with Ctrl+S.
- Keep this file to yourself. Do not paste the keys into a chat.

Use a fresh paper account that holds no stocks. The program will not touch stocks it did not buy, but it does buy and sell SPY.

**4. Test it, without placing orders**

```
.\crash check
.\crash preview
```

`check` tests your keys, the prices and the SEC connection. `preview` shows what a run would do now.

**5. Start**

```
.\crash run
```

This places paper orders, so the market must be open (9:30 to 16:00 New York time, on weekdays). You can see the orders on the Alpaca website. Outside the first five trading days of a month, the first run only buys SPY.

**6. Let Windows run it every day**

```
.\crash schedule
```

Windows then runs it on weekdays at 10:00 and 14:00 in your computer's time. If you are not in the New York time zone, change the times in `schedule.ps1` so that they fall inside market hours. A small window appears for a moment during a run. To stop the daily runs, type `.\crash unschedule`.

VS Code does not need to be open. The computer must be on or asleep, and you must be signed in to Windows. If a day is missed, sells happen on the next run, a bit later than planned. Monthly buying is caught up within the first five trading days.

## Commands

| Type | What it does | Orders? |
|---|---|---|
| `.\crash check` | Tests all connections | No |
| `.\crash preview` | Shows what a run would do now | No |
| `.\crash run` | Does today's trading | **Yes, paper** |
| `.\crash status` | Shows the account and its result against SPY | No |
| `.\crash backtest` | Replays 2018 to 2026 | No |
| `.\crash test` | Runs the 37 automatic tests | No |
| `.\crash schedule` / `unschedule` | Switches the daily run on or off | |

## The rules

- **Quality:** a profit in each of the last three years, cash coming in from the business, at least half of the assets owned by shareholders, a 10% return on their money, and among the 1,000 largest companies.
- **Buy:** at least 40% below the one-year high, with no new low for five trading days. Up to 20 stocks, 5% of the account in each.
- **Sell:** at a 10% loss, a 50% gain, or after 504 trading days (about two years). This is checked every trading day.

You can change these numbers in `Settings` at the top of `crash_model.py`. The backtest and the paper trading both use them.

## Files

| File | Purpose |
|---|---|
| `crash_model.py` | The rules and the backtest |
| `trade.py` | The daily run |
| `alpaca.py` | The connection to Alpaca |
| `sec_data.py` | Adds new company accounts once a month, from free SEC filings |
| `log.txt` | Appears after the first run: everything the program did |
| `paper_trades.csv` | Appears after the first trade: every trade and the reason for it |
| `results.csv` | Appears after the first run: daily value of the account, and SPY's price |

## When it stops by itself

The program places no orders when prices are out of date, when earlier orders are still open, or when Alpaca gives no clear answer. It writes the reason to `log.txt` and tries again on the next run. Look at `log.txt` once a week.

To start over with a new paper account, put the new keys in `.env` and delete `state.json`, `results.csv` and `paper_trades.csv`.

## What to keep in mind

- **Not proven.** In the 2018 to 2026 backtest the model made 16.2% a year against 13.5% for SPY. Most of that lead came in 2026, and it could be luck. The data also lacks some companies that went out of business, which flatters the result. Paper trading is the next honest test, and it needs at least a year.
- **The stop loss is not a guarantee.** It uses the last closing price and sells the next morning. After bad news overnight, the loss can be far more than 10%.
- **Paper trading is kinder than reality.** Orders always fill at a good price. Alpaca's paper account also pays no dividends, so `status` compares it with SPY without dividends.
- **Takeovers.** If a company is bought or changes its symbol, the program may not recognize it. It then leaves the stock alone and writes a warning.
