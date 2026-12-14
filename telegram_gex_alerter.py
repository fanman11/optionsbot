#!/usr/bin/env python3
"""
QUANTUM GEX // Institutional Whale Alerter (v2 - Fixed Geometry, Incremental Flow & Real Scorecard)
"""

import os
import json
import time
import threading
from datetime import datetime, date
from zoneinfo import ZoneInfo
from http.server import HTTPServer, BaseHTTPRequestHandler
import requests
import numpy as np
import pandas as pd
from scipy.stats import norm
import yfinance as yf

# ==============================================================================
# CONFIGURATION
# ==============================================================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID_HERE")

WATCHLIST = ["SPY", "QQQ", "NVDA", "TSLA", "AAPL", "AMD"]

MIN_VOL_OI_RATIO = 25.0
MIN_WHALE_PREMIUM = 5000000.0       # Cumulative day premium floor ($5M)
MIN_NEW_PREMIUM = 1000000.0         # New premium since last scan ($1M burst)
MIN_CONTRACT_PRICE = 1.00
MAX_CONTRACT_PRICE = 5.00
MAX_SPREAD_PCT = 12.5               # Enforced ONLY when Yahoo provides valid bid > 0 and ask > 0
CHECK_INTERVAL_SECONDS = 180
WIN_THRESHOLD_PCT = 10.0            # Realized simulated P&L win threshold
SILENT_TARGET_HITS = False

NY_TZ = ZoneInfo("America/New_York")
STATE_FILE = "bot_state.json"
PERFORMANCE_FILE = "alerts_performance.json"

US_HOLIDAYS = {
    "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26",
    "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06",
    "2027-11-25", "2027-12-24",
}
US_EARLY_CLOSES = {"2026-11-27", "2026-12-24", "2027-11-26"}

STATE_LOCK = threading.Lock()
LIVE_STATE = {
    "last_updated": None,
    "tickers": {},
    "alerts": [],
    "scan_logs": [],
    "stats": {"total_alerts": 0, "total_wins": 0, "win_rate": 0.0}
}


def ny_now() -> datetime:
    return datetime.now(NY_TZ)


def get_market_close_minutes(d: date) -> int:
    return 13 * 60 if d.strftime("%Y-%m-%d") in US_EARLY_CLOSES else 16 * 60


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d.strftime("%Y-%m-%d") not in US_HOLIDAYS


def is_market_open(now: datetime) -> bool:
    if not is_trading_day(now.date()):
        return False
    mins = now.hour * 60 + now.minute
    return (9 * 60 + 30) <= mins < get_market_close_minutes(now.date())


def compute_time_to_expiry_years(exp_str: str, now: datetime) -> float:
    try:
        exp_d = datetime.strptime(exp_str, "%Y-%m-%d").date()
        close_mins = get_market_close_minutes(exp_d)
        close_dt = datetime(exp_d.year, exp_d.month, exp_d.day, close_mins // 60, close_mins % 60, tzinfo=NY_TZ)
        seconds_left = max((close_dt - now).total_seconds(), 60.0)
        return seconds_left / (365.25 * 86400.0)
    except Exception:
        return 1.0 / 365.25


def clamp_iv(iv: float) -> float:
    if iv is None or np.isnan(iv) or iv <= 0.01:
        return 0.30
    return float(min(max(iv, 0.08), 2.00))


def format_elapsed(entry_iso: str, hit_dt: datetime) -> str:
    try:
        entry_dt = datetime.fromisoformat(entry_iso)
    except Exception:
        return "1 min"
    total_mins = max(int((hit_dt - entry_dt).total_seconds() // 60), 1)
    if total_mins < 60:
        return f"{total_mins} min" if total_mins == 1 else f"{total_mins} mins"
    hours, mins = divmod(total_mins, 60)
    return f"{hours}h {mins}m"


def add_scan_log(ticker: str, status: str, reason: str):
    entry = {
        "time": ny_now().strftime("%I:%M:%S %p ET"),
        "ticker": ticker,
        "status": status,
        "reason": reason
    }
    with STATE_LOCK:
        LIVE_STATE["scan_logs"].insert(0, entry)
        LIVE_STATE["scan_logs"] = LIVE_STATE["scan_logs"][:35]


class HealthAndApiHandler(BaseHTTPRequestHandler):
    def _send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self):
        if self.path.startswith("/api/status"):
            with STATE_LOCK:
                payload = json.dumps({
                    "last_updated": LIVE_STATE["last_updated"],
                    "tickers": list(LIVE_STATE["tickers"].values()),
                    "alerts": LIVE_STATE["alerts"],
                    "scan_logs": LIVE_STATE["scan_logs"],
                    "stats": LIVE_STATE["stats"]
                })
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(payload.encode("utf-8"))
        else:
            if os.path.exists("index.html"):
                with open("index.html", "rb") as hf:
                    html = hf.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(html)
            else:
                self.send_response(200)
                self.send_header("Content-type", "text/plain")
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(b"GEX ALERTER ACTIVE")

    def log_message(self, format, *args):
        return


def run_health_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthAndApiHandler)
    server.serve_forever()


def black_scholes_gamma(S, K, T, r=0.045, sigma=0.25):
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return 0.0
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
    return float(norm.pdf(d1) / (S * sigma * np.sqrt(T)))


def compute_repriced_zero_flip(spot: float, contracts_for_gex: list):
    if not contracts_for_gex:
        return None
    grid = np.linspace(spot * 0.92, spot * 1.08, 33)
    net_gammas = []
    for s_val in grid:
        total = 0.0
        for c in contracts_for_gex:
            g = black_scholes_gamma(s_val, c['strike'], c['T'], 0.045, c['iv'])
            total += c['sign'] * g * (s_val ** 2) * 0.01 * 100 * c['oi']
        net_gammas.append(total)

    for i in range(len(grid) - 1):
        g1, g2 = net_gammas[i], net_gammas[i + 1]
        if (g1 <= 0 < g2) or (g1 >= 0 > g2):
            frac = abs(g1) / (abs(g1) + abs(g2)) if (abs(g1) + abs(g2)) > 0 else 0.5
            return round(float(grid[i] + frac * (grid[i + 1] - grid[i])), 2)
    return None


def compute_odds_and_explain(trade):
    S = trade['spot']
    K = trade['strike']
    T = trade['T']
    iv = clamp_iv(trade.get('iv', 0.30))
    r = 0.045
    is_call = trade['type'] == 'CALL'

    exp_move_pct = iv * np.sqrt(T) * 100.0
    d2 = (np.log(S / K) + (r - 0.5 * iv ** 2) * T) / (iv * np.sqrt(T))
    prob_itm = min(max((norm.cdf(d2) if is_call else norm.cdf(-d2)) * 100.0, 1.0), 99.0)
    prob_touch = min(max(prob_itm * 2.0, prob_itm), 99.0)

    move_pct = ((K - S) / S) * 100.0
    move_str = f"{move_pct:+.1f}%"

    W = trade['target_wall']
    d1_w = (np.log(W / K) + (r + 0.5 * iv ** 2) * T) / (iv * np.sqrt(T))
    d2_w = d1_w - iv * np.sqrt(T)
    if is_call:
        raw_wall_price = max(W * norm.cdf(d1_w) - K * np.exp(-r * T) * norm.cdf(d2_w), max(W - K, 0.01))
    else:
        raw_wall_price = max(K * np.exp(-r * T) * norm.cdf(-d2_w) - W * norm.cdf(-d1_w), max(K - W, 0.01))

    is_0dte = T < (1.0 / 365.25)
    est_wall_price = raw_wall_price if is_0dte else raw_wall_price * 0.80
    est_wall_price = max(est_wall_price, max(W - K if is_call else K - W, 0.01))
    est_gain_pct = ((est_wall_price - trade['entry_mark']) / trade['entry_mark']) * 100.0 if trade['entry_mark'] > 0 else 0.0

    wall_short = "Call Wall" if is_call else "Put Wall"
    wall_word = "ceiling (Call Wall)" if is_call else "floor (Put Wall)"
    direction = "UP" if is_call else "DOWN"
    prem_m = trade['premium'] / 1e6
    new_m = trade['new_premium'] / 1e6

    if abs(move_pct) <= exp_move_pct:
        target_note = f"{trade['ticker']} needs a <b>{move_str}</b> move to reach ${K:.2f}, inside its 1-sigma swing (<b>&plusmn;{exp_move_pct:.1f}%</b>)."
    else:
        target_note = f"{trade['ticker']} needs a big <b>{move_str}</b> move to reach ${K:.2f} (larger than its 1-sigma swing of <b>&plusmn;{exp_move_pct:.1f}%</b>)."

    return (
        f"📊 <b>Odds &amp; Move Check:</b>\n"
        f"• <b>Needs to Move:</b> <b>{move_str}</b> to hit ${K:.2f} (1-sigma swing: <b>&plusmn;{exp_move_pct:.1f}%</b>)\n"
        f"• <b>Approx. Touch Odds:</b> <b>~{prob_touch:.0f}%</b> | <b>Finish ITM:</b> <b>~{prob_itm:.0f}%</b>\n"
        f"• <b>If It Hits {wall_short} (${W:.2f}) Today:</b> Est. <b>~${est_wall_price:.2f} ({est_gain_pct:+.0f}%)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"💡 <b>Why It Might Move {direction} (Caveat: Yahoo side unknown):</b>\n"
        f"1. <b>Fresh Volume Spike:</b> +<b>${new_m:.2f}M</b> added since last scan (<b>${prem_m:.2f}M</b> day total, {trade['vol_oi']:.0f}x yesterday's OI). <i>Note: Yahoo does not show buy vs. sell side.</i>\n"
        f"2. <b>Clear Road Ahead:</b> Next big OTM {wall_word} sits at <b>${W:.2f}</b> (<b>{trade['runway_pct']}%</b> runway).\n"
        f"3. <b>Target Size:</b> {target_note}"
    )


def format_expiry(exp_str: str) -> str:
    try:
        exp_dt = datetime.strptime(exp_str, "%Y-%m-%d").date()
        dte = (exp_dt - ny_now().date()).days
        dte_label = "0DTE Today" if dte == 0 else f"{dte} DTE"
        return f"{exp_dt.strftime('%b %d, %Y')} ({dte_label})"
    except Exception:
        return exp_str


def send_telegram_alert(message_html: str, reply_to_message_id: int = None, silent: bool = False):
    if TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "disable_notification": silent
    }
    if reply_to_message_id:
        payload["reply_to_message_id"] = reply_to_message_id
    try:
        r = requests.post(url, json=payload, timeout=5)
        if r.status_code == 200:
            return r.json().get("result", {}).get("message_id")
        return None
    except Exception as e:
        print(f"[!] Telegram send error: {e}")
        return None


def get_premarket_quote(symbol: str):
    t = yf.Ticker(symbol)
    daily = t.history(period="5d")
    if daily.empty:
        return None, None

    today_d = ny_now().date()
    prev_close = None
    for idx in reversed(range(len(daily))):
        bar_date = daily.index[idx].date()
        if bar_date < today_d:
            prev_close = float(daily['Close'].iloc[idx])
            break
    if prev_close is None:
        prev_close = float(daily['Close'].iloc[-1])

    pre = t.history(period="2d", interval="5m", prepost=True)
    live_price = float(pre['Close'].iloc[-1]) if not pre.empty else prev_close
    pct = ((live_price - prev_close) / prev_close) * 100.0 if prev_close > 0 else 0.0
    return live_price, pct


def get_otm_walls_and_flip(ticker_symbol: str, spot: float, now: datetime):
    t = yf.Ticker(ticker_symbol)
    expirations = t.options
    if not expirations:
        return spot * 1.01, spot * 0.99, None

    chosen = list(expirations[:2])
    for exp_str in expirations[2:]:
        dte = (datetime.strptime(exp_str, "%Y-%m-%d").date() - now.date()).days
        if dte >= 14:
            chosen.append(exp_str)
            break

    gex_by_strike = {}
    contracts_for_gex = []

    for exp_str in chosen:
        T = compute_time_to_expiry_years(exp_str, now)
        opt_chain = t.option_chain(exp_str)
        for opt_type, df_side in [("CALL", opt_chain.calls), ("PUT", opt_chain.puts)]:
            for _, row in df_side.iterrows():
                strike = float(row['strike'])
                oi = float(row.get('openInterest', 0) or 0)
                iv = clamp_iv(float(row.get('impliedVolatility', 0) or 0))
                if oi <= 0:
                    continue
                gamma = black_scholes_gamma(spot, strike, T, 0.045, iv)
                sign = 1.0 if opt_type == "CALL" else -1.0
                gex_val = sign * gamma * (spot ** 2) * 0.01 * 100 * oi
                contracts_for_gex.append({'strike': strike, 'T': T, 'iv': iv, 'oi': oi, 'sign': sign})
                rec = gex_by_strike.setdefault(strike, {'call_gex': 0.0, 'put_gex': 0.0})
                if sign > 0:
                    rec['call_gex'] += gex_val
                else:
                    rec['put_gex'] += gex_val

    if not gex_by_strike:
        return spot * 1.01, spot * 0.99, None

    otm_calls = {k: v['call_gex'] for k, v in gex_by_strike.items() if k >= spot * 1.003}
    if not otm_calls:
        otm_calls = {k: v['call_gex'] for k, v in gex_by_strike.items() if k > spot}
    call_wall = max(otm_calls, key=otm_calls.get) if otm_calls else spot * 1.01

    otm_puts = {k: v['put_gex'] for k, v in gex_by_strike.items() if k <= spot * 0.997}
    if not otm_puts:
        otm_puts = {k: v['put_gex'] for k, v in gex_by_strike.items() if k < spot}
    put_wall = min(otm_puts, key=otm_puts.get) if otm_puts else spot * 0.99

    zero_flip = compute_repriced_zero_flip(spot, contracts_for_gex)
    return call_wall, put_wall, zero_flip


def send_premarket_briefing():
    now = ny_now()
    _, es_pct = get_premarket_quote("ES=F")
    time.sleep(1.0)
    _, nq_pct = get_premarket_quote("NQ=F")
    time.sleep(1.0)

    es_str = f"{es_pct:+.2f}%" if es_pct is not None else "N/A"
    nq_str = f"{nq_pct:+.2f}%" if nq_pct is not None else "N/A"

    stock_lines = []
    for sym in WATCHLIST:
        try:
            price, pct = get_premarket_quote(sym)
            if price is None:
                stock_lines.append(f"• ⚪ <b>{sym}:</b> Data unavailable")
                continue
            call_wall, put_wall, zero_flip = get_otm_walls_and_flip(sym, price, now)
            icon = "🟢" if pct >= 0.25 else ("🔴" if pct <= -0.25 else "⚪")
            flip_txt = f"Flip <code>${zero_flip:.0f}</code> | " if zero_flip else ""
            stock_lines.append(
                f"• {icon} <b>{sym}:</b> <code>${price:.2f}</code> (<b>{pct:+.2f}%</b>) — "
                f"{flip_txt}Call Wall <code>${call_wall:.0f}</code> / Put Wall <code>${put_wall:.0f}</code>"
            )
        except Exception:
            stock_lines.append(f"• ⚪ <b>{sym}:</b> Error loading premarket")
        time.sleep(1.5)

    msg = (
        f"<b>🌅 [PREMARKET BRIEFING] 9:00 AM ET</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"📈 <b>Futures vs. Prior Close:</b> S&amp;P (<code>ES=F</code>) <b>{es_str}</b> | Nasdaq (<code>NQ=F</code>) <b>{nq_str}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"{chr(10).join(stock_lines)}\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"💡 <i>Scanning starts automatically at 9:30 AM ET.</i>"
    )
    send_telegram_alert(msg)


class PerformanceTracker:
    def __init__(self):
        self.active_trades = {}
        self.completed_today = []
        self.sent_events = {}
        self.last_seen_vol = {}
        self.alerted_today = set()
        self.last_reset_date = None
        self.load_state()
        self.load_history()

    def load_state(self):
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, "r") as f:
                    data = json.load(f)
                self.active_trades = data.get("active_trades", {})
                self.completed_today = data.get("completed_today", [])
                self.sent_events = data.get("sent_events", {})
                self.last_seen_vol = data.get("last_seen_vol", {})
                self.alerted_today = set(data.get("alerted_today", []))
                self.last_reset_date = data.get("last_reset_date")
            except Exception as e:
                print(f"Error loading state: {e}")

    def save_state(self):
        try:
            with open(STATE_FILE, "w") as f:
                json.dump({
                    "active_trades": self.active_trades,
                    "completed_today": self.completed_today,
                    "sent_events": self.sent_events,
                    "last_seen_vol": self.last_seen_vol,
                    "alerted_today": list(self.alerted_today),
                    "last_reset_date": self.last_reset_date
                }, f, indent=2)
        except Exception as e:
            print(f"Error saving state: {e}")

    def load_history(self):
        if os.path.exists(PERFORMANCE_FILE):
            try:
                with open(PERFORMANCE_FILE, "r") as f:
                    self.history = json.load(f)
            except Exception:
                self.history = {"total_alerts": 0, "total_wins": 0}
        else:
            self.history = {"total_alerts": 0, "total_wins": 0}
        self.sync_live_state()

    def save_history(self):
        try:
            with open(PERFORMANCE_FILE, "w") as f:
                json.dump(self.history, f, indent=2)
        except Exception as e:
            print(f"Error saving history: {e}")

    def sync_live_state(self):
        all_trades = list(self.active_trades.values()) + self.completed_today
        serializable_alerts = []
        for t in reversed(all_trades):
            serializable_alerts.append({
                "ticker": t["ticker"],
                "type": t["type"],
                "strike": t["strike"],
                "expiry": t["expiry"],
                "expiry_display": format_expiry(t["expiry"]),
                "entry_price": round(t["entry_mark"], 2),
                "max_price": round(t["max_mark"], 2),
                "max_gain_pct": round(t["max_gain_pct"], 1),
                "realized_pnl_pct": round(t.get("realized_pnl_pct", 0.0), 1),
                "premium": round(t["premium"], 0),
                "vol": int(t.get("vol", 0)),
                "oi": int(t.get("oi", 0)),
                "vol_oi": round(t.get("vol_oi", 0.0), 1),
                "runway_pct": t.get("runway_pct", 0.0),
                "target_wall": t.get("target_wall", 0.0),
                "alert_time": t["alert_time"],
                "milestones_hit": sorted(list(t.get("milestones_hit", []))),
                "milestone_times": t.get("milestone_times", {})
            })

        total = self.history.get("total_alerts", 0)
        wins = self.history.get("total_wins", 0)
        win_rate = round((wins / total) * 100, 1) if total > 0 else 0.0

        with STATE_LOCK:
            LIVE_STATE["alerts"] = serializable_alerts
            LIVE_STATE["stats"] = {"total_alerts": total, "total_wins": wins, "win_rate": win_rate}

    def register_alert(self, trade, message_id=None):
        cid = trade["contract_id"]
        now = ny_now()
        if cid not in self.active_trades:
            self.active_trades[cid] = {
                "ticker": trade["ticker"],
                "type": trade["type"],
                "strike": trade["strike"],
                "expiry": trade["expiry"],
                "entry_mark": trade["entry_mark"],
                "used_ask": trade["used_ask"],
                "premium": trade["premium"],
                "vol": trade["vol"],
                "oi": trade["oi"],
                "vol_oi": trade["vol_oi"],
                "runway_pct": trade["runway_pct"],
                "target_wall": trade["target_wall"],
                "max_mark": trade["entry_mark"],
                "min_mark": trade["entry_mark"],
                "max_gain_pct": 0.0,
                "mae_pct": 0.0,
                "half_sold_50": False,
                "stopped_out": False,
                "closed": False,
                "realized_pnl_pct": 0.0,
                "exit_reason": "OPEN",
                "milestones_hit": [],
                "milestone_times": {},
                "entry_iso": now.isoformat(),
                "entry_message_id": message_id,
                "alert_time": now.strftime("%I:%M %p ET")
            }
        elif message_id and not self.active_trades[cid].get("entry_message_id"):
            self.active_trades[cid]["entry_message_id"] = message_id
        self.save_state()
        self.sync_live_state()

    def update_and_check_exits(self, ticker_symbol, opt_chain, exp_str, now: datetime):
        updated = False
        eod_mins = get_market_close_minutes(now.date()) - 15
        cur_mins = now.hour * 60 + now.minute

        for cid, t in list(self.active_trades.items()):
            if t["ticker"] != ticker_symbol or t["expiry"] != exp_str or t.get("closed"):
                continue
            chain = opt_chain.calls if t["type"] == "CALL" else opt_chain.puts
            match = chain[(chain["strike"] - t["strike"]).abs() <= 0.01]
            if match.empty:
                continue

            row = match.iloc[0]
            bid = float(row.get("bid", 0) or 0)
            last = float(row.get("lastPrice", 0) or 0)
            exit_mark = bid if bid > 0 else last
            if exit_mark <= 0:
                continue

            effective_exit = exit_mark if bid > 0 else exit_mark * 0.90
            entry = t["entry_mark"]
            pct_now = ((effective_exit - entry) / entry) * 100.0

            if effective_exit > t["max_mark"]:
                t["max_mark"] = effective_exit
                t["max_gain_pct"] = max(t["max_gain_pct"], pct_now)
                updated = True
            if effective_exit < t["min_mark"]:
                t["min_mark"] = effective_exit
                t["mae_pct"] = min(t["mae_pct"], pct_now)
                updated = True

            elapsed = format_elapsed(t["entry_iso"], now)

            if pct_now >= 50.0 and 50 not in t["milestones_hit"]:
                t["milestones_hit"].append(50)
                t["milestone_times"]["50"] = elapsed
                t["half_sold_50"] = True
                self.dispatch_milestone(t, effective_exit, pct_now, elapsed, "✅ [TARGET HIT +50%]", "Simulated rule: sold 1/2 at +50%, stop moved to entry.")
                updated = True
            if pct_now >= 100.0 and 100 not in t["milestones_hit"]:
                t["milestones_hit"].append(100)
                t["milestone_times"]["100"] = elapsed
                self.dispatch_milestone(t, effective_exit, pct_now, elapsed, "🏆 [TARGET HIT +100% // 2X]", "Runner doubled.")
                updated = True
            if pct_now >= 200.0 and 200 not in t["milestones_hit"]:
                t["milestones_hit"].append(200)
                t["milestone_times"]["200"] = elapsed
                self.dispatch_milestone(t, effective_exit, pct_now, elapsed, "💎 [TARGET HIT +200%+]", "Mega gamma expansion.")
                updated = True

            if not t["half_sold_50"] and pct_now <= -30.0:
                t["realized_pnl_pct"] = pct_now
                t["exit_reason"] = "STOP -30%"
                t["closed"] = True
                updated = True
            elif t["half_sold_50"] and pct_now <= 0.0:
                t["realized_pnl_pct"] = 25.0
                t["exit_reason"] = "HALF +50% / BE"
                t["closed"] = True
                updated = True
            elif cur_mins >= eod_mins:
                if t["half_sold_50"]:
                    t["realized_pnl_pct"] = 0.5 * 50.0 + 0.5 * pct_now
                    t["exit_reason"] = "HALF +50% / EOD"
                else:
                    t["realized_pnl_pct"] = pct_now
                    t["exit_reason"] = "EOD BID MARK"
                t["closed"] = True
                updated = True
            else:
                t["realized_pnl_pct"] = (0.5 * 50.0 + 0.5 * pct_now) if t["half_sold_50"] else pct_now

            if t["closed"]:
                self.completed_today.append(self.active_trades.pop(cid))

        if updated:
            self.save_state()
            self.sync_live_state()

    def dispatch_milestone(self, t, current_price, gain, elapsed, header_tag, advice):
        exp_display = format_expiry(t["expiry"])
        msg = (
            f"<b>{header_tag} {t['ticker']} ${t['strike']:.0f}{t['type'][0]}</b>\n"
            f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
            f"<b>Contract:</b> <code>{t['ticker']} ${t['strike']:.2f} {t['type']}</code>\n"
            f"<b>Expiration:</b> <b>{exp_display}</b>\n"
            f"<b>Entry:</b> ${t['entry_mark']:.2f} &rarr; <b>Bid/Exit Mark: ${current_price:.2f} (+{gain:.1f}%)</b>\n"
            f"<b>Time to Target:</b> <b>{elapsed}</b>\n"
            f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
            f"💡 <i>{advice}</i>"
        )
        send_telegram_alert(msg, reply_to_message_id=t.get("entry_message_id"), silent=SILENT_TARGET_HITS)

    def check_scheduled_messages(self):
        now = ny_now()
        if not is_trading_day(now.date()):
            return
        today_str = now.strftime("%Y-%m-%d")
        mins = now.hour * 60 + now.minute
        close_mins = get_market_close_minutes(now.date())

        if (9 * 60) <= mins <= (9 * 60 + 15) and self.sent_events.get("premarket") != today_str:
            self.sent_events["premarket"] = today_str
            self.save_state()
            send_premarket_briefing()

        if (9 * 60 + 30) <= mins <= (9 * 60 + 40) and self.sent_events.get("open") != today_str:
            self.sent_events["open"] = today_str
            if self.last_reset_date != today_str:
                self.last_seen_vol.clear()
                self.alerted_today.clear()
                self.completed_today.clear()
                self.last_reset_date = today_str
            self.save_state()
            self.sync_live_state()
            send_telegram_alert(
                "<b>🔔 [MARKET OPEN] Main Whale Bot Online</b>\n"
                f"Scanning {', '.join(WATCHLIST)} every {CHECK_INTERVAL_SECONDS}s (ET)."
            )

        if (12 * 60 + 30) <= mins <= (12 * 60 + 40) and self.sent_events.get("midday") != today_str and close_mins > (13 * 60):
            self.sent_events["midday"] = today_str
            self.save_state()
            send_telegram_alert(
                "<b>☀️ [MID-DAY CHECK-IN] Main Bot Running</b>\n"
                f"Active alerts tracked today: <b>{len(self.active_trades)}</b>"
            )

        if close_mins <= mins <= (close_mins + 4) and self.sent_events.get("close") != today_str:
            self.sent_events["close"] = today_str
            self.save_state()
            send_telegram_alert(
                "<b>🔕 [MARKET CLOSED] Main Bot Paused</b>\n"
                "Scanning paused until next market open. Scorecard coming in 5 mins."
            )

        if (close_mins + 5) <= mins <= (close_mins + 25) and self.sent_events.get("scorecard") != today_str:
            self.sent_events["scorecard"] = today_str
            all_trades = [t for t in self.completed_today] + [
                t for t in self.active_trades.values() if t["entry_iso"].startswith(today_str)
            ]
            total_alerts = len(all_trades)

            if total_alerts == 0:
                self.save_state()
                total_hist = self.history.get("total_alerts", 0)
                wins_hist = self.history.get("total_wins", 0)
                cum_wr = (wins_hist / total_hist) * 100 if total_hist > 0 else 0.0
                send_telegram_alert(
                    "<b>📊 [DAILY SCORECARD // SIMULATED EXIT]</b>\n"
                    "═══════════════════\n"
                    "<b>Alerts Today:</b> 0 (No fresh bursts cleared filters today)\n"
                    f"📈 <b>All-Time Win Rate:</b> <b>{cum_wr:.1f}%</b> ({wins_hist}/{total_hist})"
                )
                return

            wins = [t for t in all_trades if t["realized_pnl_pct"] >= WIN_THRESHOLD_PCT]
            win_count = len(wins)
            win_rate = (win_count / total_alerts) * 100
            avg_pnl = np.mean([t["realized_pnl_pct"] for t in all_trades])

            self.history["total_alerts"] += total_alerts
            self.history["total_wins"] += win_count
            cum_win_rate = (self.history["total_wins"] / self.history["total_alerts"]) * 100
            self.save_history()
            self.save_state()
            self.sync_live_state()

            card_rows = []
            for t in sorted(all_trades, key=lambda x: x["realized_pnl_pct"], reverse=True):
                status_icon = "✅" if t["realized_pnl_pct"] >= WIN_THRESHOLD_PCT else "❌"
                card_rows.append(
                    f"• {status_icon} <code>{t['ticker']} ${t['strike']:.0f}{t['type'][0]} ({t['expiry']})</code>: "
                    f"Sim P&amp;L <b>{t['realized_pnl_pct']:+.1f}%</b> ({t['exit_reason']} | Peak {t['max_gain_pct']:+.1f}% | MAE {t['mae_pct']:+.1f}%)"
                )

            msg = (
                f"<b>📊 [DAILY SCORECARD // SIMULATED EXIT]</b>\n"
                f"═══════════════════\n"
                f"<b>Alerts Today:</b> {total_alerts} | <b>Win Rate (&ge; +{WIN_THRESHOLD_PCT:.0f}%):</b> <b>{win_rate:.1f}%</b>\n"
                f"<b>Avg Simulated P&amp;L:</b> <b>{avg_pnl:+.1f}%</b>\n"
                f"═══════════════════\n"
                f"{chr(10).join(card_rows)}\n"
                f"═══════════════════\n"
                f"📈 <b>All-Time Win Rate:</b> <b>{cum_win_rate:.1f}%</b> ({self.history['total_wins']}/{self.history['total_alerts']})"
            )
            send_telegram_alert(msg)


class MegaWhaleAlerter:
    def __init__(self):
        self.tracker = PerformanceTracker()

    def scan_ticker(self, ticker_symbol: str):
        now = ny_now()
        ticker = yf.Ticker(ticker_symbol)
        history = ticker.history(period="1d")
        if history.empty:
            with STATE_LOCK:
                LIVE_STATE["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
            add_scan_log(ticker_symbol, "FILTERED", "No price data (Yahoo rate limit / 429)")
            return
        spot = float(history['Close'].iloc[-1])

        expirations = ticker.options
        if not expirations:
            with STATE_LOCK:
                LIVE_STATE["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
            add_scan_log(ticker_symbol, "FILTERED", "No options returned (Yahoo rate limit / 429)")
            return

        chosen_exps = list(expirations[:2])
        for exp_str in expirations[2:]:
            dte = (datetime.strptime(exp_str, "%Y-%m-%d").date() - now.date()).days
            if dte >= 14:
                chosen_exps.append(exp_str)
                break

        gex_by_strike = {}
        contracts_for_gex = []
        candidates = []
        max_vol_oi_seen = 0.0

        for exp_str in chosen_exps:
            T = compute_time_to_expiry_years(exp_str, now)
            opt_chain = ticker.option_chain(exp_str)
            self.tracker.update_and_check_exits(ticker_symbol, opt_chain, exp_str, now)

            for opt_type, df_side in [("CALL", opt_chain.calls), ("PUT", opt_chain.puts)]:
                for _, row in df_side.iterrows():
                    strike = float(row['strike'])
                    oi = float(row.get('openInterest', 0) or 0)
                    vol = float(row.get('volume', 0) or 0)
                    iv = clamp_iv(float(row.get('impliedVolatility', 0) or 0))
                    last_price = float(row.get('lastPrice', 0) or 0)
                    bid = float(row.get('bid', 0) or 0)
                    ask = float(row.get('ask', 0) or 0)

                    if oi > 0:
                        max_vol_oi_seen = max(max_vol_oi_seen, vol / oi)
                        gamma = black_scholes_gamma(spot, strike, T, 0.045, iv)
                        sign = 1.0 if opt_type == "CALL" else -1.0
                        gex_val = sign * gamma * (spot ** 2) * 0.01 * 100 * oi
                        contracts_for_gex.append({'strike': strike, 'T': T, 'iv': iv, 'oi': oi, 'sign': sign})
                        rec = gex_by_strike.setdefault(strike, {'call_gex': 0.0, 'put_gex': 0.0, 'net_gex': 0.0})
                        if sign > 0:
                            rec['call_gex'] += gex_val
                        else:
                            rec['put_gex'] += gex_val
                        rec['net_gex'] += gex_val

                    cid = f"{ticker_symbol}_{opt_type[0]}_{strike}_{exp_str}"
                    prev_vol = self.tracker.last_seen_vol.get(cid, 0.0)
                    new_vol = max(vol - prev_vol, 0.0)
                    self.tracker.last_seen_vol[cid] = vol

                    if cid in self.tracker.alerted_today:
                        continue

                    entry_mark = ask if ask > 0 else last_price
                    if not (MIN_CONTRACT_PRICE <= entry_mark <= MAX_CONTRACT_PRICE):
                        continue

                    if bid > 0 and ask > 0:
                        mid = (bid + ask) / 2.0
                        spread_pct = ((ask - bid) / mid) * 100.0 if mid > 0 else 0.0
                        if spread_pct > MAX_SPREAD_PCT:
                            continue

                    premium = vol * last_price * 100.0
                    new_premium = new_vol * last_price * 100.0
                    vol_oi = vol / oi if oi > 0 else 0.0

                    if vol_oi >= MIN_VOL_OI_RATIO and premium >= MIN_WHALE_PREMIUM and new_premium >= MIN_NEW_PREMIUM:
                        candidates.append({
                            'ticker': ticker_symbol, 'spot': spot, 'type': opt_type, 'strike': strike,
                            'expiry': exp_str, 'T': T, 'iv': iv, 'vol': vol, 'new_vol': new_vol, 'oi': oi,
                            'vol_oi': vol_oi, 'price': last_price, 'entry_mark': entry_mark,
                            'used_ask': ask > 0, 'contract_cost': entry_mark * 100.0,
                            'premium': premium, 'new_premium': new_premium, 'contract_id': cid
                        })

        self.tracker.save_state()

        if not gex_by_strike:
            return

        otm_calls = {k: v['call_gex'] for k, v in gex_by_strike.items() if k >= spot * 1.003}
        if not otm_calls:
            otm_calls = {k: v['call_gex'] for k, v in gex_by_strike.items() if k > spot}
        call_wall = max(otm_calls, key=otm_calls.get) if otm_calls else spot * 1.01

        otm_puts = {k: v['put_gex'] for k, v in gex_by_strike.items() if k <= spot * 0.997}
        if not otm_puts:
            otm_puts = {k: v['put_gex'] for k, v in gex_by_strike.items() if k < spot}
        put_wall = min(otm_puts, key=otm_puts.get) if otm_puts else spot * 0.99

        zero_flip = compute_repriced_zero_flip(spot, contracts_for_gex)
        total_net_gex_m = round(sum(v['net_gex'] for v in gex_by_strike.values()) / 1e6, 1)

        strikes_payload = [
            {
                "strike": float(k),
                "call_gex": round(v['call_gex'] / 1e6, 1),
                "put_gex": round(v['put_gex'] / 1e6, 1),
                "net_gex": round(v['net_gex'] / 1e6, 1)
            }
            for k, v in sorted(gex_by_strike.items())
            if spot * 0.92 <= k <= spot * 1.08
        ]

        with STATE_LOCK:
            LIVE_STATE["tickers"][ticker_symbol] = {
                "ticker": ticker_symbol, "spot": round(spot, 2),
                "net_gex": total_net_gex_m,
                "zero_flip": round(zero_flip, 2) if zero_flip else round(spot, 2),
                "call_wall": round(call_wall, 2), "put_wall": round(put_wall, 2),
                "strikes": strikes_payload
            }
            LIVE_STATE["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

        passing = []
        filtered_reasons = []
        for trade in candidates:
            exp_move_pct = trade['iv'] * np.sqrt(trade['T']) * 100.0
            min_rw = max(0.4 * exp_move_pct, 0.4)
            max_rw = max(1.5 * exp_move_pct, 3.0)

            if trade['type'] == 'CALL':
                if not (spot < trade['strike'] <= call_wall):
                    filtered_reasons.append(f"Filtered {ticker_symbol} ${trade['strike']:.0f}C: Strike not between Spot (${spot:.2f}) and Call Wall (${call_wall:.2f})")
                    continue
                runway_pct = ((call_wall - spot) / spot) * 100.0
                target_wall = call_wall
                if zero_flip is not None and spot < zero_flip:
                    filtered_reasons.append(f"Filtered {ticker_symbol} ${trade['strike']:.0f}C: Below Repriced Flip (${zero_flip:.2f})")
                    continue
            else:
                if not (put_wall <= trade['strike'] < spot):
                    filtered_reasons.append(f"Filtered {ticker_symbol} ${trade['strike']:.0f}P: Strike not between Put Wall (${put_wall:.2f}) and Spot (${spot:.2f})")
                    continue
                runway_pct = ((spot - put_wall) / spot) * 100.0
                target_wall = put_wall
                if zero_flip is not None and spot >= zero_flip:
                    filtered_reasons.append(f"Filtered {ticker_symbol} ${trade['strike']:.0f}P: Above Repriced Flip (${zero_flip:.2f})")
                    continue

            if not (min_rw <= runway_pct <= max_rw):
                filtered_reasons.append(f"Filtered {ticker_symbol} ${trade['strike']:.0f}{trade['type'][0]}: Runway {runway_pct:.2f}% outside [{min_rw:.1f}%-{max_rw:.1f}%]")
                continue

            trade['runway_pct'] = round(runway_pct, 2)
            trade['target_wall'] = round(target_wall, 2)
            passing.append(trade)

        if passing:
            passing.sort(key=lambda x: x['new_premium'], reverse=True)
            top = passing[0]
            self.tracker.alerted_today.add(top['contract_id'])
            msg_id = self.dispatch_whale_alert(top)
            self.tracker.register_alert(top, message_id=msg_id)
            add_scan_log(ticker_symbol, "ALERT", f"Sent ${top['strike']:.0f}{top['type'][0]} | +${top['new_premium']/1e6:.2f}M burst | Runway {top['runway_pct']}%")
        elif filtered_reasons:
            add_scan_log(ticker_symbol, "FILTERED", filtered_reasons[0])
        else:
            add_scan_log(ticker_symbol, "QUIET", f"No fresh $1M+ burst on $5M+ / 25x Vol/OI (max: {max_vol_oi_seen:.1f}x)")

    def dispatch_whale_alert(self, trade):
        is_call = trade['type'] == 'CALL'
        badge = "🟢 CALL FLOW" if is_call else "🔴 PUT FLOW"
        wall_label = "Call Wall" if is_call else "Put Wall"
        exp_display = format_expiry(trade['expiry'])
        odds_block = compute_odds_and_explain(trade)
        entry_src = "Ask" if trade['used_ask'] else "Last"

        msg = (
            f"<b>🚨 [NEW FLOW BURST] {badge}: {trade['ticker']}</b>\n"
            f"🟢 <b>OTM RUNWAY PASS</b>\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"<b>Contract:</b> <code>{trade['ticker']} ${trade['strike']:.2f} {trade['type']}</code>\n"
            f"<b>Expiration:</b> <b>{exp_display}</b>\n"
            f"<b>Entry ({entry_src}):</b> <b>${trade['entry_mark']:.2f}</b> (${trade['contract_cost']:,.0f} / contract)\n"
            f"<b>New Volume Burst:</b> +<b>{int(trade['new_vol']):,}</b> (+<b>${trade['new_premium'] / 1e6:.2f}M</b>)\n"
            f"<b>Day Vol / OI:</b> <b>{int(trade['vol']):,}</b> / <b>{int(trade['oi']):,}</b> (<b>{trade['vol_oi']:.1f}x</b>)\n"
            f"<b>Day Total Premium:</b> <b>${trade['premium'] / 1e6:.2f} Million</b>\n"
            f"<b>Runway to {wall_label}:</b> <b>{trade['runway_pct']}%</b> (Target: ${trade['target_wall']:.2f})\n"
            f"<b>Underlying Spot:</b> ${trade['spot']:.2f}\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"{odds_block}"
        )
        return send_telegram_alert(msg)

    def start_monitoring(self):
        send_telegram_alert(
            "<b>🎯 MAIN WHALE BOT DEPLOYED (v2)</b>\n"
            "• <b>Upgrades:</b> OTM Walls &bull; Repriced Flip &bull; Incremental Volume &bull; Simulated Exit Scorecard\n"
            "• <b>Schedule:</b> 9:00 AM Premarket | 9:30 Open | 12:30 Mid-Day | 4:00 Close | 4:05 Scorecard (ET)"
        )

        while True:
            now = ny_now()
            self.tracker.check_scheduled_messages()

            if is_market_open(now):
                for ticker in WATCHLIST:
                    try:
                        self.scan_ticker(ticker)
                    except Exception as e:
                        with STATE_LOCK:
                            LIVE_STATE["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
                        add_scan_log(ticker, "FILTERED", f"Scan error: {str(e)[:60]}")
                    time.sleep(2.5)
                time.sleep(CHECK_INTERVAL_SECONDS)
            else:
                time.sleep(30)


if __name__ == "__main__":
    t = threading.Thread(target=run_health_server, daemon=True)
    t.start()

    alerter = MegaWhaleAlerter()
    alerter.start_monitoring()
