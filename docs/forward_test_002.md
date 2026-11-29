# Forward test 002: Setup 1 (NY Open Sweep + iFVG) on the MT5 demo account

**Status: pre-registered 2026-11-29, before any forward trade. After the start commit, nothing in this file changes
except the "Start" and "Result" sections. If a rule turns out to be unworkable, the test is stopped and a new
pre-registration is written; this one is never edited to fit.**

## Why

Setup 1 was the only one of the three personal playbooks close to breakeven in the full test
(docs/my_playbooks_results.md): −0.02R a trade over 2004-2026 and +0.25R over the 23 holdout trades from November
2024. Neither is evidence of an edge. A forward test adds trades nobody could have fitted. It also checks that the
rules can be traded live as backtested: the same signals, fills and exits.

## What runs: exactly the backtested rules

- The rules are docs/my_playbooks.md, Setup 1, as confirmed on 2026-11-28, including the global rules:
  - one trade a day;
  - the H1 ADX filter;
  - news and spread filters;
  - breakeven at 1R;
  - the 17:00 New York exit.
- The code is the backtest's own code. `playbooks.setups.setup1` finds the signal, the stop and the target rule.
  Nothing is re-implemented.
- At the start, the runner records a fingerprint of `playbooks/setups.py` and `playbooks/primitives.py`. If either
  file changes afterwards, no new entry is placed and the dashboard shows an alert until the code is restored.
  Setup 1's parameters are not tuned during later research.
- Bars:
  - signals come from closed M5 bars of the demo account's own XAUUSDm feed;
  - history is the warehouse plus the broker's M1 bars, built into every timeframe with the warehouse's own
    aggregation;
  - each scan uses the last 120 days of bars closed by that candle's close.
- News filter:
  - FOMC decisions come from the Federal Reserve calendar.
  - Past payrolls and CPI releases come from ALFRED, as in the backtest.
  - Future releases come from the BLS schedules read on 2026-11-29, which run to December 2027. The dates are
    copied into `forward/ft002.py`.
  - From 2028, a day is skipped (`no_news_schedule`) until the new year's BLS dates are added. Adding them is a
    data update recorded in git, not a rule change.

**Check before the start.** On the 40 most recent backtest signal days, the live path gave the identical signal:
same candle, side, stop and target level. With bars only up to one candle earlier, there was no signal on any of
them. On 60 backtest no-trade days, the live path found no signal either.
(`python -m quantresearch.forward.ft002 verify`)

## Execution

- **Account:** the Exness MT5 demo account, symbol XAUUSDm. It is shared with forward test 001, but kept separate:
  - magic number **880102** and comment `fwd2:ny_sweep_ifvg`;
  - its own journal, audit and risk state (data/app/forward_002_*.sqlite);
  - its own equity (the starting equity plus this test's own closed and open P&L);
  - it sees only positions carrying its own magic number.

  Forward test 001 sees only its own positions too (amendment of 2026-11-29 in forward_test_001.md).
- **Entry:** a market order sent as soon as the M5 signal candle has closed and its bars are in. That is the next
  minute's open in the backtest: the ask for buys, the bid for sells.
  - An entry seen more than **90 seconds** after its candle closed is missed (`late`), not chased.
  - The day's first signal is the only one, taken or not.
- **Stop:** the signal's stop, sent with the order so the position is protected at the broker.
- **Target:** computed from the actual fill, as `setups.simulate` does: the nearest opposing liquidity level if it
  is at least 2R from the fill, otherwise 2R. It is sent with the order, and reset if the fill moved it.
- **Breakeven:** once a closed M1 bar since the fill has reached the fill plus 1R (on the bid for longs, the ask for
  shorts), the stop is moved to the fill. If price is already back through the fill by then, the trade is closed at
  market, as the backtest exits at the next bar's open.
- **17:00 exit:** any trade still open at **16:59:30** New York is closed at market. The backtest closes at the
  16:59 bar's close. The broker's daily gold break starts at 17:00.
- **Sizing:** **0.5%** of this test's equity at risk, from the distance between the reference price and the stop,
  rounded down to 0.01 lots.
- **Risk engine:** its own instance, with these limits:
  - 0.5% per trade;
  - 1 position;
  - 1 entry a day;
  - 2% daily loss lockout;
  - 10% drawdown stop;
  - spread limit $1.50 and slippage limit $1.00;
  - stop at most 5% of price;
  - H1 ATR at most 3% of price;
  - minimum reward-to-risk 1.95, so rounding never rejects an exact 2R;
  - the existing FOMC blackout, 15 minutes either side (inside the setup's own 30 minutes);
  - at most 50 lots per order and in total.

  The lot caps are high because Setup 1's stops are tight. At $1M equity, the 2025-26 median stop of $17 needs
  about 3 lots, and the narrowest 5% of stops need about 8 lots. The money at risk stays 0.5% of equity per trade.
- **Starting equity:** at least $50,000.

## Hard safety guard

The guard is the same as forward test 001's: `DemoOnlyMt5Broker`.
- Before every order, close, modification and cancel, it reads `account_info().trade_mode` from MT5.
- Orders are sent only when MT5 reports `ACCOUNT_TRADE_MODE_DEMO`. A real or contest account, or a failed read,
  means the order is refused and `forward_test_real_account_refused` is audited. The test then pauses and shows a
  red alert until a person clears it.
- `QR_LIVE_ENABLED` plays no part, and the live trading path is unchanged.
- Tests prove that real, contest and unknown accounts get no order.

## What is recorded

**Every signal:**
- the candle time, side, reference close, stop, target rule and level;
- the setup context: the swept level, the zone, the trigger;
- how many seconds after the close it was seen.

**Every order and fill:**
- lots, the reference price, the fill price;
- the spread at the fill and the slippage.

**Every exit:**
- the reason: stop, breakeven, target or time_1700;
- the price and time;
- R, which is the money result (with commission and swap) over the money at risk at the fill.

**Every day without a trade, with why:**
- choppy (H1 ADX below 20);
- no setup;
- filtered by news or spread;
- no news schedule.

**Every missed signal, with why:**
- `late` (more than 90 seconds after the close);
- `not_running` (the runner was off during the window);
- `no_data` (the candle's bars did not arrive);
- `risk_rejected` (a lockout or limit, with the risk engine's reasons);
- `order_failed`, `broker_unavailable`, `paused`, `below_min_lot`, `stop_wrong_side`.

**The backtest on the same days.** Each hour, the backtest's code (`setup1` plus `simulate`, the M1 bid/ask
simulation) runs on the same bars for every weekday since the start. That shows which days it would have traded
and its R. The dashboard compares the two.

## Holding up or failing (decided now, before any trade)

R per trade after real costs, from the demo fills and exits. For reference, the backtest gave **−0.02R** over the
full history and **+0.25R** over the last two years. Setup 1 traded about 15 times a year in the backtest, so 30
trades take about two years and 60 trades about four.

**What 30 or 60 trades can show.** In the backtest, one trade's R has a standard deviation of 1.07. So the
average of 30 trades has a standard error of about 0.20R, and of 60 trades about 0.14R.

Resampling the backtest's own trades (true average −0.02R) gives:

| Result | Chance with no edge (−0.02R) | Chance with a +0.25R edge |
|---|---:|---:|
| Average of 30 trades at or below −0.20R | 19% | 1% |
| Average of 30 trades at or above +0.10R | 26% | 77% |
| Average of 60 trades at or above +0.15R | about 11% | about 76% |

**Execution check ("fidelity").** It is measured once the backtest replay has traded at least 10 days on which the
runner was on. It passes if:
- the live test traded at least **80%** of those days, in the same direction;
- the live R is, on average, no worse than the replay's R by more than **−0.15R** a trade.

**At any time:** a drawdown of **20R** from the peak (10% of equity at 0.5% risk) means **failing**, and the test
stops. The risk engine's 10% drawdown stop also halts entries.

**After 30 closed trades:**
- **Failing**, and the test stops, if the average is **−0.20R** or worse, or if the execution check fails.
- **Holding up so far** if the average is **+0.10R** or better. The test continues to 60 trades, because 30
  trades cannot separate an edge from luck.
- Otherwise **inconclusive**, and the test continues to 60 trades.

**After 60 closed trades:**
- **Holding up** if all of these hold:
  - the average is **+0.15R** or better;
  - the total R is above zero;
  - the execution check has not failed.
- Otherwise **failing**.

Even "holding up" at 60 trades carries about an 11% chance of luck. It would justify more forward testing, not
real money.

**Time limit:** if 60 closed trades have not been reached within **five years** of the start, the test is
**failing**.

The result is frozen in the journal when it is reached, and recorded below.

## Start

Started 2026-11-29T09:22:03.116090+00:00 UTC from commit 6f1c9d45ea8a, rule code fingerprint 3997a35ae159, starting equity 1,000,000.00 XAUUSDm on ExnessKE-MT5Trial10.

## Result

(Filled in when decided.)
