"""Deterministic Solana hourly-bars paper bot (make.fun bars-replay v1).

Rule: follow a confirmed uptrend only. Buy when the fast EMA sits
clearly above the slow EMA and the last close confirms it; sell when
the fast EMA rolls back under the slow one, a stop is hit, or price
gives back too much from its peak (trailing exit, so a sharp reversal
is not ridden all the way down waiting for the EMAs to cross). One
position at a time per symbol, fixed fraction of equity, no shorts.
"""
import json
import sys

# Tuned for this bounty: only the top 5 of ~3,000 entries are paid and
# a placement must beat the house buy-and-hold baseline, so entries are
# a touch more selective than the template default (0.5% EMA lead).
FAST = 6
SLOW = 18
ENTRY_GAP = 1.005        # fast EMA must lead slow EMA by 0.5%
EXIT_GAP = 0.998
STOP = 0.94              # -6% from entry price
TRAIL = 0.94             # -6% from the highest close since entry
WEIGHT_BPS = 6000        # 60% of equity in one position at most
SLIPPAGE_BPS = 100


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Bot:
    def __init__(self, hello):
        caps = hello.get("caps") or {}
        self.max_positions = as_int(caps.get("max_open_positions"), 1) or 1
        self.max_orders = as_int(caps.get("max_orders_per_bar"), 2) or 2
        self.max_weight = as_int(caps.get("max_weight_bps"), WEIGHT_BPS) or WEIGHT_BPS
        capital = hello.get("capital") or {}
        self.cash = as_int(capital.get("quote_units"))
        self.equity = self.cash
        self.min_notional = as_int((hello.get("fees") or {}).get("min_notional_quote_units"))
        self.fast = {}
        self.slow = {}
        self.closes = {}
        self.positions = {}      # symbol -> dict(qty, entry)
        self.pending = set()
        self.counter = 0
        self.bar_count = 0

    def absorb(self, batch):
        account = batch.get("account") or {}
        if "cash_quote_units" in account:
            self.cash = as_int(account.get("cash_quote_units"), self.cash)
        if "equity_quote_units" in account:
            self.equity = as_int(account.get("equity_quote_units"), self.equity)
        seen = {}
        for pos in account.get("positions") or []:
            if isinstance(pos, dict) and pos.get("symbol"):
                seen[pos["symbol"]] = as_int(pos.get("qty"))
        for symbol, qty in seen.items():
            if qty > 0:
                held = self.positions.setdefault(symbol, {"qty": qty, "entry": None})
                held["qty"] = qty
        for symbol in list(self.positions):
            if symbol not in seen and symbol not in self.pending:
                del self.positions[symbol]
        for fill in batch.get("fills") or []:
            if isinstance(fill, dict) and fill.get("symbol"):
                self.pending.discard(fill["symbol"])

    def on_batch(self, batch):
        self.bar_count += 1
        for bar in batch.get("bars") or []:
            if not isinstance(bar, dict):
                continue
            symbol = bar.get("symbol")
            close = as_int(bar.get("c"))
            if not symbol or close <= 0:
                continue
            self.closes[symbol] = close
            for store, span in ((self.fast, FAST), (self.slow, SLOW)):
                prev = store.get(symbol)
                alpha = 2.0 / (span + 1)
                store[symbol] = close if prev is None else prev + alpha * (close - prev)
        self.absorb(batch)

        orders = []
        # Exits first: trend rolled over, or the stop was hit.
        for symbol, held in list(self.positions.items()):
            close = self.closes.get(symbol)
            fast, slow = self.fast.get(symbol), self.slow.get(symbol)
            if not close or not fast or not slow or not held.get("qty"):
                continue
            entry = held.get("entry") or close
            held["peak"] = max(held.get("peak") or close, close)
            if (fast < slow * EXIT_GAP or close < entry * STOP
                    or close < held["peak"] * TRAIL):
                self.counter += 1
                orders.append({
                    "side": "sell",
                    "client_id": f"s{self.counter}",
                    "symbol": symbol,
                    "qty": str(held["qty"]),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                self.pending.add(symbol)
                del self.positions[symbol]

        # Entries: strongest confirmed uptrend, one clip.
        candidates = []
        if self.bar_count < SLOW:
            return orders[: self.max_orders]  # EMAs not warm yet
        for symbol, close in self.closes.items():
            if symbol in self.positions or symbol in self.pending:
                continue
            fast, slow = self.fast.get(symbol), self.slow.get(symbol)
            if fast and slow and fast > slow * ENTRY_GAP and close > fast:
                candidates.append((fast / slow, symbol))
        candidates.sort(reverse=True)
        for _strength, symbol in candidates:
            if len(orders) >= self.max_orders:
                break
            if len(self.positions) + len(self.pending) >= self.max_positions:
                break
            weight = min(WEIGHT_BPS, self.max_weight)
            notional = min(self.cash, self.equity * weight // 10000)
            if notional <= 0 or notional < self.min_notional:
                continue
            self.counter += 1
            orders.append({
                "side": "buy",
                "client_id": f"b{self.counter}",
                "symbol": symbol,
                "notional_quote_units": str(notional),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            self.pending.add(symbol)
            self.positions[symbol] = {"qty": 0, "entry": self.closes[symbol],
                                      "peak": self.closes[symbol]}
            self.cash -= notional
        return orders[: self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                bot = Bot({})
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []
            out.write(json.dumps(
                {"type": "reply", "seq": msg.get("seq", 0), "orders": orders}
            ) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
