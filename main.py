"""btc-race-24h-freq-01: a dip-buying bot for cbBTC/USDC on 1-minute bars.

Idea, in one paragraph: on a 1-minute chart Bitcoin wiggles a few basis
points around its recent mean, and buying a dip only pays when the dip has
already started to turn back up inside an uptrend -- buying a falling
knife just keeps falling. So this bot buys a dip against the trailing
13-bar mean only when three things line up: the close is at least 8 bps
below that mean, the close ticked up from the previous bar (the turn has
started), and the medium-term trend is up (the 60-bar mean sits above the
120-bar mean). Each lot is $105, carries its own take-profit, stop-loss
and expiry, and the bot keeps working all day so no single stretch of the
window decides the result.

Rules, all in integer micro-USDC / integer price units (no floats anywhere):
- Entry, primary: the latest close is at least 8 bps below the mean of
  the previous 13 closes, the close is above the previous close, and the
  60-bar mean is above the 120-bar mean (the trend gate opens -- counts as
  passed -- until 120 bars of history exist). One lot costs 105 USDC (not
  100: a 100 USDC buy fills to about 99.96 USDC after the 4 bps fee, and a
  single-lot sell of that is rejected for being below the 1 USDC minimum
  notional unless it empties the position -- 105 USDC lots always clear
  it). At most 9 lots open, and at most one new lot per bar, so entries
  spread out over the window.
- Entry fallbacks, layered across the window: if 120 bars pass with no
  filled buy, the dip bar loosens to 6 bps; after 240 bars, to 4 bps.
  Both layers still require the uptick and the trend gate -- a drought
  never buys into a falling market. As a last resort, after 480 bars
  (8 hours) with no filled buy the trend gate drops, keeping only the
  dip and the uptick, so the bot still trades at least once in a window
  that never trends up.
- Exits, per lot, checked on every bar against the lot's own fill price:
  take-profit at 50 + 10*N bps, where N is the lot's index when it filled
  (so the first lot aims at 50 bps, the ninth at 130 bps -- a staggered
  ladder that lets early lots bank small wins while later lots reach for
  more); a hard stop-loss at -200 bps; a time exit 300 bars after the
  fill, so a lot that never bounces is not held to the end of the window.
- Safety: the whole batch decision is wrapped in try/except, so one bad
  bar can never kill the run; the bot never reads the clock, the network,
  the environment or any file outside the repo, and uses no randomness at
  all -- two runs on the same bars therefore produce identical orders.

Protocol: agent-fun/bars-replay/v1, spoken through the kit's Python shim
(vendor/makefun_bars.py, copied byte-for-byte). One reply per batch,
echoing its seq; orders decided on a bar fill at the next bar's open.
A fill's fill_bar is a millisecond timestamp, not a bar index, so a lot's
age is measured from the seq of the batch that delivers the fill.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"

# --- sizing and costs (quote units are micro-USDC: 1 USDC = 1_000_000) ---
LOT_NOTIONAL = 105_000_000  # 105 USDC per lot
MAX_LOTS = 9

# --- entry: dip vs trailing mean, plus the turn and the trend ---
MEAN_BARS = 13
DIP_BPS = 8
TREND_SHORT_BARS = 60
TREND_LONG_BARS = 120
DROUGHT_BARS_2 = 120       # layer 2: loosen the dip after 120 bars with no buy
DROUGHT_DIP_BPS_2 = 6
DROUGHT_BARS_3 = 240       # layer 3: loosen further after 240 bars
DROUGHT_DIP_BPS_3 = 4
LAST_RESORT_BARS = 480     # layer 4: drop the trend gate after 480 bars
LAST_RESORT_DIP_BPS = 6

# --- exits ---
TP_BASE_BPS = 50
TP_STEP_BPS = 10
STOP_BPS = 200
TIME_EXIT_BARS = 300

# --- slippage guards (measured from the latest close we were sent) ---
BUY_SLIPPAGE_BPS = 150
SELL_SLIPPAGE_BPS = 400

# --- run state (plain lists/dicts only: deterministic, no hashing order) ---
_closes = []   # closes of CBBTC, in bar order, including the current bar
_lots = []     # open lots, oldest first: {qty, entry, bar, tp_bps}
_last_buy_seq = 0  # seq of the batch that delivered the latest lot's fill


def _apply_fills(state, batch):
    """Fold this batch's fills into the lot book before deciding anything.

    A fill's fill_bar is a millisecond timestamp, not a bar index, so a
    lot's age is measured from the seq of the batch that delivers the
    fill -- that batch's bar is the one whose open filled the order.
    """
    global _last_buy_seq
    for fill in batch.get("fills") or []:
        if fill.get("status") != "filled":
            continue
        qty = int(fill["qty"])
        if qty <= 0:
            continue
        if fill.get("side") == "buy":
            _lots.append(
                {
                    "qty": qty,
                    "entry": int(fill["price"]),
                    "bar": state.seq,
                    "tp_bps": TP_BASE_BPS + TP_STEP_BPS * len(_lots),
                }
            )
            _last_buy_seq = state.seq
        elif fill.get("side") == "sell":
            # Sells are always for one whole lot: drop the matching lot,
            # falling back to oldest-first if the quantities do not line up.
            remaining = qty
            for lot in list(_lots):
                if remaining <= 0:
                    break
                if lot["qty"] == remaining:
                    _lots.remove(lot)
                    remaining = 0
                    break
            while remaining > 0 and _lots:
                lot = _lots[0]
                if lot["qty"] <= remaining:
                    remaining -= lot["qty"]
                    _lots.pop(0)
                else:
                    lot["qty"] -= remaining
                    remaining = 0


def _mean(values):
    return sum(values) // len(values)


def _decide(state, batch):
    _apply_fills(state, batch)

    bar = None
    for candidate in batch.get("bars") or []:
        if candidate.get("symbol") == SYMBOL:
            bar = candidate
            break
    if bar is None:
        return []

    close = int(bar["c"])
    _closes.append(close)
    orders = []

    # --- exits: one sell per lot that hit its target, stop or expiry ---
    for lot in list(_lots):
        gain_bps = (close - lot["entry"]) * 10_000 // lot["entry"]
        age = state.seq - lot["bar"]
        if gain_bps >= lot["tp_bps"] or gain_bps <= -STOP_BPS or age >= TIME_EXIT_BARS:
            orders.append(
                {
                    "side": "sell",
                    "symbol": SYMBOL,
                    "qty": lot["qty"],
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                }
            )

    # --- entries: a dip, a turn, and a trend, with layered fallbacks ---
    history = _closes[:-1]  # closes before the current bar
    if (
        len(history) >= MEAN_BARS
        and len(_lots) < MAX_LOTS
        and state.cash >= LOT_NOTIONAL
        and not state.warming_up
    ):
        mean13 = _mean(history[-MEAN_BARS:])
        dip_bps = (mean13 - close) * 10_000 // mean13
        uptick = close > history[-1]
        if len(history) >= TREND_LONG_BARS:
            trend_ok = _mean(history[-TREND_SHORT_BARS:]) > _mean(history[-TREND_LONG_BARS:])
        else:
            trend_ok = True
        buy = dip_bps >= DIP_BPS and uptick and trend_ok
        drought = state.seq - _last_buy_seq
        if not buy and drought >= DROUGHT_BARS_2:
            buy = dip_bps >= DROUGHT_DIP_BPS_2 and uptick and trend_ok
        if not buy and drought >= DROUGHT_BARS_3:
            buy = dip_bps >= DROUGHT_DIP_BPS_3 and uptick and trend_ok
        if not buy and drought >= LAST_RESORT_BARS:
            buy = dip_bps >= LAST_RESORT_DIP_BPS and uptick
        if buy:
            orders.append(
                {
                    "side": "buy",
                    "symbol": SYMBOL,
                    "notional_quote_units": LOT_NOTIONAL,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                }
            )

    return orders


def on_batch(state, batch):
    """One reply per batch: never let a bad bar kill the run."""
    try:
        return _decide(state, batch)
    except Exception:
        return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
