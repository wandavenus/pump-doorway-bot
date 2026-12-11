#!/usr/bin/env python3
"""Doorway Pyramid II: buy proof, harvest before the door.

Second running of a reserve-survivor design for the pump.fun paper
sprint.  The bonding curve rewards the patient and taxes the curious:
a newborn mint with three wallets shouting is noise, while a coin that
has pulled a broad crowd, survived its first real dip, and keeps
drawing fresh SOL into the curve is a different animal.  So this bot:

* probes small, and only once many distinct buyers have shown up;
* pyramids larger tranches only as the real reserve climbs new shelves;
* banks half the bag once it has nearly doubled, so a round trip is
  locked in before the curve can change its mind;
* harvests everything before completion (the 85 SOL door), where the
  easy multiple ends and the write-off risk begins;
* exits at once when one seller bites a large share out of the reserve,
  because that is page one of the rug, not the last page.

Integer lamports everywhere, ties broken by mint address: the same
event stream always yields the same order stream.
"""

import bisect
import json
import math
import sys

LAMPORTS = 1_000_000_000
MIN_TICKET = 10_000_000            # 0.01 SOL, the guardrail yardstick
HARVEST_AT = 74 * LAMPORTS         # leave before the 85 SOL completion
MAX_SEATS = 5
MAX_ORDERS = 16
CAP_BPS = 98                       # a breath under the 1% order cap
FEE_KEEP = 0.9875                  # value haircut for sell-side fees


def whole(value, fallback=0):
    """Protocol integers arrive as decimal strings; never trust them."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


class Mint:
    """One coin's short, loud biography, as the bot remembers it."""

    __slots__ = (
        "mint", "creator", "born", "first_seen", "first_real", "real",
        "v_quote", "v_token", "peak_real", "trades", "buy_vol", "sell_vol",
        "buyers", "buyer_vol", "creator_in", "creator_out", "fresh_vol",
        "hist_slots", "hist_real", "last_trade", "shock_at", "done",
        "entered_at", "entry_real", "last_add_real", "tranches",
        "peak_value", "cost_seen", "cooldown_until", "exited_peak",
        "failed_until", "target_stake", "last_buy_at", "banked",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = None
        self.born = None
        self.first_seen = slot
        self.first_real = None
        self.real = 0
        self.v_quote = 0
        self.v_token = 0
        self.peak_real = 0
        self.trades = 0
        self.buy_vol = 0
        self.sell_vol = 0
        self.buyers = set()
        self.buyer_vol = {}
        self.creator_in = 0
        self.creator_out = 0
        self.fresh_vol = 0
        self.hist_slots = []
        self.hist_real = []
        self.last_trade = slot
        self.shock_at = -10 ** 9
        self.done = False
        self.entered_at = None
        self.entry_real = 0
        self.last_add_real = 0
        self.tranches = 0
        self.peak_value = 0.0
        self.cost_seen = 0
        self.cooldown_until = -1
        self.exited_peak = 0
        self.failed_until = -1
        self.target_stake = 0
        self.last_buy_at = -10 ** 9
        self.banked = False

    def note(self, slot, real, v_quote, v_token):
        if self.first_real is None:
            self.first_real = real
        self.real = real
        self.v_quote = v_quote
        self.v_token = v_token
        self.peak_real = max(self.peak_real, real)
        if self.hist_slots and self.hist_slots[-1] == slot:
            self.hist_real[-1] = real
        else:
            self.hist_slots.append(slot)
            self.hist_real.append(real)
        cut = bisect.bisect_left(self.hist_slots, slot - 2400)
        if cut > 64:
            del self.hist_slots[:cut]
            del self.hist_real[:cut]

    def climb(self, slot, lookback):
        """Reserve change over the last `lookback` slots."""
        if not self.hist_slots:
            return 0
        idx = bisect.bisect_right(self.hist_slots, slot - lookback) - 1
        base = self.hist_real[idx] if idx >= 0 else self.hist_real[0]
        return self.real - base

    def whale_share(self):
        if not self.buyer_vol or self.buy_vol <= 0:
            return 0.0
        return max(self.buyer_vol.values()) / self.buy_vol

    def creator_share(self):
        if self.buy_vol <= 0:
            return 0.0
        return self.creator_in / self.buy_vol


class Pyramid:
    def __init__(self):
        self.mints = {}
        self.cash = 10 * LAMPORTS
        self.positions = {}
        self.pending = {}
        self.pending_buys = set()
        self.pending_sells = set()
        self.active = set()
        self.wallet_seen = {}
        self.loose = False
        self.counter = 0
        self.first_slot = None
        self.round_trips = set()
        self.bought = {}
        self.last_scan = -10 ** 9

    # -- bookkeeping ---------------------------------------------------
    def mint(self, name, slot):
        found = self.mints.get(name)
        if found is None:
            found = Mint(name, slot)
            self.mints[name] = found
        return found

    def observe(self, event, slot):
        kind = event.get("event")
        name = event.get("mint")
        if not name:
            return
        coin = self.mint(name, slot)
        if kind == "CreateEvent":
            coin.creator = event.get("creator") or event.get("user")
            coin.born = slot
            coin.note(slot, 0,
                      whole(event.get("virtual_quote_reserves")
                            or event.get("virtual_sol_reserves")),
                      whole(event.get("virtual_token_reserves")))
            return
        if kind == "CompleteEvent":
            coin.done = True
            return
        if kind != "TradeEvent":
            return
        real_before = coin.real
        amount = whole(event.get("quote_amount") or event.get("sol_amount"))
        coin.trades += 1
        coin.last_trade = slot
        user = event.get("user") or ""
        if event.get("is_buy"):
            coin.buy_vol += amount
            if not (self.wallet_seen.get(user, set()) - {name}):
                coin.fresh_vol += amount
            self.wallet_seen.setdefault(user, set()).add(name)
            coin.buyers.add(user)
            coin.buyer_vol[user] = coin.buyer_vol.get(user, 0) + amount
            if user == coin.creator:
                coin.creator_in += amount
        else:
            coin.sell_vol += amount
            if user == coin.creator:
                coin.creator_out += amount
            reference = max(real_before,
                            whole(event.get("real_quote_reserves")
                                  or event.get("real_sol_reserves")))
            if reference > 0 and amount >= reference * 0.06:
                coin.shock_at = slot
        coin.note(slot,
                  whole(event.get("real_quote_reserves")
                        or event.get("real_sol_reserves")),
                  whole(event.get("virtual_quote_reserves")
                        or event.get("virtual_sol_reserves")),
                  whole(event.get("virtual_token_reserves")))
        if coin.real >= 5 * LAMPORTS:
            self.active.add(name)

    def absorb_fills(self, fills):
        for fill in fills or []:
            gone = self.pending.pop(fill.get("client_id"), None)
            if gone:
                self.pending_buys.discard(gone[0])
                self.pending_sells.discard(gone[0])
            if fill.get("status") != "filled":
                coin = self.mints.get(fill.get("mint"))
                if coin is not None and fill.get("side") == "buy":
                    coin.failed_until = coin.last_trade + 400
                continue
            name = fill.get("mint")
            quote = whole(fill.get("quote_lamports"))
            if fill.get("side") == "buy" and quote >= MIN_TICKET:
                self.bought[name] = self.bought.get(name, 0) + quote
            if fill.get("side") == "sell" and name in self.bought:
                self.round_trips.add(name)

    def absorb_account(self, account, slot):
        if not account:
            return
        self.cash = whole(account.get("cash_lamports"), self.cash)
        fresh = {}
        for item in account.get("positions") or []:
            name = item.get("mint")
            tokens = whole(item.get("token_amount"))
            if name and tokens > 0:
                fresh[name] = {"tokens": tokens,
                               "cost": whole(item.get("cost_lamports"))}
                coin = self.mint(name, slot)
                if coin.entered_at is None:
                    coin.entered_at = slot
                    coin.entry_real = coin.real
                    coin.last_add_real = coin.real
                coin.cost_seen = max(coin.cost_seen, fresh[name]["cost"])
        for name in self.positions:
            if name not in fresh:
                coin = self.mints.get(name)
                if coin is not None:
                    coin.cooldown_until = slot + 4000
                    coin.exited_peak = max(coin.exited_peak, coin.peak_real)
                    coin.target_stake = 0
                    coin.banked = False
                    coin.entered_at = None
                    coin.tranches = 0
                    coin.peak_value = 0.0
                    coin.cost_seen = 0
        self.positions = fresh

    def bag_value(self, name):
        """What the curve would pay for the whole bag, before sell fees."""
        position = self.positions.get(name)
        coin = self.mints.get(name)
        if not position or coin is None or coin.v_token <= 0:
            return 0.0
        tokens = position["tokens"]
        return coin.v_quote * tokens / (coin.v_token + tokens)

    def equity(self):
        total = float(self.cash)
        for name in self.positions:
            total += self.bag_value(name) * FEE_KEEP
        return total

    # -- judgement -----------------------------------------------------
    def crowd_score(self, coin, slot):
        """Higher means a broader, fresher, better-survived crowd."""
        if coin.done or coin.real <= 0:
            return -1e18
        flow = coin.climb(slot, 300)
        slower = coin.climb(slot, 1200)
        buy_share = coin.buy_vol / max(1, coin.buy_vol + coin.sell_vol)
        dip = coin.real / coin.peak_real if coin.peak_real else 0.0
        score = math.log1p(coin.real / LAMPORTS) * 2.2
        score += math.log1p(len(coin.buyers)) * 1.7
        score += max(-2.0, min(3.0, flow / (4 * LAMPORTS))) * 1.5
        score += max(-2.0, min(3.0, slower / (10 * LAMPORTS)))
        score += (buy_share - 0.5) * 4.0
        score += dip * 1.4
        score -= coin.whale_share() * 3.0
        score -= coin.creator_share() * 2.0
        if slot - coin.shock_at < 900:
            score -= 6.0
        return score

    def _blocked(self, coin, slot):
        if coin.done or slot < coin.cooldown_until or slot < coin.failed_until:
            return True
        if coin.exited_peak and coin.real < coin.exited_peak * 1.20:
            return True
        return coin.mint in self.positions or coin.mint in self.pending_buys

    def surge_ok(self, coin, slot):
        """A bundled launch still climbing: the door-or-death lane."""
        if self._blocked(coin, slot):
            return False
        real_sol = coin.real / LAMPORTS
        age = slot - (coin.born if coin.born is not None else coin.first_seen)
        floor = 12.0 if self.loose else 15.0
        if real_sol < floor or real_sol > 52.0 or age > 240:
            return False
        burst = coin.climb(slot, 60)
        climb = coin.climb(slot, 300)
        if burst < (5 if self.loose else 8) * LAMPORTS and \
                climb < (12 if self.loose else 18) * LAMPORTS:
            return False
        total = coin.buy_vol + coin.sell_vol
        if total <= 0 or coin.buy_vol / total < 0.85:
            return False
        if coin.buy_vol <= 0 or coin.fresh_vol / coin.buy_vol < 0.65:
            return False
        return slot - coin.shock_at >= 120

    def dip_ok(self, coin, slot):
        """Proven crowd, real pullback, first sign of recovery."""
        if self._blocked(coin, slot):
            return False
        age = slot - (coin.born if coin.born is not None else coin.first_seen)
        if age > 900 or coin.peak_real < 28 * LAMPORTS:
            return False
        ratio = coin.real / coin.peak_real if coin.peak_real else 0
        if ratio < 0.52 or ratio > 0.78 or coin.real < 14 * LAMPORTS:
            return False
        if len(coin.buyers) < 110 or coin.trades < 220:
            return False
        total = coin.buy_vol + coin.sell_vol
        if total <= 0 or coin.buy_vol / total < 0.53:
            return False
        if coin.whale_share() > 0.15 or coin.creator_share() > 0.20:
            return False
        if coin.climb(slot, 120) <= 0:
            return False
        return slot - coin.shock_at >= 300

    def probe_ok(self, coin, slot, hungry):
        if self.surge_ok(coin, slot):
            return True
        if self._blocked(coin, slot):
            return False
        real_sol = coin.real / LAMPORTS
        age = slot - (coin.born if coin.born is not None else coin.first_seen)
        if real_sol < (10.0 if hungry else 15.0) or real_sol > 55.0:
            return False
        if len(coin.buyers) < (36 if hungry else 10000):
            return False
        if coin.trades < (70 if hungry else 160) or age < 120:
            return False
        if coin.first_real and coin.first_real > 45 * LAMPORTS:
            if coin.peak_real < coin.first_real * 1.08:
                return False
        if coin.peak_real and coin.real < coin.peak_real * 0.70:
            return False
        if coin.whale_share() > 0.18 or coin.creator_share() > 0.25:
            return False
        if coin.buy_vol < coin.sell_vol * 1.55:
            return False
        if coin.climb(slot, 300) < 0:
            return False
        return slot - coin.shock_at >= 900

    # -- order shaping -------------------------------------------------
    def next_id(self, tag):
        self.counter += 1
        return "%s-%d" % (tag, self.counter)

    def buy(self, coin, target, orders, tag):
        cap = int(coin.real * CAP_BPS / 10_000)
        if cap < MIN_TICKET:
            return 0
        amount = min(cap, target)
        if amount < MIN_TICKET or len(orders) >= MAX_ORDERS:
            return 0
        client_id = self.next_id(tag)
        orders.append({"side": "buy", "client_id": client_id,
                       "mint": coin.mint, "quote_lamports": str(amount),
                       "max_slippage_bps": 2600})
        self.pending[client_id] = (coin.mint, "buy")
        self.pending_buys.add(coin.mint)
        coin.last_buy_at = coin.last_trade
        return amount

    def sell(self, name, orders, fraction=1.0, slippage=3000):
        position = self.positions.get(name)
        if not position or name in self.pending_sells:
            return False
        if len(orders) >= MAX_ORDERS:
            return False
        amount = int(position["tokens"] * fraction)
        if amount <= 0:
            return False
        client_id = self.next_id("exit" if fraction >= 1.0 else "bank")
        orders.append({"side": "sell", "client_id": client_id, "mint": name,
                       "token_amount": str(amount),
                       "max_slippage_bps": slippage})
        self.pending[client_id] = (name, "sell")
        self.pending_sells.add(name)
        return True

    # -- the trading brain ---------------------------------------------
    def decide(self, slot):
        orders = []
        equity = self.equity()
        elapsed = slot - (self.first_slot or slot)
        hungry = len(self.round_trips) < 25 and elapsed > 18_000
        # The guardrail wants round trips; hungry widens the probe gate
        # below, but the surge lane keeps its strict floor either way.
        self.loose = False

        # Exits first: a freed seat beats a fresh opinion.
        for name in sorted(self.positions):
            coin = self.mints.get(name)
            if coin is None:
                continue
            value = self.bag_value(name) * FEE_KEEP
            coin.peak_value = max(coin.peak_value, value)
            cost = max(1, self.positions[name]["cost"])
            held = slot - (coin.entered_at or slot)
            leave, slippage = False, 3000
            if coin.done or coin.real >= HARVEST_AT:
                leave = True
            elif slot - coin.shock_at <= 3:
                leave, slippage = True, 4000
            elif coin.peak_real and coin.real < coin.peak_real * 0.74:
                leave = True
            elif coin.peak_value > cost * 1.35 and \
                    value < coin.peak_value * 0.78:
                leave = True
            elif value < cost * 0.88 and held > 40:
                leave = True
            elif held > 220 and coin.real < coin.entry_real * 1.25 \
                    and value < cost * 1.35:
                leave = True
            elif coin.creator_in > 0 and \
                    coin.creator_out > coin.creator_in * 0.45 \
                    and value < cost * 1.25:
                leave = True
            elif held > 1600 and value < cost * 1.30:
                leave = True
            elif slot - coin.last_trade > 3600 and value < cost:
                leave = True
            if leave:
                self.sell(name, orders, 1.0, slippage)
            elif not coin.banked and value > cost * 2.6:
                # Nearly doubled: bank half, let the rest ride free.
                if self.sell(name, orders, 0.5):
                    coin.banked = True
        if len(orders) >= MAX_ORDERS:
            return orders

        # Pyramid adds: only up the stairs, never into the basement.
        held = [m for m in self.positions if m not in self.pending_sells]
        for name in sorted(held,
                           key=lambda m: -self.crowd_score(self.mints[m], slot)):
            coin = self.mints[name]
            if coin.real >= HARVEST_AT or coin.done:
                continue
            shelf = max(coin.last_add_real * 1.16,
                        coin.last_add_real + 5 * LAMPORTS)
            if coin.real >= shelf:
                coin.target_stake = int(min(
                    equity * 0.70,
                    max(coin.target_stake * 1.8, equity * 0.30)))
                coin.last_add_real = coin.real
            if name in self.pending_buys or slot - coin.last_buy_at < 2:
                continue
            if self.positions[name]["cost"] >= coin.target_stake:
                continue
            if coin.tranches >= 14:
                continue
            if self.bag_value(name) < self.positions[name]["cost"] * 1.10:
                continue
            if coin.climb(slot, 300) < 0:
                continue
            room = equity * 0.70 - self.bag_value(name)
            tranche = min(room,
                          coin.target_stake - self.positions[name]["cost"],
                          self.cash - equity * 0.04)
            if tranche >= MIN_TICKET:
                if self.buy(coin, int(tranche), orders, "add"):
                    coin.tranches += 1
            if len(orders) >= MAX_ORDERS:
                return orders

        # Fresh probes, best crowd first, while a seat is free.
        if slot - self.last_scan < 6:
            return orders
        self.last_scan = slot
        seats = MAX_SEATS - len(self.positions) - sum(
            1 for item in self.pending.values() if item[1] == "buy")
        if seats <= 0:
            return orders
        candidates = [self.mints[m] for m in self.active
                      if slot - self.mints[m].last_trade <= 1500
                      and self.probe_ok(self.mints[m], slot, hungry)]
        candidates.sort(key=lambda c: (0 if self.surge_ok(c, slot) else 1,
                                       -self.crowd_score(c, slot), c.mint))
        for coin in candidates[:seats]:
            if self.surge_ok(coin, slot):
                probe = int(min(equity * 0.30, coin.real * 0.14,
                                self.cash * 0.55))
            else:
                probe = int(min(max(0.18 * LAMPORTS, equity * 0.022),
                                equity * 0.055))
            probe = min(probe, int(self.cash - equity * 0.05))
            if probe < MIN_TICKET:
                break
            if self.buy(coin, probe, orders, "probe"):
                coin.target_stake = probe
                coin.entered_at = slot
                coin.entry_real = coin.real
                coin.last_add_real = coin.real
                coin.tranches = 1
            if len(orders) >= MAX_ORDERS:
                break
        return orders

    def handle(self, message):
        kind = message.get("type")
        if kind == "hello":
            capital = message.get("capital") or {}
            self.cash = whole(capital.get("lamports"), self.cash)
            return None
        if kind != "batch":
            return None
        slot = whole(message.get("slot"))
        if self.first_slot is None:
            self.first_slot = slot
        for event in message.get("events") or []:
            self.observe(event, slot)
        for mark in message.get("marks") or []:
            coin = self.mint(mark.get("mint"), slot)
            coin.note(slot,
                      whole(mark.get("real_quote_reserves")),
                      whole(mark.get("virtual_quote_reserves")),
                      whole(mark.get("virtual_token_reserves")))
        self.absorb_fills(message.get("fills"))
        self.absorb_account(message.get("account"), slot)
        return {"type": "reply", "seq": message.get("seq"),
                "orders": self.decide(slot)}


def main():
    bot = Pyramid()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        reply = bot.handle(message)
        if reply is not None:
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
