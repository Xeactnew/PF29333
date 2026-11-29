"""Pure trading maths used by the MT5 worker (no MT5 calls, easy to test)."""
from __future__ import annotations

import math
import re

PIP = 0.1  # gold: 1 pip = 0.10


def rr_price(side: str, entry: float, sl: float, rr: float) -> float:
    """The price at rr times the risk (entry to stop) beyond the entry."""
    risk = abs(entry - sl)
    return round(entry + rr * risk if side == "buy" else entry - rr * risk, 2)


def be_after_stop(side: str, entry: float, bid: float, ask: float, sl: float | None, need_pips: float,
                  lock: float = 0.0) -> float | None:
    """Own breakeven: the stop for a trade that is need_pips in profit (entry + lock), or None when it isn't
    far enough yet, the stop is already that good, or the new stop wouldn't be valid at today's price."""
    if need_pips <= 0:
        return None
    buy = side == "buy"
    px = bid if buy else ask
    if ((px - entry) if buy else (entry - px)) / PIP < need_pips:
        return None
    want = round(entry + lock if buy else entry - lock, 2)
    if (want >= bid) if buy else (want <= ask):
        want = round(entry, 2)
    if sl and ((sl >= want) if buy else (sl <= want)):
        return None
    return want


def layer_levels(side: str, lo: float, hi: float, n: int) -> list[float]:
    """Entry price for each layer. Buys fill from the top of the zone down,
    sells from the bottom up, so layer 1 is the first price touched."""
    n = max(1, n)
    first, last = (hi, lo) if side == "buy" else (lo, hi)
    if n == 1 or first == last:
        return [round(first, 2)] * n
    step = (last - first) / (n - 1)
    return [round(first + step * i, 2) for i in range(n)]


def layer_tps(tps: list[float], n: int, target: str) -> list[float]:
    """Take profit for each layer (0 = none)."""
    if not tps:
        return [0.0] * n
    if target == "last":
        return [tps[-1]] * n
    if target in ("tp1", "tp2", "tp3"):
        k = min(int(target[2]) - 1, len(tps) - 1)
        return [tps[k]] * n
    # spread: share layers across the targets, earliest layers take the nearest TP
    if n <= len(tps):
        return [tps[min(i, len(tps) - 1)] for i in range(n)] if n > 1 else [tps[0]]
    return [tps[min(len(tps) - 1, i * len(tps) // n)] for i in range(n)]


def round_lot(lot: float, step: float, vmin: float, vmax: float) -> float:
    if step <= 0:
        step = 0.01
    lot = math.floor(lot / step + 1e-9) * step
    lot = min(lot, vmax)
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return round(lot, decimals) if lot >= vmin - 1e-9 else 0.0


def fit_under_cap(lot: float, used: float, cap: float, step: float, vmin: float) -> float:
    """Lot a new order may use when at most `cap` lots may be open (0 = no cap): the full lot, a trimmed
    lot that still meets the broker's minimum, or 0 (skip)."""
    if not cap or cap <= 0:
        return lot
    room = cap - used
    if room >= lot - 1e-9:
        return lot
    return round_lot(max(0.0, room), step, vmin, lot)


def lot_per_layer(settings: dict, n_layers: int, balance: float, loss_per_lot: list[float],
                  step: float, vmin: float, vmax: float) -> tuple[float, str]:
    """Same lot on every layer. loss_per_lot[i] = money lost by 1.0 lot of layer i at SL.
    Returns (lot, note). lot 0 means skip."""
    cap = min(vmax, float(settings.get("max_lot") or vmax))
    mode = settings.get("lot_mode", "fixed")
    if mode == "fixed":
        lot = round_lot(float(settings.get("fixed_lot", 0.01)), step, vmin, cap)
        return (lot, "") if lot else (0.0, "fixed lot is below the broker's minimum")
    risk = balance * float(settings.get("risk_percent", 1)) / 100 if mode == "risk_percent" \
        else float(settings.get("risk_amount", 0))
    total_loss_per_lot = sum(abs(x) for x in loss_per_lot)
    if risk <= 0 or total_loss_per_lot <= 0:
        return 0.0, "couldn't work out the lot size"
    lot = round_lot(risk / total_loss_per_lot, step, vmin, cap)
    if not lot:
        need = vmin * total_loss_per_lot
        return 0.0, f"risk {risk:.2f} is too small for {n_layers} layer(s) at the minimum lot (needs {need:.2f})"
    return lot, ""


def entry_action(side: str, order_type: str, level: float, bid: float, ask: float, smart: bool,
                 smart_dist: float) -> str:
    """What to do with one layer right now: market / limit / stop / wait."""
    if order_type == "stop":
        if side == "buy":
            return "market" if ask >= level else ("wait" if smart else "stop")
        return "market" if bid <= level else ("wait" if smart else "stop")
    if side == "buy":
        if ask <= level:
            return "market"
        if smart:
            return "market" if ask - level <= smart_dist else "wait"
        return "limit"
    if bid >= level:
        return "market"
    if smart:
        return "market" if level - bid <= smart_dist else "wait"
    return "limit"


def breakeven_price(side: str, open_price: float, offset: float) -> float:
    return round(open_price + offset if side == "buy" else open_price - offset, 2)


def better_sl(side: str, new: float, current: float) -> bool:
    """Only ever tighten a stop."""
    if not current:
        return True
    return new > current + 1e-9 if side == "buy" else new < current - 1e-9


def tp_reached(side: str, tp: float, bid: float, ask: float) -> bool:
    return bool(tp) and (bid >= tp if side == "buy" else ask <= tp)


def in_session(hhmm_now: str, start: str, end: str) -> bool:
    if start == "00:00" and end in ("23:59", "24:00"):
        return True
    if start <= end:
        return start <= hhmm_now <= end
    return hhmm_now >= start or hhmm_now <= end  # overnight window


def daily_block(settings: dict, start_balance: float, day_pnl: float) -> str | None:
    if start_balance <= 0:
        return None
    loss_lim = [v for v in (float(settings.get("daily_loss_limit") or 0),
                            start_balance * float(settings.get("daily_loss_pct") or 0) / 100) if v > 0]
    prof_lim = [v for v in (float(settings.get("daily_profit_limit") or 0),
                            start_balance * float(settings.get("daily_profit_pct") or 0) / 100) if v > 0]
    buf = float(settings.get("limit_buffer_pct") or 100) / 100
    loss_lim = [v * buf for v in loss_lim]
    if loss_lim and day_pnl <= -min(loss_lim):
        return f"daily loss limit reached ({day_pnl:.2f})"
    if prof_lim and day_pnl >= min(prof_lim):
        return f"daily profit target reached (+{day_pnl:.2f})"
    return None


def news_state(windows: list[dict], now: float, before_min: int, after_min: int) -> tuple[str | None, dict | None]:
    """('blocked text', event) if now is inside a news window."""
    for w in windows:
        t = float(w["time"])
        if t - before_min * 60 <= now <= t + after_min * 60:
            return f"news: {w.get('currency', '')} {w.get('title', '')}".strip(), w
    return None, None


ALGO_KEYS = {"Enabled": "1", "AllowLiveTrading": "1", "Account": "0", "Profile": "0"}


def enable_algo_trading(folder) -> bool:
    """Switch MT5's Algo Trading on in a terminal's Config/common.ini (MT5 must not be running).
    Account=0 / Profile=0 stop MT5 switching it off again whenever it logs in. Returns True if the file changed."""
    from pathlib import Path
    ini = Path(folder) / "Config" / "common.ini"
    ini.parent.mkdir(parents=True, exist_ok=True)
    text = ""
    if ini.exists():
        raw = ini.read_bytes()
        text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", "ignore")
    out, in_experts, done, seen = [], False, set(), False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("["):
            if in_experts:
                out += [f"{k}={v}" for k, v in ALGO_KEYS.items() if k not in done]
            in_experts = s.lower() == "[experts]"
            seen = seen or in_experts
        elif in_experts and "=" in s and s.split("=")[0] in ALGO_KEYS:
            k = s.split("=")[0]
            done.add(k)
            line = f"{k}={ALGO_KEYS[k]}"
        out.append(line)
    if in_experts:
        out += [f"{k}={v}" for k, v in ALGO_KEYS.items() if k not in done]
    if not seen:
        out += ["[Experts]"] + [f"{k}={v}" for k, v in ALGO_KEYS.items()]
    new = ("\r\n".join(out) + "\r\n").encode("utf-16")
    if ini.exists() and ini.read_bytes() == new:
        return False
    ini.write_bytes(new)
    return True


def loss_limits(settings: dict, start_balance: float, base_balance: float) -> tuple[float | None, float | None]:
    """(daily loss allowed, overall loss allowed) in money, after the buffer; None = no limit."""
    buf = float(settings.get("limit_buffer_pct") or 100) / 100
    day = [v for v in (float(settings.get("daily_loss_limit") or 0),
                       start_balance * float(settings.get("daily_loss_pct") or 0) / 100) if v > 0]
    tot = [v for v in (float(settings.get("max_total_loss") or 0),
                       base_balance * float(settings.get("max_total_loss_pct") or 0) / 100) if v > 0]
    return (min(day) * buf if day else None), (min(tot) * buf if tot else None)


def total_block(settings: dict, base_balance: float, equity: float) -> str | None:
    """The overall loss limit (from the starting balance, like a prop firm's maximum loss)."""
    if base_balance <= 0:
        return None
    _, tot = loss_limits(settings, 0, base_balance)
    if tot and equity <= base_balance - tot:
        return f"overall loss limit reached (equity {equity:.2f}, limit {base_balance - tot:.2f})"
    return None


def partial_plan(partials: str, n_tps: int, runner_pct: float) -> list[float]:
    """Fractions of each trade to close at TP1, TP2... ('40,30,30', 3 TPs, runner 20 → .32, .24, .24).
    Fewer TPs than numbers: the last TP takes the rest. With a runner, that share stays open."""
    nums = [int(x) for x in re.findall(r"\d+", partials or "")] or [100]
    k = max(1, min(n_tps, len(nums)))
    nums = nums[:k - 1] + [sum(nums[k - 1:])]
    total = sum(nums) or 100
    keep = 1 - min(max(runner_pct, 0), 90) / 100
    return [n / total * keep for n in nums]


def hand_stop(side: str, entry: float, bid: float, ask: float, sl: float, settings: dict,
              best: float | None = None) -> float | None:
    """The stop a hand-opened gold trade should have now (None = leave it): a stop if it has none, entry
    (+ lock) once far enough in profit, then a trailing stop."""
    px = bid if side == "buy" else ask
    sgn = 1 if side == "buy" else -1
    want = None
    if not sl and float(settings.get("hand_sl_pips") or 0) > 0:
        want = entry - sgn * float(settings["hand_sl_pips"]) * PIP
    gain = (px - entry) * sgn / PIP
    be = float(settings.get("hand_be_pips") or 0)
    if be and gain >= be:
        lock = float(settings.get("be_offset_pips") or 0) * PIP
        cand = entry + sgn * lock
        if want is None or (cand - want) * sgn > 0:
            want = cand
    trail = float(settings.get("hand_trail_pips") or 0)
    ref = best if best is not None else px
    if trail and (ref - entry) * sgn / PIP >= trail:
        cand = ref - sgn * trail * PIP
        if want is None or (cand - want) * sgn > 0:
            want = cand
    if want is None:
        return None
    want = round(want, 2)
    if (sgn > 0 and want >= bid) or (sgn < 0 and want <= ask):
        return None                                   # would be on the wrong side of the price
    if sl and (want - sl) * sgn <= 1e-9:
        return None                                   # not better than the stop it has
    return want
