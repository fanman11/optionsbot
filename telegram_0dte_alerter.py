#!/usr/bin/env python3
"""
QUANTUM GEX // 0DTE Gamma Squeeze Alerter (v2 - Clock-Time T, OTM Walls, Incremental Flow & Real Scorecard)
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

WATCHLIST = ["SPY", "QQQ", "IWM", "NVDA", "TSLA", "AMD", "META"]

MIN_VOL_OI_RATIO = 40.0
MIN_WHALE_PREMIUM = 1000000.0       # Cumulative day premium floor ($1M)
MIN_NEW_PREMIUM = 250000.0          # New premium burst since last scan ($250K)
MIN_CONTRACT_PRICE = 0.05
MAX_CONTRACT_PRICE = 1.00
MAX_SPREAD_PCT = 15.0               # Enforced ONLY when Yahoo provides valid bid > 0 and ask > 0
CHECK_INTERVAL_SECONDS = 180
WIN_THRESHOLD_PCT = 15.0            # Realized simulated P&L win threshold
SILENT_TARGET_HITS = False

NY_TZ = ZoneInfo("America/New_York")
STATE_FILE = "0dte_state.json"
PERFORMANCE_FILE = "0dte_performance.json"

US_HOLIDAYS = {
    "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26",
    "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06",
    "2027-11-25", "2027-12-24",
}
US_EARLY_CLOSES = {"2026-11-27", "2026-12-24", "2027-11-26"}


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
        return 0.25 / 365.25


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


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"0DTE LOTTO ALERTER ACTIVE")

    def log_message(self, format, *args):
        return


def run_health_server():
    port = int(os.getenv("PORT", 8081))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()


def black_scholes_gamma(S, K, T, r=0.045, sigma=0.25):
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return 0.0
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
    return float(norm.pdf(d1) / (S * sigma * np.sqrt(T)))


def compute_repriced_zero_flip(spot: float, contracts_for_gex: list):
    if not contracts_for_gex:
        return None
    grid = np.linspace(spot * 0.94, spot * 1.06, 25)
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
        est_wall_price = max(W * norm.cdf(d1_w) - K * np.exp(-r * T) * norm.cdf(d2_w), max(W - K, 0.01))
    else:
        est_wall_price = max(K * np.exp(-r * T) * norm.cdf(-d2_w) - W * norm.cdf(-d1_w), max(K - W, 0.01))
    est_gain_pct = ((est_wall_price - trade['entry_mark']) / trade['entry_mark']) * 100.0 if trade['entry_mark'] > 0 else 0.0

    wall_short = "Call Wall" if is_call else "Put Wall"
    wall_word = "ceiling (Call Wall)" if is_call else "floor (Put Wall)"
    direction = "UP" if is_call else "DOWN"
    prem_m = trade['premium'] / 1e6
    new_k = trade['new_premium'] / 1e3

    if abs(move_pct) <= exp_move_pct:
        target_note = f"{trade['ticker']} needs a <b>{move_str}</b> move today to reach ${K:.2f}, inside its remaining 1-sigma swing (<b>&plusmn;{exp_move_pct:.1f}%</b>)."
    else:
        target_note = f"{trade['ticker']} needs a big <b>{move_str}</b> move today to reach ${K:.2f} (larger than its remaining 1-sigma swing of <b>&plusmn;{exp_move_pct:.1f}%</b>)."

    return (
        f"📊 <b>Odds &amp; Move Check:</b>\n"
        f"• <b>Needs to Move:</b> <b>{move_str}</b> to hit ${K:.2f} (1-sigma remaining: <b>&plusmn;{exp_move_pct:.1f}%</b>)\n"
        f"• <b>Approx. Touch Odds:</b> <b>~{prob_touch:.0f}%</b> | <b>Finish ITM:</b> <b>~{prob_itm:.0f}%</b>\n"
        f"• <b>If It Hits {wall_short} (${W:.2f}) Today:</b> Est. <b>~${est_wall_price:.2f} ({est_gain_pct:+.0f}%)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"💡 <b>Why It Might Move {direction} (Caveat: Yahoo side unknown):</b>\n"
        f"1. <b>Fresh 0DTE Burst:</b> +<b>${new_k:,.0f}K</b> added since last scan (<b>${prem_m:.2f}M</b> day total, {trade['vol_oi']:.0f}x yesterday's OI). <i>Note: Yahoo does not show buy vs. sell side.</i>\n"
        f"2. <b>Clear Road Ahead:</b> Next big OTM {wall_word} sits at <b>${W:.2f}</b> (<b>{trade['runway_pct']}%</b> runway).\n"
        f"3. <b>Target Size:</b> {target_note}"
    )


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


class ZeroDtePerformanceTracker:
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
                print(f"Error loading 0DTE state: {e}")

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
            print(f"Error saving 0DTE state: {e}")

    def load_history(self):
        if os.path.exists(PERFORMANCE_FILE):
            try:
                with open(PERFORMANCE_FILE, "r") as f:
                    self.history = json.load(f)
            except Exception:
                self.history = {"total_alerts": 0, "total_wins": 0}
        else:
            self.history = {"total_alerts": 0, "total_wins": 0}

    def save_history(self):
        try:
            with open(PERFORMANCE_FILE, "w") as f:
                json.dump(self.history, f, indent=2)
        except Exception as e:
            print(f"Error saving 0DTE history: {e}")

    def register_alert(self, trade, message_id=None):
        cid = trade["contract_id"]
        now = ny_now()
        if cid not in self.active_trades:
            self.active_trades[cid] = {
                "ticker": trade["ticker"], "type": trade["type"], "strike": trade["strike"],
                "expiry": trade["expiry"], "entry_mark": trade["entry_mark"],
                "max_mark": trade["entry_mark"], "min_mark": trade["entry_mark"],
                "max_gain_pct": 0.0, "mae_pct": 0.0, "half_sold_100": False,
                "closed": False, "realized_pnl_pct": 0.0, "exit_reason": "OPEN",
                "milestones_hit": [], "milestone_times": {},
                "entry_iso": now.isoformat(), "entry_message_id": message_id
            }
            self.save_state()

    def update_and_check_exits(self, ticker_symbol, opt_chain, now: datetime):
        updated = False
        eod_mins = get_market_close_minutes(now.date()) - 15
        cur_mins = now.hour * 60 + now.minute

        for cid, t in list(self.active_trades.items()):
            if t["ticker"] != ticker_symbol or t.get("closed"):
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

            if pct_now >= 100.0 and 100 not in t["milestones_hit"]:
                t["milestones_hit"].append(100)
                t["milestone_times"]["100"] = elapsed
                t["half_sold_100"] = True
                self.dispatch_milestone(t, effective_exit, pct_now, elapsed, "✅ [0DTE TARGET +100% // 2X]", "Simulated rule: sold 1/2 at +100%, stop moved to entry.")
                updated = True
            if pct_now >= 250.0 and 250 not in t["milestones_hit"]:
                t["milestones_hit"].append(250)
                t["milestone_times"]["250"] = elapsed
                self.dispatch_milestone(t, effective_exit, pct_now, elapsed, "🏆 [0DTE TARGET +250%]", "Huge gamma runner.")
                updated = True
            if pct_now >= 500.0 and 500 not in t["milestones_hit"]:
                t["milestones_hit"].append(500)
                t["milestone_times"]["500"] = elapsed
                self.dispatch_milestone(t, effective_exit, pct_now, elapsed, "💎 [0DTE TARGET +500%+]", "Nuclear gamma squeeze.")
                updated = True

            if not t["half_sold_100"] and pct_now <= -35.0:
                t["realized_pnl_pct"] = pct_now
                t["exit_reason"] = "STOP -35%"
                t["closed"] = True
                updated = True
            elif t["half_sold_100"] and pct_now <= 0.0:
                t["realized_pnl_pct"] = 50.0
                t["exit_reason"] = "HALF +100% / BE"
                t["closed"] = True
                updated = True
            elif cur_mins >= eod_mins:
                if t["half_sold_100"]:
                    t["realized_pnl_pct"] = 0.5 * 100.0 + 0.5 * pct_now
                    t["exit_reason"] = "HALF +100% / EOD"
                else:
                    t["realized_pnl_pct"] = pct_now
                    t["exit_reason"] = "EOD BID MARK"
                t["closed"] = True
                updated = True
            else:
                t["realized_pnl_pct"] = (0.5 * 100.0 + 0.5 * pct_now) if t["half_sold_100"] else pct_now

            if t["closed"]:
                self.completed_today.append(self.active_trades.pop(cid))

        if updated:
            self.save_state()

    def dispatch_milestone(self, t, current_price, gain, elapsed, header_tag, advice):
        msg = (
            f"<b>{header_tag} {t['ticker']} ${t['strike']:.0f}{t['type'][0]}</b>\n"
            f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
            f"<b>Contract:</b> <code>{t['ticker']} ${t['strike']:.2f} {t['type']} (0DTE Today)</code>\n"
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

        if (9 * 60 + 30) <= mins <= (9 * 60 + 40) and self.sent_events.get("open") != today_str:
            self.sent_events["open"] = today_str
            if self.last_reset_date != today_str:
                self.last_seen_vol.clear()
                self.alerted_today.clear()
                self.completed_today.clear()
                self.active_trades.clear()
                self.last_reset_date = today_str
            self.save_state()
            send_telegram_alert(f"<b>⚡ [MARKET OPEN] 0DTE Bot Online</b>\nScanning {', '.join(WATCHLIST)} every {CHECK_INTERVAL_SECONDS}s (ET).")

        if (12 * 60 + 30) <= mins <= (12 * 60 + 40) and self.sent_events.get("midday") != today_str and close_mins > (13 * 60):
            self.sent_events["midday"] = today_str
            self.save_state()
            send_telegram_alert(f"<b>☀️ [MID-DAY CHECK-IN] 0DTE Bot Running</b>\nActive 0DTE alerts today: <b>{len(self.active_trades)}</b>")

        if close_mins <= mins <= (close_mins + 4) and self.sent_events.get("close") != today_str:
            self.sent_events["close"] = today_str
            self.save_state()
            send_telegram_alert("<b>🔕 [MARKET CLOSED] 0DTE Bot Paused</b>\n0DTE scanning paused until next market open. Summary coming in 5 mins.")

        if (close_mins + 5) <= mins <= (close_mins + 25) and self.sent_events.get("scorecard") != today_str:
            self.sent_events["scorecard"] = today_str
            all_trades = self.completed_today + list(self.active_trades.values())
            total_alerts = len(all_trades)

            if total_alerts == 0:
                self.save_state()
                total_hist = self.history.get("total_alerts", 0)
                wins_hist = self.history.get("total_wins", 0)
                cum_wr = (wins_hist / total_hist) * 100 if total_hist > 0 else 0.0
                send_telegram_alert(
                    "<b>📊 [0DTE DAILY SCORECARD // SIMULATED EXIT]</b>\n"
                    "═══════════════════\n"
                    "<b>0DTE Signals Today:</b> 0 (No fresh bursts cleared filters today)\n"
                    f"📈 <b>All-Time 0DTE Win Rate:</b> <b>{cum_wr:.1f}%</b> ({wins_hist}/{total_hist})"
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

            card_rows = []
            for t in sorted(all_trades, key=lambda x: x["realized_pnl_pct"], reverse=True):
                status_icon = "✅" if t["realized_pnl_pct"] >= WIN_THRESHOLD_PCT else "❌"
                card_rows.append(
                    f"• {status_icon} <code>{t['ticker']} ${t['strike']:.0f}{t['type'][0]}</code>: "
                    f"Sim P&amp;L <b>{t['realized_pnl_pct']:+.1f}%</b> ({t['exit_reason']} | Peak {t['max_gain_pct']:+.1f}% | MAE {t['mae_pct']:+.1f}%)"
                )

            msg = (
                f"<b>📊 [0DTE DAILY SCORECARD // SIMULATED EXIT]</b>\n"
                f"═══════════════════\n"
                f"<b>Signals:</b> {total_alerts} | <b>Win Rate:</b> <b>{win_rate:.1f}%</b> | <b>Avg Sim P&amp;L:</b> <b>{avg_pnl:+.1f}%</b>\n"
                f"═══════════════════\n"
                f"{chr(10).join(card_rows)}\n"
                f"═══════════════════\n"
                f"📈 <b>All-Time 0DTE Win Rate:</b> <b>{cum_win_rate:.1f}%</b>"
            )
            send_telegram_alert(msg)


class ZeroDteLottoAlerter:
    def __init__(self):
        self.tracker = ZeroDtePerformanceTracker()

    def scan_ticker(self, ticker_symbol: str):
        now = ny_now()
        ticker = yf.Ticker(ticker_symbol)
        history = ticker.history(period="1d")
        if history.empty:
            return
        spot = float(history['Close'].iloc[-1])

        expirations = ticker.options
        if not expirations:
            return

        today_str = now.strftime("%Y-%m-%d")
        zero_dte = [exp for exp in expirations[:2] if exp == today_str]
        if not zero_dte:
            return

        exp_str = zero_dte[0]
        opt_chain = ticker.option_chain(exp_str)
        self.tracker.update_and_check_exits(ticker_symbol, opt_chain, now)

        T = compute_time_to_expiry_years(exp_str, now)
        gex_by_strike = {}
        contracts_for_gex = []
        candidates = []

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
                    gamma = black_scholes_gamma(spot, strike, T, 0.045, iv)
                    sign = 1.0 if opt_type == "CALL" else -1.0
                    gex_val = sign * gamma * (spot ** 2) * 0.01 * 100 * oi
                    contracts_for_gex.append({'strike': strike, 'T': T, 'iv': iv, 'oi': oi, 'sign': sign})
                    rec = gex_by_strike.setdefault(strike, {'call_gex': 0.0, 'put_gex': 0.0})
                    if sign > 0:
                        rec['call_gex'] += gex_val
                    else:
                        rec['put_gex'] += gex_val

                cid = f"{ticker_symbol}_0DTE_{opt_type[0]}_{strike}_{exp_str}"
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
                        'ticker': ticker_symbol, 'spot': spot, 'type': opt_type,
                        'strike': strike, 'expiry': exp_str, 'T': T, 'iv': iv,
                        'vol': vol, 'new_vol': new_vol, 'oi': oi, 'vol_oi': vol_oi,
                        'price': last_price, 'entry_mark': entry_mark, 'used_ask': ask > 0,
                        'contract_cost': entry_mark * 100.0, 'premium': premium,
                        'new_premium': new_premium, 'contract_id': cid
                    })

        self.tracker.save_state()

        if not gex_by_strike or not candidates:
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

        passing = []
        for t in candidates:
            exp_move_pct = t['iv'] * np.sqrt(t['T']) * 100.0
            min_rw = max(0.4 * exp_move_pct, 0.3)
            max_rw = max(1.5 * exp_move_pct, 2.5)

            if t['type'] == 'CALL':
                if not (spot < t['strike'] <= call_wall):
                    continue
                if zero_flip is not None and spot < zero_flip:
                    continue
                runway = ((call_wall - spot) / spot) * 100.0
                if min_rw <= runway <= max_rw:
                    t['runway_pct'] = round(runway, 2)
                    t['target_wall'] = round(call_wall, 2)
                    passing.append(t)
            else:
                if not (put_wall <= t['strike'] < spot):
                    continue
                if zero_flip is not None and spot >= zero_flip:
                    continue
                runway = ((spot - put_wall) / spot) * 100.0
                if min_rw <= runway <= max_rw:
                    t['runway_pct'] = round(runway, 2)
                    t['target_wall'] = round(put_wall, 2)
                    passing.append(t)

        if passing:
            passing.sort(key=lambda x: x['new_premium'], reverse=True)
            top = passing[0]
            self.tracker.alerted_today.add(top['contract_id'])
            msg_id = self.dispatch_0dte_alert(top)
            self.tracker.register_alert(top, message_id=msg_id)

    def dispatch_0dte_alert(self, trade):
        is_call = trade['type'] == 'CALL'
        badge = "⚡ 0DTE CALL FLOW" if is_call else "💥 0DTE PUT FLOW"
        wall_label = "Call Wall" if is_call else "Put Wall"
        odds_block = compute_odds_and_explain(trade)
        entry_src = "Ask" if trade['used_ask'] else "Last"

        msg = (
            f"<b>🚨 [NEW 0DTE BURST] {badge}</b>\n"
            f"🟢 <b>OTM RUNWAY PASS</b>\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"<b>Contract:</b> <code>{trade['ticker']} ${trade['strike']:.2f} {trade['type']}</code>\n"
            f"<b>Expiration:</b> <b>{trade['expiry']} (0DTE Today)</b>\n"
            f"<b>Entry ({entry_src}):</b> <b>${trade['entry_mark']:.2f}</b> (${trade['contract_cost']:,.0f} / contract)\n"
            f"<b>New Volume Burst:</b> +<b>{int(trade['new_vol']):,}</b> (+<b>${trade['new_premium'] / 1e3:,.0f}K</b>)\n"
            f"<b>Day Vol / OI:</b> <b>{int(trade['vol']):,}</b> / <b>{int(trade['oi']):,}</b> (<b>{trade['vol_oi']:.1f}x</b>)\n"
            f"<b>Day Total Outlay:</b> <b>${trade['premium'] / 1e6:.2f} Million</b>\n"
            f"<b>Runway to {wall_label}:</b> <b>{trade['runway_pct']}%</b> (Target: ${trade['target_wall']:.2f})\n"
            f"<b>Underlying Spot:</b> ${trade['spot']:.2f}\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"{odds_block}"
        )
        return send_telegram_alert(msg)

    def start_monitoring(self):
        send_telegram_alert(
            "<b>⚡ 0DTE BOT DEPLOYED (v2)</b>\n"
            "• <b>Upgrades:</b> Clock-Time T &bull; OTM Walls &bull; Repriced Flip &bull; Incremental Flow &bull; Simulated Exit Scorecard"
        )
        while True:
            now = ny_now()
            self.tracker.check_scheduled_messages()

            if is_market_open(now):
                for ticker in WATCHLIST:
                    try:
                        self.scan_ticker(ticker)
                    except Exception as e:
                        print(f"Error scanning 0DTE {ticker}: {e}")
                    time.sleep(2.5)
                time.sleep(CHECK_INTERVAL_SECONDS)
            else:
                time.sleep(30)


if __name__ == "__main__":
    t = threading.Thread(target=run_health_server, daemon=True)
    t.start()
    alerter = ZeroDteLottoAlerter()
    alerter.start_monitoring()
