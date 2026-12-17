# -*- coding: utf-8 -*-
"""
בוט פייפר-טרייד v7 - סימולציה עם חיכוכים מציאותיים (בלי כסף אמיתי).

מצבים:
  --mode live    מחיר חי מ-DexScreener (דורש גישה לאינטרנט)
  --mode replay  הרצה חוזרת על ticks.csv שנאסף קודם (backtest)
  --mode sim     מחיר סינתטי, לבדיקת תקינות הקוד בלבד

פלט בתיקיית --out:
  ticks.csv    כל דגימת מחיר + ציון + RSI + הון. זה "הדאטה" שלך:
               אפשר להריץ עליו replay כדי לשנות פרמטרים ולהשוות.
  trades.csv   כל עסקה סגורה + סיבת יציאה
  summary.json סיכום ביצועים (כולל השוואה ל-buy & hold)
"""
import argparse
import csv
import json
import math
import os
import random
import time
import urllib.request
from collections import deque
from dataclasses import dataclass

WRAPPED_SOL = "So11111111111111111111111111111111111111112"
PAIR_URL = "https://api.dexscreener.com/latest/dex/pairs/solana/{pair}"
TOKEN_URL = "https://api.dexscreener.com/latest/dex/tokens/{token}"


@dataclass
class Config:
    balance: float = 100.0
    risk_pct: float = 0.12          # 12% מההון לכל עסקה
    min_trade: float = 6.5
    fee: float = 0.0025             # עמלה לצד (0.25%) - כוונן לפי העמלה האמיתית שלך
    slippage: float = 0.003         # החלקה + spread לצד (0.3%) - הכי חשוב לכייל
    min_history: int = 30           # דגימות לפני שמותר לסחור
    entry_score: int = 75
    cooldown_ticks: int = 12        # ~60 שניות ב-5 שניות לדגימה
    max_hold_ticks: int = 360       # ~30 דקות: יציאה בזמן אם לא קרה כלום
    sl_min: float = 0.02            # SL לא יכול להיות צמוד מדי (רעש של דגימה)
    sl_max: float = 0.08
    tp_mult: float = 2.0            # TP = SL * 2
    trail_arm: float = 1.0          # trailing נדלק אחרי רווח של SL*1
    trail_dist: float = 0.5         # ונסגר אחרי נסיגה של SL*0.5 מהשיא
    max_loss_streak: int = 4        # אחרי 4 הפסדים רצופים - הפסקה
    pause_ticks: int = 120
    stop_below: float = 85.0        # Quota Guard
    stop_above: float = 130.0


# ==================== אינדיקטורים ====================
def ema(values, period):
    k = 2 / (period + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def rsi(values, period=14):
    """RSI עם החלקת Wilder (הסטנדרט), לא ממוצע פשוט של 14 אחרונות."""
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]
    ag = sum(gains[:period]) / period
    al = sum(losses[:period]) / period
    for g, l in zip(gains[period:], losses[period:]):
        ag = (ag * (period - 1) + g) / period
        al = (al * (period - 1) + l) / period
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


# ==================== מנוע הסימולציה ====================
class Broker:
    def __init__(self, cfg, on_trade=None):
        self.cfg = cfg
        self.cash = cfg.balance
        self.pos = None
        self.hist = deque(maxlen=120)
        self.tick_no = 0
        self.cooldown = 0
        self.pause = 0
        self.streak = 0
        self.trades = []
        self.equity_curve = []
        self.ticks_in_pos = 0
        self.fees = 0.0
        self.halt = None
        self.on_trade = on_trade

    def equity(self, price):
        return self.cash + (self.pos["qty"] * price if self.pos else 0.0)

    def signal(self, prices):
        c = self.cfg
        if len(prices) < c.min_history:
            return 0, None
        e9, e21, r = ema(prices, 9), ema(prices, 21), rsi(prices, 14)
        score = 0
        if e9 > e21:                                   # מגמה
            score += 40
            if (e9 - e21) / e21 > 0.0005:              # הפער מתרחב
                score += 10
        if prices[-1] > e21:                           # המחיר מעל הממוצע
            score += 10
        if 45 <= r <= 65:                              # RSI באזור בריא
            score += 30
        elif 38 <= r < 45 or 65 < r <= 72:
            score += 10
        if prices[-1] > prices[-2]:                    # דגימה אחרונה עולה
            score += 10
        return score, r

    def volatility(self, prices, n=20):
        if len(prices) < n + 1:
            return 0.0
        rets = [abs(prices[i] / prices[i - 1] - 1)
                for i in range(len(prices) - n, len(prices))]
        return sum(rets) / len(rets) * 3

    def check_guard(self):
        c = self.cfg
        if self.cash <= c.stop_below:
            self.halt = "הגנת הפסד: היתרה ירדה מתחת לסף"
        elif self.cash >= c.stop_above:
            self.halt = "יעד רווח: נעילת רווח"

    def maybe_enter(self, ts, price, prices, score, r):
        c = self.cfg
        if (score < c.entry_score or self.cooldown or self.pause
                or len(prices) < c.min_history):
            return
        size = min(self.cash, max(c.min_trade, self.cash * c.risk_pct))
        if size < c.min_trade:
            return
        entry_fee = size * c.fee
        slip = size * c.slippage
        qty = (size - entry_fee - slip) / price     # החיכוכים מורידים כמות
        sl = min(max(self.volatility(prices) , c.sl_min), c.sl_max)
        self.cash -= size
        self.fees += entry_fee
        self.pos = dict(ts=ts, entry=price, qty=qty, size=size, sl=sl,
                        tp=sl * c.tp_mult, peak=price, tick=self.tick_no,
                        score=score)
        print(f"#{self.tick_no} 🟢 קנייה | ציון {score} | RSI {r:.1f} | "
              f"${price:.6f} | גודל ${size:.2f} | SL -{sl*100:.2f}% | "
              f"TP +{sl*c.tp_mult*100:.2f}%")

    def manage(self, ts, price):
        c, p = self.cfg, self.pos
        p["peak"] = max(p["peak"], price)
        pnl_pct = price / p["entry"] - 1
        from_peak = price / p["peak"] - 1
        reason = None
        if pnl_pct <= -p["sl"]:
            reason = "STOP_LOSS"
        elif pnl_pct >= p["tp"]:
            reason = "TAKE_PROFIT"
        elif (p["peak"] >= p["entry"] * (1 + c.trail_arm * p["sl"])
              and from_peak <= -c.trail_dist * p["sl"]):
            reason = "TRAIL_STOP"
        elif self.tick_no - p["tick"] >= c.max_hold_ticks:
            reason = "TIME_STOP"
        if reason:
            self.close(ts, price, reason)

    def close(self, ts, price, reason):
        c, p = self.cfg, self.pos
        gross = p["qty"] * price
        exit_fee = gross * c.fee
        exit_slip = gross * c.slippage
        proceeds = gross - exit_fee - exit_slip
        self.cash += proceeds
        self.fees += exit_fee
        pnl = proceeds - p["size"]
        trade = dict(
            entry_ts=p["ts"], exit_ts=ts,
            entry_price=round(p["entry"], 10), exit_price=round(price, 10),
            size=round(p["size"], 4), pnl=round(pnl, 4),
            pnl_pct=round(pnl / p["size"] * 100, 3), reason=reason,
            ticks_held=self.tick_no - p["tick"], score=p["score"],
            sl_pct=round(p["sl"] * 100, 2), balance_after=round(self.cash, 4),
        )
        self.trades.append(trade)
        if self.on_trade:
            self.on_trade(trade)
        print(f"#{self.tick_no} 🔴 יציאה ({reason}) | ${price:.6f} | "
              f"PnL ${pnl:+.2f} ({trade['pnl_pct']:+.2f}%) | יתרה ${self.cash:.2f}")
        self.pos = None
        self.cooldown = c.cooldown_ticks
        if pnl <= 0:
            self.streak += 1
            if self.streak >= c.max_loss_streak:
                self.pause = c.pause_ticks
                self.streak = 0
                print(f"   ⏸ הפסקה של {c.pause_ticks} דגימות אחרי רצף הפסדים")
        else:
            self.streak = 0

    def step(self, ts, price):
        self.tick_no += 1
        self.hist.append(price)
        prices = list(self.hist)
        if self.cooldown:
            self.cooldown -= 1
        if self.pause:
            self.pause -= 1
        score, r = self.signal(prices)
        if self.pos:
            self.ticks_in_pos += 1
            self.manage(ts, price)
        else:
            self.check_guard()
            if self.halt is None:
                self.maybe_enter(ts, price, prices, score, r)
        eq = self.equity(price)
        self.equity_curve.append(eq)
        return score, r, eq

    def force_close(self, ts, price):
        if self.pos:
            self.close(ts, price, "END_OF_RUN")

    def summary(self, first_price, last_price):
        c, t = self.cfg, self.trades
        wins = [x["pnl"] for x in t if x["pnl"] > 0]
        losses = [x["pnl"] for x in t if x["pnl"] <= 0]
        gw, gl = sum(wins), -sum(losses)
        peak, mdd = self.equity_curve[0], 0.0
        for v in self.equity_curve:
            peak = max(peak, v)
            mdd = min(mdd, v / peak - 1)
        end_eq = self.equity_curve[-1]
        # השוואה: קנייה והחזקה אחת עם אותם חיכוכים
        keep = 1 - c.fee - c.slippage
        bh_end = c.balance * keep / first_price * last_price * keep
        return {
            "trades": len(t),
            "win_rate_pct": round(len(wins) / len(t) * 100, 1) if t else None,
            "avg_win_usd": round(sum(wins) / len(wins), 3) if wins else 0,
            "avg_loss_usd": round(sum(losses) / len(losses), 3) if losses else 0,
            "profit_factor": round(gw / gl, 2) if gl > 0 else None,
            "net_pnl_usd": round(end_eq - c.balance, 2),
            "return_pct": round((end_eq / c.balance - 1) * 100, 2),
            "buy_and_hold_pct": round((bh_end / c.balance - 1) * 100, 2),
            "max_drawdown_pct": round(mdd * 100, 2),
            "fees_paid_usd": round(self.fees, 2),
            "exposure_pct": round(self.ticks_in_pos / max(self.tick_no, 1) * 100, 1),
        }


# ==================== רישום נתונים ====================
class Recorder:
    TRADE_FIELDS = ["entry_ts", "exit_ts", "entry_price", "exit_price", "size",
                    "pnl", "pnl_pct", "reason", "ticks_held", "score",
                    "sl_pct", "balance_after"]

    def __init__(self, out_dir):
        os.makedirs(out_dir, exist_ok=True)
        self.tf = open(os.path.join(out_dir, "ticks.csv"), "w", newline="", encoding="utf-8")
        self.tw = csv.writer(self.tf)
        self.tw.writerow(["ts", "price", "score", "rsi", "equity", "in_position"])
        self.xf = open(os.path.join(out_dir, "trades.csv"), "w", newline="", encoding="utf-8")
        self.xw = csv.DictWriter(self.xf, fieldnames=self.TRADE_FIELDS)
        self.xw.writeheader()

    def tick(self, ts, price, score, r, eq, in_pos):
        self.tw.writerow([ts, repr(price), score, "" if r is None else round(r, 2),
                          round(eq, 4), int(in_pos)])
        self.tf.flush()

    def trade(self, t):
        self.xw.writerow(t)
        self.xf.flush()

    def close(self):
        self.tf.close()
        self.xf.close()


# ==================== מקורות מחיר ====================
def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "paper-bot/7"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def pick_pair(token):
    data = http_json(TOKEN_URL.format(token=token))
    pairs = [p for p in (data.get("pairs") or []) if p.get("chainId") == "solana"]
    if not pairs:
        raise SystemExit("לא נמצאו זוגות מסחר ב-Solana לטוקן הזה")
    liq = lambda p: float((p.get("liquidity") or {}).get("usd") or 0)
    best = max(pairs, key=liq)
    print(f"נבחר זוג: {best['baseToken']['symbol']}/{best['quoteToken']['symbol']} "
          f"| pair={best['pairAddress']} | נזילות ${liq(best):,.0f}")
    return best["pairAddress"]


def live_ticks(pair, interval):
    """נועל על זוג אחד - כך שהמחיר לא קופץ כשהזוג הנזיל ביותר מתחלף."""
    while True:
        ts = time.time()
        try:
            data = http_json(PAIR_URL.format(pair=pair))
            p = (data.get("pairs") or [None])[0]
            if p and p.get("priceUsd"):
                yield ts, float(p["priceUsd"])
        except Exception as e:
            print(f"[שגיאת רשת] {e}")
        time.sleep(interval)


def replay_ticks(path):
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            yield float(row["ts"]), float(row["price"])


def sim_ticks(n, vol, seed):
    rnd = random.Random(seed)
    price, drift = 1.0, 0.0
    for i in range(n):
        if i % 300 == 0:                       # משטרים: עולה / דשדוש / יורד
            drift = rnd.choice([-0.0008, 0.0, 0.0008])
        price *= math.exp(drift + rnd.gauss(0, vol))
        yield float(i), price


# ==================== main ====================
def main():
    ap = argparse.ArgumentParser(description="Paper trading bot v7")
    ap.add_argument("--mode", choices=["live", "replay", "sim"], default="sim")
    ap.add_argument("--token", default=WRAPPED_SOL)
    ap.add_argument("--pair", default=None, help="כתובת pair ספציפית (אחרת: הנזיל ביותר)")
    ap.add_argument("--input", default=None, help="ticks.csv להרצה חוזרת")
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--n", type=int, default=3000, help="דגימות בסימולציה")
    ap.add_argument("--vol", type=float, default=0.004, help="תנודתיות לדגימה בסימולציה")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--balance", type=float, default=100.0)
    ap.add_argument("--out", default="paper_out")
    args = ap.parse_args()

    cfg = Config(balance=args.balance)
    rec = Recorder(args.out)
    broker = Broker(cfg, on_trade=rec.trade)

    if args.mode == "live":
        pair = args.pair or pick_pair(args.token)
        src = live_ticks(pair, args.interval)
    elif args.mode == "replay":
        if not args.input:
            raise SystemExit("ב-replay צריך --input")
        src = replay_ticks(args.input)
    else:
        src = sim_ticks(args.n, args.vol, args.seed)

    print(f"=== Paper Bot v7 | מצב={args.mode} | יתרה=${cfg.balance:.2f} | "
          f"עמלה={cfg.fee*100:.2f}% | החלקה={cfg.slippage*100:.2f}% (לצד) ===")

    first = last = last_ts = None
    n_seen = 0
    try:
        for ts, price in src:
            n_seen += 1
            if first is None:
                first = price
            last, last_ts = price, ts
            score, r, eq = broker.step(ts, price)
            rec.tick(ts, price, score, r, eq, broker.pos is not None)
            if args.mode == "live" and n_seen % 12 == 0:
                rtxt = f"{r:.1f}" if r is not None else "-"
                print(f"[{time.strftime('%H:%M:%S')}] ${price:.6f} | ציון {score} | "
                      f"RSI {rtxt} | {'בפוזיציה' if broker.pos else 'ממתין'}")
            if broker.halt:
                print(f"\n🛑 {broker.halt} | יתרה: ${broker.cash:.2f}")
                break
    except KeyboardInterrupt:
        print("\nהופסק ידנית")

    if first is None:
        print("לא התקבלו נתוני מחיר")
        rec.close()
        return
    broker.force_close(last_ts, last)
    rec.close()
    s = broker.summary(first, last)
    print("\n=== סיכום ===")
    for k, v in s.items():
        print(f"{k:>18}: {v}")
    with open(os.path.join(args.out, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    print(f"\nקבצים נשמרו ב: {os.path.abspath(args.out)}")


if __name__ == "__main__":
    main()
