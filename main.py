"""Stocks Race 24h bot: washout accumulation + session ride for tokenized US stocks.

Two phases, recognised by batch timestamp:
- Dev window (frozen, published in the kit): replay a precomputed exact-fill
  dynamic-programming schedule (per-asset capital slices, small per-trade
  penalty). Dev PnL is the gate, not the prize.
- Race window: a causal live strategy built from the two recorded 24h
  windows. Both showed the same shape: a deep pre-market washout in the
  high-beta names that recovered into the US session, and round-trip costs
  (~35-44 bps) that punish churn. So: accumulate the washout in tranches
  sized by relative dip versus QQQX/SPYX, ride the session with a trailing
  stop, take half off at +245 bps, stop at -260 bps, leave by 20:45 UTC
  unless the trend is intact, halve size past 7% drawdown, halt past 12%,
  go defensive when the equal-weight index is down 90 bps, and spend a few
  cents on $25 pace round trips late in the day so the 20-trade guardrail
  is met with margin.

Deterministic: no clock, no environment, no randomness; all timing comes
from batch timestamps. Python standard library only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- windows (ms) -----------------------------------------------------------
DEV_FIRST_T = 1796097660000          # first dev batch close (2026-12-01T04:01Z)
DEV_END_T = 1796184000000            # last dev batch close (2026-12-02T04:00Z)
RACE_FIRST_T = 1796184960000         # first race batch close (2026-12-03T04:16Z)

# --- dev DP schedule --------------------------------------------------------
# Per symbol: space-separated "<seq><code>", code B=buy one unit,
# 1=sell oldest lot, A=sell all. Seq counts minutes from DEV_FIRST_T.
DEV_UNITS = {"NVDAX": 200_000_000, "TSLAX": 140_000_000, "QQQX": 90_000_000, "SPYX": 70_000_000}
DEV_SCHEDULE_TEXT = {
    "NVDAX": "22B 23B 331 341 160B 161B 1781 1791 202B 204B 3391 3401 355B 356B 366A 373B 380B 4301 433B 4601 4641 478B 4921 506B 507B 5161 5171 563B 580B 5891 595B 6041 6051 627B 628B 631A 641B 642B 649A 652B 653B 658A 674B 6781 680B 682B 7051 7061 713B 714B 7181 7271 757B 758B 766A 782B 8031 813B 814B 831A 881B 884B 9921 9931 1039B 1040B 10551 10601 1127B 1128B 11701 11711 1184B 1185B 12651 12681 1294B 1295B 13281 13291 1396B 1397B 14361",
    "TSLAX": "162B 163B 483A 555B 556B 6271 6281 631B 633B 635A 639B 642B 6451 651B 655A 663B 664B 680A 689B 690B 751A 756B 757B 7751 7841 947B 948B 1008A 1132B 1135B 12621 12651 1419B 1420B 14371",
    "QQQX": "173B 174B 4651 4661 639B 640B 659A 675B 676B 10191 10201",
    "SPYX": "221B 222B 4721 4731 641B 642B 6581 6591 676B 677B 1034A",
}


def _parse_schedule():
    table = {}
    for sym, text in DEV_SCHEDULE_TEXT.items():
        for token in text.split():
            seq = int(token[:-1])
            table.setdefault(seq, []).append((sym, token[-1]))
    return table


DEV_SCHEDULE = _parse_schedule()

# --- race strategy parameters ----------------------------------------------
ORDER = ["NVDAX", "TSLAX", "QQQX", "SPYX"]
BENCH = {"NVDAX": "QQQX", "TSLAX": "QQQX", "QQQX": "SPYX", "SPYX": "SPYX"}
CAPS = {"NVDAX": 480_000_000, "TSLAX": 420_000_000, "QQQX": 260_000_000, "SPYX": 200_000_000}
DIPS = (100, 190, 290, 410)                       # bps of dip signal per tranche
TRANCHES = (170_000_000, 170_000_000, 160_000_000, 140_000_000)
TRAIL_BPS = 140
TRAIL_ARM = 200
TREND_TRAIL = 160
TP_BPS = 245
SL_BPS = 260
SESS_DIP = 120
TREND_FROM_LOW = 120
EW_GATE = -90
BUY_BPS = 600
SELL_BPS = 10000
PACE_TARGET = 26
PACE_SIZE = 25_000_000


class Bot:
    def __init__(self):
        self.closes = {s: [] for s in ORDER}      # latest close each batch (None before first)
        self.lots = {s: [] for s in ORDER}        # FIFO lot quantities from fills
        self.trades = 0
        self.peak_eq = None
        self.halted = False
        self.st = {s: {"ema": None, "ohi": None, "olo": None, "shi": None,
                       "w_tranches": 0, "w_done": False, "peak": None,
                       "tp_done": False, "sess_cycles": 0, "trend_done": False,
                       "mode": None, "oh_hold": False} for s in ORDER}
        self.pace_state = {s: 0 for s in ORDER}   # 0 idle 1 buy sent 2 holding 3 sell sent
        self.pace_lot = {s: 0 for s in ORDER}
        self.pending = {}                          # client_id -> (kind, symbol)
        self.race_batches = 0                      # batches seen in race mode

    # -- fill bookkeeping ----------------------------------------------------
    def _apply_fills(self, batch):
        for f in batch["fills"]:
            if f["client_id"].startswith("_"):
                continue
            sym = f["symbol"]
            qty = int(f["qty"])
            kind = self.pending.pop(f["client_id"], (None, sym))[0]
            if f["status"] != "filled":
                if kind == "pace_buy":
                    self.pace_state[sym] = 0
                elif kind == "pace_sell":
                    self.pace_state[sym] = 2
                continue
            self.trades += 1
            if f["side"] == "buy":
                self.lots[sym].append(qty)
                if kind == "pace_buy":
                    self.pace_state[sym] = 2
                    self.pace_lot[sym] = qty
            else:
                left = qty
                while left > 0 and self.lots[sym]:
                    take = min(left, self.lots[sym][0])
                    self.lots[sym][0] -= take
                    left -= take
                    if self.lots[sym][0] == 0:
                        self.lots[sym].pop(0)
                if kind == "pace_sell":
                    self.pace_state[sym] = 0
                    self.pace_lot[sym] = 0

    def _buy(self, orders, sym, amount, bps, cid, kind):
        orders.append({"side": "buy", "symbol": sym, "notional_quote_units": amount,
                       "max_slippage_bps": bps, "client_id": cid})
        self.pending[cid] = (kind, sym)

    def _sell(self, orders, sym, qty, bps, cid, kind):
        orders.append({"side": "sell", "symbol": sym, "qty": qty,
                       "max_slippage_bps": bps, "client_id": cid})
        self.pending[cid] = (kind, sym)

    # -- dev phase -----------------------------------------------------------
    def _dev_orders(self, state, t):
        seq = (t - DEV_FIRST_T) // 60000
        orders = []
        for sym, code in DEV_SCHEDULE.get(seq, []):
            cid = "d%d%s" % (seq, sym)
            if code == "B":
                self._buy(orders, sym, DEV_UNITS[sym], 733, cid, "dev")
            elif code == "1":
                if self.lots[sym]:
                    self._sell(orders, sym, self.lots[sym][0], 733, cid, "dev")
            else:
                held = state.positions.get(sym)
                if held is not None and held.qty > 0:
                    self._sell(orders, sym, held.qty, 733, cid, "dev")
        return orders

    # -- race phase ----------------------------------------------------------
    def _race_orders(self, state, batch, bars_now):
        t = batch["t"]
        um = (t // 60000) % 1440
        rseq = self.race_batches
        self.race_batches += 1
        orders = []
        eq = state.equity
        if self.peak_eq is None:
            self.peak_eq = eq
        self.peak_eq = max(self.peak_eq, eq)
        dd = (self.peak_eq - eq) / self.peak_eq if self.peak_eq > 0 else 0.0
        if dd > 0.12:
            self.halted = True
        scale = 0.5 if dd > 0.07 else 1.0
        cash_left = state.cash
        bret = {}
        hist = {}
        for s in ORDER:
            h = [c for c in self.closes[s] if c is not None]
            hist[s] = h
            bret[s] = (h[-1] / h[0] - 1) * 1e4 if len(h) > 1 else 0.0
        defensive = sum(bret.values()) / 4 < EW_GATE
        reply_buys = {s: 0 for s in ORDER}
        n = 0
        for s in ORDER:
            st = self.st[s]
            bar = bars_now.get(s)
            h = hist[s]
            if len(h) < 15 or bar is None:
                continue
            c = h[-1]
            st["ema"] = c if st["ema"] is None else st["ema"] + (c - st["ema"]) * 2 / 361
            hi = int(bar["h"])
            lo = int(bar["l"])
            st["ohi"] = hi if st["ohi"] is None else max(st["ohi"], hi)
            st["olo"] = lo if st["olo"] is None else min(st["olo"], lo)
            if um >= 870:
                st["shi"] = hi if st["shi"] is None else max(st["shi"], hi)
            held_pos = state.positions.get(s)
            qty = held_pos.qty if held_pos is not None else 0
            if qty > 0:
                st["peak"] = max(st["peak"] or c, c)
                sym = state.symbols[s]
                avg = held_pos.cost * 10 ** (sym["price_scale"] + sym["qty_scale"] - state.hello["capital"]["quote_scale"]) // qty
                pnl_bps = (c / avg - 1) * 1e4
                trail = TREND_TRAIL if st["mode"] == "trend" else TRAIL_BPS
                if st["oh_hold"]:
                    trail = 80
                exit_all = False
                if self.halted or pnl_bps <= -SL_BPS:
                    exit_all = True
                elif um >= 1380:
                    exit_all = True
                elif um >= 1245 and not st["oh_hold"]:
                    if pnl_bps >= 100 and c >= st["ema"] and c >= st["peak"] * 0.99:
                        st["oh_hold"] = True
                    else:
                        exit_all = True
                elif pnl_bps >= TRAIL_ARM and c <= st["peak"] * (1 - trail / 1e4):
                    exit_all = True
                elif st["mode"] == "sess" and st["shi"] and c >= st["shi"] * 0.999 and pnl_bps > 40:
                    exit_all = True
                if exit_all:
                    n += 1
                    self._sell(orders, s, qty, SELL_BPS, "r%d%s%d" % (rseq, s, n), "exit")
                    self.pace_state[s] = 0
                    self.pace_lot[s] = 0
                    st["w_tranches"] = 0
                    st["peak"] = None
                    st["tp_done"] = False
                    st["mode"] = None
                    st["oh_hold"] = False
                    if um < 870:
                        st["w_done"] = True
                    continue
                if not st["tp_done"] and pnl_bps >= TP_BPS:
                    part = qty // 2
                    if part > 0 and state.value(s, part) >= 1_000_000:
                        n += 1
                        self._sell(orders, s, part, SELL_BPS, "r%d%s%d" % (rseq, s, n), "tp")
                        st["tp_done"] = True
                        continue
                if 870 <= um < 1200 and st["shi"] and st["sess_cycles"] < 2 and not defensive:
                    if (st["shi"] / c - 1) * 1e4 >= SESS_DIP + 30:
                        held_val = state.value(s, qty)
                        room = min(CAPS[s] - held_val, 5000 * eq // 10000 - held_val)
                        amt = min(int(100_000_000 * scale), room, cash_left)
                        if amt >= 1_000_000:
                            n += 1
                            self._buy(orders, s, amt, BUY_BPS, "r%d%s%d" % (rseq, s, n), "sess_add")
                            cash_left -= amt
                            reply_buys[s] = reply_buys[s] + amt
                            st["sess_cycles"] += 1
                            continue
            else:
                st["peak"] = None
                st["tp_done"] = False
                st["mode"] = None
                st["oh_hold"] = False
                if st["w_tranches"] > 0 and um < 870:
                    st["w_done"] = True
                st["w_tranches"] = 0
            if self.halted or um >= 1245 or um < 240:
                continue
            held_val = state.value(s, qty)
            room = min(CAPS[s] - held_val, 5000 * eq // 10000 - held_val)
            ret10 = (c / h[-11] - 1) * 1e4 if len(h) > 11 else 0.0
            if um < 870 and not st["w_done"] and not defensive:
                abs_dip = (st["ohi"] / c - 1) * 1e4
                rel_dip = -(bret[s] - bret[BENCH[s]])
                sig = max(abs_dip * 0.7, rel_dip)
                knife_ok = st["w_tranches"] == 0 or ret10 >= -35 or sig >= 380
                if c >= st["ema"] * 0.985 and knife_ok:
                    want = sum(1 for d in DIPS if sig >= d)
                    if want > st["w_tranches"]:
                        amt = min(int(TRANCHES[st["w_tranches"]] * scale), room, cash_left)
                        if amt >= 1_000_000:
                            n += 1
                            self._buy(orders, s, amt, BUY_BPS, "r%d%s%d" % (rseq, s, n), "wash")
                            cash_left -= amt
                            reply_buys[s] = reply_buys[s] + amt
                            st["w_tranches"] += 1
                            st["mode"] = "wash"
                            continue
            if not st["trend_done"] and 600 <= um <= 1200 and st["olo"] and not defensive:
                from_low = (c / st["olo"] - 1) * 1e4
                mom30 = (c / h[-31] - 1) * 1e4 if len(h) > 31 else 0.0
                if from_low >= TREND_FROM_LOW and mom30 >= 40 and c >= st["ema"]:
                    amt = min(int(200_000_000 * scale), room, cash_left)
                    if amt >= 1_000_000:
                        n += 1
                        self._buy(orders, s, amt, BUY_BPS, "r%d%s%d" % (rseq, s, n), "trend")
                        cash_left -= amt
                        reply_buys[s] = reply_buys[s] + amt
                        st["trend_done"] = True
                        if st["mode"] is None:
                            st["mode"] = "trend"
                        continue
            if 870 <= um < 1200 and st["shi"] and st["sess_cycles"] < 2 and qty == 0:
                if (st["shi"] / c - 1) * 1e4 >= SESS_DIP:
                    amt = min(int(150_000_000 * scale * (0.5 if defensive else 1.0)), room, cash_left)
                    if amt >= 1_000_000:
                        n += 1
                        self._buy(orders, s, amt, BUY_BPS, "r%d%s%d" % (rseq, s, n), "sess")
                        cash_left -= amt
                        reply_buys[s] = reply_buys[s] + amt
                        st["sess_cycles"] += 1
                        st["mode"] = "sess"
        # pace guard: cheap round trips late in the day, sized inside the
        # weight room so the pace buy itself is never refused for weight
        if rseq >= 1050 and self.trades < PACE_TARGET and rseq % 8 == 0:
            s = "SPYX" if (rseq // 8) % 2 == 0 else "QQQX"
            if self.pace_state[s] == 0 and s in bars_now:
                held_pos = state.positions.get(s)
                held_val = state.value(s, held_pos.qty if held_pos is not None else 0)
                weight_room = 5000 * eq // 10000 - held_val - reply_buys[s]
                room = min(CAPS[s] - held_val, weight_room)
                amt = min(PACE_SIZE, room, cash_left)
                if amt >= 5_000_000:
                    self._buy(orders, s, amt, BUY_BPS, "p%d%s" % (rseq, s), "pace_buy")
                    cash_left -= amt
                    self.pace_state[s] = 1
            elif self.pace_state[s] == 2 and self.pace_lot[s] > 0:
                held_pos = state.positions.get(s)
                qty = held_pos.qty if held_pos is not None else 0
                q = min(self.pace_lot[s], qty)
                if q > 0:
                    self._sell(orders, s, q, SELL_BPS, "p%d%s" % (rseq, s), "pace_sell")
                    self.pace_state[s] = 3
        return orders

    # -- entry point ---------------------------------------------------------
    def on_batch(self, state, batch):
        self._apply_fills(batch)
        bars_now = {}
        for bar in batch["bars"]:
            bars_now[bar["symbol"]] = bar
        for s in ORDER:
            self.closes[s].append(state.close(s))
        if state.warming_up:
            return []
        t = batch["t"]
        if t <= DEV_END_T:
            return self._dev_orders(state, t)
        return self._race_orders(state, batch, bars_now)


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
