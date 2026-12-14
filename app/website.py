import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta
import pandas as pd
import plotly.graph_objects as go
import pytz
import streamlit as st
from breeze_connect import BreezeConnect
from dotenv import load_dotenv
import importlib.util

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BASE_DIR)
ICICI_API_DIR = os.path.join(PROJECT_ROOT, "icici_api")

for path_dir in (PROJECT_ROOT, ICICI_API_DIR):
    if path_dir not in sys.path:
        sys.path.insert(0, path_dir)

from recommended_stocks import (
    get_todays_recommendations,
    load_nifty200_master,
)

# Load session_token.py explicitly from whichever project folder contains it
_session_mod_path = next(
    (
        os.path.join(d, "session_token.py")
        for d in (PROJECT_ROOT, ICICI_API_DIR, BASE_DIR)
        if os.path.exists(os.path.join(d, "session_token.py"))
    ),
    None,
)
if _session_mod_path is None:
    raise FileNotFoundError(
        f"Could not find 'session_token.py' in {PROJECT_ROOT}, {ICICI_API_DIR}, or {BASE_DIR}"
    )

_spec = importlib.util.spec_from_file_location("breeze_session_mod", _session_mod_path)
_session_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_session_mod)
refresh_breeze_session = _session_mod.refresh_breeze_session

PORTFOLIO_FILE = os.path.join(PROJECT_ROOT, "portfolio_state.json")
CSV_FILE = os.path.join(PROJECT_ROOT, "nifty200_breeze_codes.csv")

load_dotenv(os.path.join(PROJECT_ROOT, ".env"), override=True)
load_dotenv(os.path.join(ICICI_API_DIR, ".env"), override=True)
load_dotenv(os.path.join(BASE_DIR, ".env"), override=True)

IST = pytz.timezone("Asia/Kolkata")
TOKEN_REFRESH_HM = (8, 55)
MARKET_OPEN = (9, 15)
ANCHOR_945 = (9, 45)
ENTRY_947 = (9, 47)
MARKET_CLOSE = (15, 30)

MAX_CAPITAL_PER_STOCK = 10000.0  # At most ₹10,000 per recommended stock
STOP_LOSS_PCT = -1.5             # -1.5% of entry LTP
TARGET_PCT = 3.0                 # +3.0% of entry LTP

INITIAL_STOCKS: list[str] = []


@st.cache_data
def load_csv_master() -> dict:
    return load_nifty200_master(CSV_FILE)


def get_env_credentials() -> tuple[str, str, str]:
    def _read(key: str) -> str:
        val = os.getenv(key, "").strip()
        if not val:
            try:
                val = str(st.secrets.get(key, "")).strip()
            except Exception:
                pass
        return val

    return (
        _read("BREEZE_API_KEY"),
        _read("BREEZE_API_SECRET"),
        _read("BREEZE_SESSION_TOKEN"),
    )


def is_market_open_ist(now_ist: datetime) -> bool:
    if now_ist.weekday() >= 5:
        return False
    current_hm = (now_ist.hour, now_ist.minute)
    return MARKET_OPEN <= current_hm < MARKET_CLOSE


def load_persisted_portfolio() -> dict:
    default_pf = {
        "cumulative_profit": 0.0,
        "last_reset_date": "",
        "last_eod_settled_date": "",
        "trade_date": "",
        "positions": [],
        "history": [],
    }
    if os.path.exists(PORTFOLIO_FILE):
        try:
            with open(PORTFOLIO_FILE, "r") as f:
                data = json.load(f)
                default_pf.update(data)
        except Exception:
            pass
    return default_pf


def save_persisted_portfolio(pf: dict):
    try:
        with open(PORTFOLIO_FILE, "w") as f:
            json.dump(pf, f, indent=2, default=str)
    except Exception:
        pass


def create_empty_row(nse_symbol: str) -> dict:
    return {
        "Stock": nse_symbol,
        "LTP": None,
        "Open": None,
        "Prev_Close": None,
        "Price_945": None,
        "Open_Pct": 0.0,
        "Post945_Pct": None,
        "Buy_Pct": 50.00,
        "Sell_Pct": 50.00,
        "Bid_Total": 0,
        "Ask_Total": 0,
        "Depth": [],
        "Updated_At": "Waiting...",
    }


@st.cache_resource
def get_shared_store():
    lock = threading.Lock()
    _, _, initial_tok = get_env_credentials()
    state = {
        "breeze": None,
        "connected": False,
        "session_token": initial_tok,
        "token_synced_date": "",
        "status_msg": "Initializing connection...",
        "error": None,
        "last_tick_ist": None,
        "frozen_at_close": False,
        "token_to_nse": {},
        "nse_to_isec": {},
        "subscribed_nse": set(),
        "live_data": {},
        "history_cache": {},
        # Session Refresh State
        "session_refreshing": False,
        "session_refresh_msg": None,
        "session_refresh_err": None,
        # Recommendation Engine State
        "rec_codes": list(INITIAL_STOCKS),
        "rec_details": {},
        "rec_scanned_date": "",
        "rec_scanning": False,
        "rec_last_error": None,
        # Portfolio Engine State
        "portfolio": load_persisted_portfolio(),
    }
    for sym in ["RELIANCE", "TCS", "HDFCBANK", "TMPV"]:
        state["live_data"][sym] = create_empty_row(sym)
    return lock, state


def trigger_session_refresh(lock: threading.Lock, state: dict):
    """Generates a new Breeze session token in memory and reconnects Breeze automatically."""
    with lock:
        if state["session_refreshing"]:
            return
        state["session_refreshing"] = True
        state["session_refresh_err"] = None
        state["session_refresh_msg"] = "Generating new Breeze session token..."

    def refresh_worker():
        try:
            # Mirror Streamlit Cloud secrets into os.environ so refresh_breeze_session() can read them
            for k in (
                "BREEZE_API_KEY",
                "BREEZE_API_SECRET",
                "ICICI_USER_ID",
                "ICICI_PASSWORD",
                "ICICI_TOTP_SECRET",
                "EMAIL_HOST",
                "EMAIL_USER",
                "EMAIL_APP_PASSWORD",
            ):
                if not os.getenv(k):
                    try:
                        val = st.secrets.get(k)
                        if val:
                            os.environ[k] = str(val).strip()
                    except Exception:
                        pass

            new_token = refresh_breeze_session()
            os.environ["BREEZE_SESSION_TOKEN"] = new_token
            now_ist = datetime.now(IST)

            with lock:
                old_breeze = state.get("breeze")
                state["session_token"] = new_token
                state["token_synced_date"] = now_ist.strftime("%Y-%m-%d")
                state["connected"] = False
                state["breeze"] = None
                state["subscribed_nse"].clear()
                state["error"] = None
                state["session_refresh_msg"] = f"Session token updated ({now_ist.strftime('%H:%M:%S')} IST)"

            if old_breeze is not None:
                try:
                    old_breeze.ws_disconnect()
                except Exception:
                    pass
        except Exception as exc:
            with lock:
                state["session_refresh_err"] = str(exc)
                state["session_refresh_msg"] = None
        finally:
            with lock:
                state["session_refreshing"] = False

    threading.Thread(target=refresh_worker, daemon=True).start()


def update_depth_from_tick(tick: dict, row: dict):
    """Parses Breeze Level-2 market depth packets and total_buy_qty / total_sell_qty."""
    raw_depth = tick.get("depth")
    parsed_levels = []

    if isinstance(raw_depth, list) and len(raw_depth) > 0:
        for lvl in raw_depth[:5]:
            if not isinstance(lvl, dict):
                continue
            b_price = float(lvl.get("BestBuyRate") or lvl.get("buy_price") or lvl.get("bid_price") or 0)
            b_qty = int(float(lvl.get("BestBuyQty") or lvl.get("buy_qty") or lvl.get("bid_qty") or 0))
            s_price = float(lvl.get("BestSellRate") or lvl.get("sell_price") or lvl.get("ask_price") or 0)
            s_qty = int(float(lvl.get("BestSellQty") or lvl.get("sell_qty") or lvl.get("ask_qty") or 0))
            parsed_levels.append({
                "bid_price": b_price,
                "bid_qty": b_qty,
                "ask_price": s_price,
                "ask_qty": s_qty,
            })
        if parsed_levels:
            row["Depth"] = parsed_levels

    b_tot = None
    for k in ("total_buy_qty", "tBuyQty", "bQty", "bqty", "buy_qty"):
        if tick.get(k) is not None and str(tick.get(k)).strip() != "":
            val = int(float(tick[k]))
            if val > 0:
                b_tot = val
                break

    s_tot = None
    for k in ("total_sell_qty", "tSellQty", "sQty", "sqty", "sell_qty"):
        if tick.get(k) is not None and str(tick.get(k)).strip() != "":
            val = int(float(tick[k]))
            if val > 0:
                s_tot = val
                break

    if (b_tot is None or s_tot is None) and parsed_levels:
        b_tot = sum(x["bid_qty"] for x in parsed_levels)
        s_tot = sum(x["ask_qty"] for x in parsed_levels)

    if b_tot is not None and s_tot is not None and (b_tot + s_tot) > 0:
        row["Bid_Total"] = b_tot
        row["Ask_Total"] = s_tot
        bp = round((b_tot / (b_tot + s_tot)) * 100, 2)
        row["Buy_Pct"] = bp
        row["Sell_Pct"] = round(100.0 - bp, 2)


def recalculate_percentages(row: dict, now_ist: datetime):
    ltp = row["LTP"]
    if ltp is None:
        return

    base_open = row["Open"] if (row["Open"] and row["Open"] > 0) else row["Prev_Close"]
    if base_open and base_open > 0:
        row["Open_Pct"] = round(((ltp - base_open) / base_open) * 100, 2)

    if (now_ist.hour, now_ist.minute) >= ANCHOR_945 and row["Price_945"] is None:
        row["Price_945"] = ltp

    if row["Price_945"] and row["Price_945"] > 0:
        row["Post945_Pct"] = round(((ltp - row["Price_945"]) / row["Price_945"]) * 100, 2)


def execute_recommended_entries_locked(state: dict, now_ist: datetime) -> bool:
    """
    Creates BUY/SELL positions (up to ₹10,000 per stock) for every stock in state['rec_codes']
    not yet entered today. Must be called while holding `lock`.
    """
    pf = state["portfolio"]
    today_str = now_ist.strftime("%Y-%m-%d")
    if not pf["trade_date"]:
        pf["trade_date"] = today_str

    existing_syms = {p["stock"] for p in pf["positions"]}
    added_any = False

    for sym in state["rec_codes"]:
        if sym in existing_syms:
            continue
        row = state["live_data"].get(sym, {})
        det = state["rec_details"].get(sym, {})

        entry_ltp = float(row.get("LTP") or det.get("LTP") or 0)
        if entry_ltp <= 0:
            continue

        qty = int(MAX_CAPITAL_PER_STOCK // entry_ltp)
        if qty < 1:
            continue

        side = det.get("Signal")
        if side not in ("BUY", "SELL"):
            b_pct = float(row.get("Buy_Pct", 50.0))
            s_pct = float(row.get("Sell_Pct", 50.0))
            side = "BUY" if b_pct >= s_pct else "SELL"

        if side == "BUY":
            sl_price = round(entry_ltp * (1 + STOP_LOSS_PCT / 100.0), 2)
            tgt_price = round(entry_ltp * (1 + TARGET_PCT / 100.0), 2)
        else:
            sl_price = round(entry_ltp * (1 - STOP_LOSS_PCT / 100.0), 2)
            tgt_price = round(entry_ltp * (1 - TARGET_PCT / 100.0), 2)

        pf["positions"].append({
            "stock": sym,
            "side": side,
            "qty": qty,
            "invested": round(qty * entry_ltp, 2),
            "entry_ltp": entry_ltp,
            "entry_time": now_ist.strftime("%H:%M:%S"),
            "sl_price": sl_price,
            "target_price": tgt_price,
            "current_ltp": entry_ltp,
            "pnl_pct": 0.0,
            "pnl_rs": 0.0,
            "status": "OPEN",
            "exit_price": None,
            "exit_time": None,
        })
        added_any = True

    return added_any


def evaluate_portfolio_lifecycle(lock: threading.Lock, state: dict, now_ist: datetime, master_map: dict):
    today_str = now_ist.strftime("%Y-%m-%d")
    hm = (now_ist.hour, now_ist.minute)
    changed = False

    with lock:
        pf = state["portfolio"]

        # 1. Pre-market reset on a new trading day (before 09:15 IST)
        if pf["last_reset_date"] != today_str and now_ist.weekday() < 5:
            if pf["positions"] and pf["last_eod_settled_date"] != pf["trade_date"]:
                eod_open_pnl = 0.0
                total_day_pnl = 0.0
                for pos in pf["positions"]:
                    if pos["status"] == "OPEN":
                        pos["status"] = "EOD_CLOSED"
                        pos["exit_price"] = pos["current_ltp"]
                        pos["exit_time"] = "15:30:00"
                        eod_open_pnl += pos["pnl_rs"]
                    total_day_pnl += pos["pnl_rs"]

                pf["cumulative_profit"] = round(pf["cumulative_profit"] + eod_open_pnl, 2)
                pf["last_eod_settled_date"] = pf["trade_date"]
                pf["history"].append({
                    "date": pf["trade_date"] or "Previous Day",
                    "trades": len(pf["positions"]),
                    "day_profit": round(total_day_pnl, 2),
                    "cumulative_profit": pf["cumulative_profit"],
                })

            if hm < MARKET_OPEN or pf["trade_date"] != today_str:
                pf["positions"] = []
                pf["trade_date"] = today_str
                pf["last_reset_date"] = today_str
                changed = True

        # 2. Execute entries at or after 09:47 IST during market hours
        if is_market_open_ist(now_ist) and hm >= ENTRY_947 and pf["trade_date"] == today_str:
            if execute_recommended_entries_locked(state, now_ist):
                changed = True

        # 3. Monitor OPEN positions for SL (-1.5%) or Target (+3.0%) on every tick
        for pos in pf["positions"]:
            if pos["status"] != "OPEN":
                continue
            row = state["live_data"].get(pos["stock"], {})
            det = state["rec_details"].get(pos["stock"], {})
            curr_ltp = float(row.get("LTP") or det.get("LTP") or 0)
            if curr_ltp <= 0:
                continue

            entry_ltp = float(pos["entry_ltp"])
            pos["current_ltp"] = curr_ltp

            if pos["side"] == "BUY":
                pnl_pct = ((curr_ltp - entry_ltp) / entry_ltp) * 100.0
                pnl_rs = (curr_ltp - entry_ltp) * pos["qty"]
            else:
                pnl_pct = ((entry_ltp - curr_ltp) / entry_ltp) * 100.0
                pnl_rs = (entry_ltp - curr_ltp) * pos["qty"]

            pos["pnl_pct"] = round(pnl_pct, 2)
            pos["pnl_rs"] = round(pnl_rs, 2)

            if pnl_pct <= STOP_LOSS_PCT:
                pos["status"] = "SL_HIT"
                pos["exit_price"] = curr_ltp
                pos["exit_time"] = now_ist.strftime("%H:%M:%S")
                pf["cumulative_profit"] = round(pf["cumulative_profit"] + pos["pnl_rs"], 2)
                changed = True
            elif pnl_pct >= TARGET_PCT:
                pos["status"] = "TARGET_HIT"
                pos["exit_price"] = curr_ltp
                pos["exit_time"] = now_ist.strftime("%H:%M:%S")
                pf["cumulative_profit"] = round(pf["cumulative_profit"] + pos["pnl_rs"], 2)
                changed = True

        # 4. At Market Close (15:30 IST), settle any remaining OPEN trades into Cumulative Profit
        if hm >= MARKET_CLOSE and now_ist.weekday() < 5 and pf["last_eod_settled_date"] != today_str and pf["positions"]:
            eod_open_pnl = 0.0
            total_day_pnl = 0.0
            for pos in pf["positions"]:
                if pos["status"] == "OPEN":
                    pos["status"] = "EOD_CLOSED"
                    pos["exit_price"] = pos["current_ltp"]
                    pos["exit_time"] = now_ist.strftime("%H:%M:%S")
                    eod_open_pnl += pos["pnl_rs"]
                total_day_pnl += pos["pnl_rs"]

            pf["cumulative_profit"] = round(pf["cumulative_profit"] + eod_open_pnl, 2)
            pf["last_eod_settled_date"] = today_str
            pf["history"].append({
                "date": today_str,
                "trades": len(pf["positions"]),
                "day_profit": round(total_day_pnl, 2),
                "cumulative_profit": pf["cumulative_profit"],
            })
            changed = True

    if changed:
        save_persisted_portfolio(pf)


def resolve_and_subscribe(
    breeze: BreezeConnect,
    nse_symbol: str,
    master_map: dict,
    lock: threading.Lock,
    state: dict,
):
    with lock:
        if nse_symbol in state["subscribed_nse"] or nse_symbol not in master_map:
            return

    meta = master_map[nse_symbol]
    isec_code = meta["isec_code"]
    ws_symbol = meta["ws_token"]

    with lock:
        state["token_to_nse"][ws_symbol] = nse_symbol
        state["nse_to_isec"][nse_symbol] = isec_code
        if nse_symbol not in state["live_data"]:
            state["live_data"][nse_symbol] = create_empty_row(nse_symbol)

    try:
        q = breeze.get_quotes(
            stock_code=isec_code,
            exchange_code="NSE",
            product_type="cash",
            expiry_date="",
            right="",
            strike_price="",
        )
        if isinstance(q, dict) and q.get("Success"):
            records = q["Success"]
            q_data = next(
                (r for r in records if str(r.get("exchange_code", "")).upper() == "NSE"),
                records[0],
            )
            with lock:
                row = state["live_data"][nse_symbol]
                if float(q_data.get("ltp") or 0) > 0:
                    row["LTP"] = float(q_data["ltp"])
                if float(q_data.get("open") or 0) > 0:
                    row["Open"] = float(q_data["open"])
                if float(q_data.get("previous_close") or 0) > 0:
                    row["Prev_Close"] = float(q_data["previous_close"])
                update_depth_from_tick(q_data, row)
                recalculate_percentages(row, datetime.now(IST))
    except Exception:
        pass

    try:
        breeze.subscribe_feeds(
            exchange_code="NSE",
            stock_code=isec_code,
            product_type="cash",
            get_exchange_quotes=True,
            get_market_depth=True,
        )
        with lock:
            state["subscribed_nse"].add(nse_symbol)
    except Exception as exc:
        with lock:
            state["error"] = f"Feed subscribe failed ({nse_symbol}): {exc}"


def trigger_recommendation_scan(breeze: BreezeConnect, master_map: dict, lock: threading.Lock, state: dict):
    with lock:
        if state["rec_scanning"]:
            return
        state["rec_scanning"] = True
        state["rec_last_error"] = None
        live_snapshot = {
            sym: {
                "Buy_Pct": r["Buy_Pct"],
                "Sell_Pct": r["Sell_Pct"],
                "Bid_Total": r.get("Bid_Total", 0),
                "Ask_Total": r.get("Ask_Total", 0),
            }
            for sym, r in state["live_data"].items()
        }

    def scan_worker():
        try:
            rec_codes, details = get_todays_recommendations(
                breeze,
                master_map,
                live_depth_fallback=live_snapshot,
            )

            today_str = datetime.now(IST).strftime("%Y-%m-%d")
            with lock:
                state["rec_codes"] = list(rec_codes)
                state["rec_details"] = {d["Stock"]: d for d in details}
                state["rec_scanned_date"] = today_str
                for d in details:
                    sym = d["Stock"]
                    if sym not in state["live_data"]:
                        state["live_data"][sym] = create_empty_row(sym)
                    if d.get("LTP") and not state["live_data"][sym]["LTP"]:
                        state["live_data"][sym]["LTP"] = float(d["LTP"])
                    if d["Buy_Pct"] != 50.00 or d["Sell_Pct"] != 50.00:
                        state["live_data"][sym]["Buy_Pct"] = d["Buy_Pct"]
                        state["live_data"][sym]["Sell_Pct"] = d["Sell_Pct"]
                    if d.get("Bid_Total"):
                        state["live_data"][sym]["Bid_Total"] = d["Bid_Total"]
                    if d.get("Ask_Total"):
                        state["live_data"][sym]["Ask_Total"] = d["Ask_Total"]

            for sym in rec_codes:
                resolve_and_subscribe(breeze, sym, master_map, lock, state)
        except Exception as exc:
            with lock:
                state["rec_last_error"] = str(exc)
        finally:
            with lock:
                state["rec_scanning"] = False

    threading.Thread(target=scan_worker, daemon=True).start()


def fetch_intraday_history(
    nse_symbol: str,
    master_map: dict,
    lock: threading.Lock,
    state: dict,
) -> pd.DataFrame:
    now_ist = datetime.now(IST)
    with lock:
        breeze = state["breeze"]
        isec_code = (
            master_map[nse_symbol]["isec_code"]
            if nse_symbol in master_map
            else state["nse_to_isec"].get(nse_symbol, nse_symbol)
        )
        cached = state["history_cache"].get(nse_symbol)
        if cached and (now_ist - cached["fetched_at"]).total_seconds() < 60:
            return cached["df"]

    if breeze is None:
        return pd.DataFrame()

    try:
        from_dt = (now_ist - timedelta(days=14)).strftime("%Y-%m-%dT09:15:00.000Z")
        to_dt = now_ist.strftime("%Y-%m-%dT15:30:00.000Z")

        resp = breeze.get_historical_data_v2(
            interval="5minute",
            from_date=from_dt,
            to_date=to_dt,
            stock_code=isec_code,
            exchange_code="NSE",
            product_type="cash",
        )
        records = resp.get("Success", []) if isinstance(resp, dict) else []
        if not records:
            return pd.DataFrame()

        df = pd.DataFrame(records)
        df["datetime"] = pd.to_datetime(df["datetime"])
        df["close"] = pd.to_numeric(df["close"], errors="coerce")
        df["open"] = pd.to_numeric(df["open"], errors="coerce")
        df["high"] = pd.to_numeric(df.get("high", df["close"]), errors="coerce")
        df["low"] = pd.to_numeric(df.get("low", df["close"]), errors="coerce")
        df = df.dropna(subset=["datetime", "close"]).sort_values("datetime")
        df["trade_date"] = df["datetime"].dt.date

        today_date = now_ist.date()
        today_df = df[df["trade_date"] == today_date]
        if not today_df.empty:
            candle_945 = today_df[
                (today_df["datetime"].dt.hour == 9) & (today_df["datetime"].dt.minute >= 45)
            ]
            if not candle_945.empty:
                p945 = float(candle_945.iloc[0]["open"])
                with lock:
                    if nse_symbol in state["live_data"] and state["live_data"][nse_symbol]["Price_945"] is None:
                        state["live_data"][nse_symbol]["Price_945"] = p945
                        recalculate_percentages(state["live_data"][nse_symbol], now_ist)

        with lock:
            state["history_cache"][nse_symbol] = {"fetched_at": now_ist, "df": df}
        return df
    except Exception:
        return pd.DataFrame()


def start_background_worker(api_key: str, api_secret: str, master_map: dict):
    lock, state = get_shared_store()
    with lock:
        if state.get("worker_running"):
            return
        state["worker_running"] = True

    def on_ticks(ticks):
        now_ist = datetime.now(IST)
        if not is_market_open_ist(now_ist):
            with lock:
                state["frozen_at_close"] = True
            return

        tick_list = ticks if isinstance(ticks, list) else [ticks]
        with lock:
            updated_any = False
            for tick in tick_list:
                if not isinstance(tick, dict):
                    continue
                ws_sym = str(tick.get("symbol", "")).strip()
                nse_sym = state["token_to_nse"].get(ws_sym)
                if not nse_sym or nse_sym not in state["live_data"]:
                    continue

                row = state["live_data"][nse_sym]
                ltp = tick.get("last")
                open_p = tick.get("open")
                prev_close = tick.get("close") or tick.get("previous_close")

                if open_p is not None and float(open_p) > 0:
                    row["Open"] = float(open_p)
                if prev_close is not None and float(prev_close) > 0:
                    row["Prev_Close"] = float(prev_close)
                if ltp is not None:
                    row["LTP"] = float(ltp)
                    recalculate_percentages(row, now_ist)

                update_depth_from_tick(tick, row)
                row["Updated_At"] = now_ist.strftime("%H:%M:%S")
                updated_any = True

            if updated_any:
                state["last_tick_ist"] = now_ist.strftime("%H:%M:%S")
                state["frozen_at_close"] = False

        evaluate_portfolio_lifecycle(lock, state, now_ist, master_map)

    def worker():
        while True:
            now_ist = datetime.now(IST)
            today_str = now_ist.strftime("%Y-%m-%d")

            # Auto-refresh session token every weekday at or after 08:55 AM IST
            if now_ist.weekday() < 5 and (now_ist.hour, now_ist.minute) >= TOKEN_REFRESH_HM:
                with lock:
                    already_refreshed = state.get("token_synced_date") == today_str
                    currently_ref = state.get("session_refreshing", False)
                if not already_refreshed and not currently_ref:
                    trigger_session_refresh(lock, state)
                    time.sleep(1)
                    continue

            with lock:
                is_connected = state["connected"]
                is_refreshing = state["session_refreshing"]
                active_token = state["session_token"]

            if is_refreshing:
                time.sleep(1)
                continue

            if not is_connected:
                if not active_token:
                    with lock:
                        state["error"] = "No session token. Click 'Refresh Session' above."
                    time.sleep(3)
                    continue

                try:
                    with lock:
                        state["status_msg"] = "Connecting to ICICI Breeze..."
                    breeze = BreezeConnect(api_key=api_key)
                    breeze.generate_session(api_secret=api_secret, session_token=active_token)
                    breeze.on_ticks = on_ticks
                    breeze.ws_connect()

                    with lock:
                        state["breeze"] = breeze
                        state["connected"] = True
                        state["error"] = None
                        state["subscribed_nse"].clear()
                        state["status_msg"] = "Connected"

                    with lock:
                        targets = list(state["live_data"].keys())
                    for sym in targets:
                        resolve_and_subscribe(breeze, sym, master_map, lock, state)

                except Exception as exc:
                    with lock:
                        state["connected"] = False
                        state["error"] = f"Connection failed: {exc}"
                    time.sleep(5)
                    continue

            with lock:
                breeze_ref = state["breeze"]
                already_scanned = state["rec_scanned_date"] == today_str
                is_scanning = state["rec_scanning"]

            should_scan = (
                breeze_ref is not None
                and not already_scanned
                and not is_scanning
                and (now_ist.weekday() >= 5 or (now_ist.hour, now_ist.minute) >= ANCHOR_945)
            )
            if should_scan:
                trigger_recommendation_scan(breeze_ref, master_map, lock, state)

            evaluate_portfolio_lifecycle(lock, state, now_ist, master_map)

            if not is_market_open_ist(now_ist):
                with lock:
                    state["frozen_at_close"] = True
            time.sleep(2)

    threading.Thread(target=worker, daemon=True).start()


def render_market_depth_card(row: dict):
    """Renders a Groww-style Market Depth panel with Buy/Sell % bar, 5-level Bid/Ask ladder, and Totals."""
    buy_pct = float(row.get("Buy_Pct", 50.00))
    sell_pct = float(row.get("Sell_Pct", 50.00))
    bid_total = int(row.get("Bid_Total", 0))
    ask_total = int(row.get("Ask_Total", 0))
    depth_levels = row.get("Depth", [])

    st.markdown("#### Market depth")
    bar_html = f"""
    <div style="margin-bottom: 12px;">
        <div style="display: flex; justify-content: space-between; font-size: 13px; color: #9aa0a6; margin-bottom: 2px;">
            <span>Buy orders</span>
            <span>Sell orders</span>
        </div>
        <div style="display: flex; justify-content: space-between; font-size: 18px; font-weight: 700; margin-bottom: 6px;">
            <span style="color: #00B386;">{buy_pct:.2f}%</span>
            <span style="color: #EB5B3C;">{sell_pct:.2f}%</span>
        </div>
        <div style="width: 100%; height: 6px; background-color: #EB5B3C; border-radius: 4px; overflow: hidden;">
            <div style="width: {buy_pct}%; height: 100%; background-color: #00B386;"></div>
        </div>
    </div>
    """
    st.markdown(bar_html, unsafe_allow_html=True)

    if depth_levels:
        rows_html = ""
        for lvl in depth_levels:
            rows_html += f"""
            <tr style="border-bottom: 1px solid rgba(255,255,255,0.06); font-size: 13.5px;">
                <td style="padding: 6px 4px; text-align: left;">{lvl['bid_price']:,.2f}</td>
                <td style="padding: 6px 8px; text-align: right; color: #00B386; font-weight: 600;">{lvl['bid_qty']:,}</td>
                <td style="padding: 6px 8px; text-align: left; border-left: 1px solid rgba(255,255,255,0.12);">{lvl['ask_price']:,.2f}</td>
                <td style="padding: 6px 4px; text-align: right; color: #EB5B3C; font-weight: 600;">{lvl['ask_qty']:,}</td>
            </tr>
            """
        table_html = f"""
        <table style="width: 100%; border-collapse: collapse; margin-top: 4px;">
            <thead>
                <tr style="color: #9aa0a6; font-size: 12.5px; border-bottom: 1px solid rgba(255,255,255,0.12);">
                    <th style="padding: 6px 4px; text-align: left;">Bid price</th>
                    <th style="padding: 6px 8px; text-align: right;">Qty</th>
                    <th style="padding: 6px 8px; text-align: left; border-left: 1px solid rgba(255,255,255,0.12);">Ask price</th>
                    <th style="padding: 6px 4px; text-align: right;">Qty</th>
                </tr>
            </thead>
            <tbody>
                {rows_html}
                <tr style="font-weight: 700; font-size: 14px; border-top: 1px solid rgba(255,255,255,0.15);">
                    <td style="padding: 8px 4px; text-align: left;">Bid total</td>
                    <td style="padding: 8px 8px; text-align: right;">{bid_total:,}</td>
                    <td style="padding: 8px 8px; text-align: left; border-left: 1px solid rgba(255,255,255,0.12);">Ask total</td>
                    <td style="padding: 8px 4px; text-align: right;">{ask_total:,}</td>
                </tr>
            </tbody>
        </table>
        """
        st.markdown(table_html, unsafe_allow_html=True)
    else:
        st.caption(f"Bid total: {bid_total:,}  •  Ask total: {ask_total:,} (Live depth updates during 09:15–15:30 IST)")


# --- Streamlit Page Setup ---
st.set_page_config(page_title="Nifty 200 Live Terminal", layout="wide")

st.markdown("""
<style>
    .block-container { padding-top: 3.2rem; padding-bottom: 1rem; }
    div[data-testid="stMetricValue"] { font-size: 1.5rem; }
</style>
""", unsafe_allow_html=True)

try:
    MASTER_MAP = load_csv_master()
except Exception as e:
    st.error(f"Could not load `nifty200_breeze_codes.csv` from `{PROJECT_ROOT}`: {e}")
    st.stop()

NIFTY_200_STOCKS = sorted(MASTER_MAP.keys())

lock, state = get_shared_store()
env_key, env_secret, _ = get_env_credentials()

if "watchlist" not in st.session_state:
    st.session_state["watchlist"] = ["RELIANCE", "TCS", "HDFCBANK", "TMPV"]
if "selected_stock" not in st.session_state or st.session_state["selected_stock"] not in NIFTY_200_STOCKS:
    st.session_state["selected_stock"] = "RELIANCE" if "RELIANCE" in NIFTY_200_STOCKS else NIFTY_200_STOCKS[0]
if "day_window" not in st.session_state:
    st.session_state["day_window"] = "1D"

if all([env_key, env_secret]):
    start_background_worker(env_key, env_secret, MASTER_MAP)
else:
    st.error("Missing BREEZE_API_KEY or BREEZE_API_SECRET in `.env` or `st.secrets`.")
    st.stop()


def select_from_rec():
    picked = st.session_state.get("rec_quick_pick")
    if picked:
        st.session_state["selected_stock"] = picked


def select_from_wl():
    picked = st.session_state.get("wl_quick_pick")
    if picked:
        st.session_state["selected_stock"] = picked


# --- Top Header, Nifty 200 Search Bar, Watchlist Button, Refresh Session Button & Status ---
top_col1, top_col2, top_col3, top_col4 = st.columns([2.0, 1.15, 1.05, 1.4], vertical_alignment="center")

with top_col1:
    st.selectbox(
        "Search Nifty 200 Stock",
        options=NIFTY_200_STOCKS,
        key="selected_stock",
        format_func=lambda s: f"{s} — {MASTER_MAP[s]['company_name']} ({MASTER_MAP[s]['isec_code']})",
        placeholder="Type to search Nifty 200...",
        label_visibility="collapsed",
    )

selected_sym = st.session_state["selected_stock"]

with lock:
    breeze_inst = state["breeze"]
    is_conn = state["connected"]
    is_refreshing_session = state["session_refreshing"]
    refresh_msg = state["session_refresh_msg"]
    refresh_err = state["session_refresh_err"]

if is_conn and breeze_inst is not None:
    resolve_and_subscribe(breeze_inst, selected_sym, MASTER_MAP, lock, state)

with top_col2:
    in_watchlist = selected_sym in st.session_state["watchlist"]
    if in_watchlist:
        if st.button(f"★ Saved ({selected_sym})", width="stretch"):
            st.session_state["watchlist"].remove(selected_sym)
            st.rerun()
    else:
        if st.button(f"☆ Save {selected_sym} to Watchlist", type="primary", width="stretch"):
            st.session_state["watchlist"].append(selected_sym)
            st.rerun()

with top_col3:
    btn_label = "⏳ Refreshing..." if is_refreshing_session else "🔑 Refresh Session"
    if st.button(btn_label, width="stretch", disabled=is_refreshing_session):
        trigger_session_refresh(lock, state)
        st.rerun()

with top_col4:
    now_ist = datetime.now(IST)
    with lock:
        err_msg = state["error"]
        last_tick = state["last_tick_ist"]
        frozen = state["frozen_at_close"]

    if is_refreshing_session:
        st.info("⏳ Auto-login running (TOTP + Email OTP)...")
    elif err_msg:
        st.warning(f"Session/Conn: {err_msg[:32]}")
    elif frozen:
        st.info(f"Market Closed • Last Tick: {last_tick or '15:30'} IST")
    elif is_conn:
        st.success(f"● Live ({now_ist.strftime('%H:%M:%S')}) • Tick: {last_tick or 'Syncing'}")
    else:
        st.warning("Connecting to Breeze...")

if refresh_err:
    st.error(f"Session refresh failed: {refresh_err}")
elif refresh_msg and not is_refreshing_session:
    st.toast(refresh_msg, icon="✅")

# --- Top-Level Navigation Tabs: Stock Terminal vs Portfolio ---
main_tab_stock, main_tab_portfolio = st.tabs(["📈 Stock Terminal", "💼 Portfolio (9:47 Auto-Trade)"])

# ==============================================================================
# TAB 1: STOCK TERMINAL (CHART + MARKET DEPTH + RECOMMENDATIONS + WATCHLIST)
# ==============================================================================
with main_tab_stock:
    chart_col, side_col = st.columns([2.2, 1.3], gap="large")

    # LEFT PANEL: GROWW-STYLE LINE CHART (EXACT LOW TO HIGH Y-AXIS) + MARKET DEPTH
    with chart_col:
        with lock:
            sel_row = dict(state["live_data"].get(selected_sym, create_empty_row(selected_sym)))

        h1, h2, h3, h4 = st.columns([1.6, 1.1, 1.1, 1.1])
        ltp_val = sel_row["LTP"]
        open_pct = sel_row["Open_Pct"]
        p945_pct = sel_row["Post945_Pct"]
        meta_sel = MASTER_MAP[selected_sym]

        with h1:
            st.subheader(f"{selected_sym}")
            st.caption(f"{meta_sel['company_name']} • Breeze: {meta_sel['isec_code']}")
        with h2:
            st.metric(
                "LTP (₹)",
                f"₹{ltp_val:,.2f}" if ltp_val else "Loading...",
                f"{open_pct:+.2f}% (Open)" if ltp_val else None,
            )
        with h3:
            st.metric(
                "After 9:45 AM",
                f"{p945_pct:+.2f}%" if p945_pct is not None else "Pre 9:45",
                delta=f"{p945_pct:+.2f}%" if p945_pct is not None else None,
            )
        with h4:
            st.metric(
                "Buy / Sell %",
                f"{sel_row['Buy_Pct']:.2f}% / {sel_row['Sell_Pct']:.2f}%",
            )

        hist_df = fetch_intraday_history(selected_sym, MASTER_MAP, lock, state)

        day_options = ["1D", "2D", "3D", "4D", "5D", "6D", "7D"]
        selected_days_label = st.radio(
            "Trading Days Range",
            options=day_options,
            horizontal=True,
            index=day_options.index(st.session_state["day_window"]),
            label_visibility="collapsed",
        )
        st.session_state["day_window"] = selected_days_label
        num_days = int(selected_days_label.replace("D", ""))

        fig = go.Figure()

        if not hist_df.empty:
            unique_dates = sorted(hist_df["trade_date"].unique())
            target_dates = unique_dates[-num_days:] if len(unique_dates) >= num_days else unique_dates
            plot_df = hist_df[hist_df["trade_date"].isin(target_dates)].copy()

            if ltp_val and unique_dates and unique_dates[-1] == now_ist.date():
                live_point = pd.DataFrame([{
                    "datetime": now_ist.replace(tzinfo=None),
                    "close": ltp_val,
                    "high": ltp_val,
                    "low": ltp_val,
                }])
                plot_df = pd.concat([plot_df, live_point], ignore_index=True)

            plot_df["time_label"] = plot_df["datetime"].dt.strftime("%d %b %H:%M")

            period_low = float(min(plot_df["low"].min(), plot_df["close"].min()))
            period_high = float(max(plot_df["high"].max(), plot_df["close"].max()))

            if period_high <= period_low:
                period_low = round(period_low * 0.999, 2)
                period_high = round(period_high * 1.001, 2)

            num_splits = 5
            step = (period_high - period_low) / num_splits
            y_ticks = [round(period_low + i * step, 2) for i in range(num_splits)] + [round(period_high, 2)]
            y_tick_labels = [f"₹{val:,.2f}" for val in y_ticks]

            start_price = float(plot_df.iloc[0]["close"])
            end_price = float(plot_df.iloc[-1]["close"])
            line_color = "#00B386" if end_price >= start_price else "#EB5B3C"
            fill_color = "rgba(0, 179, 134, 0.12)" if end_price >= start_price else "rgba(235, 91, 60, 0.12)"

            fig.add_trace(
                go.Scatter(
                    x=plot_df["time_label"],
                    y=[period_low] * len(plot_df),
                    mode="lines",
                    line=dict(width=0),
                    hoverinfo="skip",
                    showlegend=False,
                )
            )

            fig.add_trace(
                go.Scatter(
                    x=plot_df["time_label"],
                    y=plot_df["close"],
                    mode="lines",
                    line=dict(color=line_color, width=2.3),
                    fill="tonexty",
                    fillcolor=fill_color,
                    hovertemplate="<b>%{x}</b><br>Price: ₹%{y:,.2f}<extra></extra>",
                )
            )

            fig.add_hline(
                y=period_high,
                line_dash="dash",
                line_color="rgba(0, 179, 134, 0.75)",
                line_width=1,
                annotation_text=f"High: ₹{period_high:,.2f}",
                annotation_position="bottom left",
                annotation_font=dict(size=11, color="#00B386"),
            )

            fig.add_hline(
                y=period_low,
                line_dash="dash",
                line_color="rgba(235, 91, 60, 0.75)",
                line_width=1,
                annotation_text=f"Low: ₹{period_low:,.2f}",
                annotation_position="top left",
                annotation_font=dict(size=11, color="#EB5B3C"),
            )

            fig.update_layout(
                height=420,
                margin=dict(l=10, r=15, t=15, b=20),
                xaxis=dict(
                    showgrid=False,
                    nticks=6,
                    tickfont=dict(size=11),
                ),
                yaxis=dict(
                    autorange=False,
                    range=[period_low, period_high],
                    tickmode="array",
                    tickvals=y_ticks,
                    ticktext=y_tick_labels,
                    showgrid=True,
                    gridcolor="rgba(200, 200, 200, 0.18)",
                    side="right",
                    fixedrange=True,
                ),
                plot_bgcolor="rgba(0,0,0,0)",
                paper_bgcolor="rgba(0,0,0,0)",
                showlegend=False,
                hovermode="x unified",
            )
            st.plotly_chart(fig, width="stretch")
            st.caption(
                f"Low: ₹{period_low:,.2f}  •  High: ₹{period_high:,.2f}  |  "
                f"{target_dates[0].strftime('%d %b %Y')} → {target_dates[-1].strftime('%d %b %Y')}"
            )
        else:
            st.info(f"Fetching intraday candles for {selected_sym} ({meta_sel['isec_code']})...")

        st.divider()
        render_market_depth_card(sel_row)

    # RIGHT PANEL: TODAY'S RECOMMENDATIONS (WITH BUY % & SELL %) & WATCHLIST
    with side_col:
        tab_rec, tab_watch = st.tabs(["Today's Recommendations", f"Watchlist ({len(st.session_state['watchlist'])})"])

        def build_summary_table(symbol_list: list[str], include_signal: bool = False) -> pd.DataFrame:
            table_rows = []
            with lock:
                for sym in symbol_list:
                    r = state["live_data"].get(sym, create_empty_row(sym))
                    det = state["rec_details"].get(sym, {})
                    ltp_val_row = r["LTP"] if r["LTP"] is not None else det.get("LTP")
                    ltp_str = f"₹{ltp_val_row:,.2f}" if ltp_val_row is not None else "..."
                    open_pct_str = f"{r['Open_Pct']:+.2f}%" if r["LTP"] is not None else "-"
                    p945_str = f"{r['Post945_Pct']:+.2f}%" if r["Post945_Pct"] is not None else "Wait 9:45"

                    b_pct = r["Buy_Pct"] if (r["Buy_Pct"] != 50.00 or r["Sell_Pct"] != 50.00) else det.get("Buy_Pct", 50.00)
                    s_pct = r["Sell_Pct"] if (r["Buy_Pct"] != 50.00 or r["Sell_Pct"] != 50.00) else det.get("Sell_Pct", 50.00)

                    item = {
                        "Stock": sym,
                        "LTP": ltp_str,
                        "Open %": open_pct_str,
                        "9:45 %": p945_str,
                        "Buy %": f"{b_pct:.2f}%",
                        "Sell %": f"{s_pct:.2f}%",
                    }
                    if include_signal:
                        rel_v = det.get("Rel_Vol")
                        sig = det.get("Signal", "BUY" if b_pct > s_pct else ("SELL" if s_pct > b_pct else "-"))
                        item["RelVol"] = f"{rel_v:.2f}x" if rel_v else "-"
                        item["Call"] = sig
                    table_rows.append(item)
            return pd.DataFrame(table_rows)

        def color_pct(val: str):
            if isinstance(val, str) and (val.startswith("+") and val != "+0.00%" or val == "BUY"):
                return "color: #00B386; font-weight: 600;"
            if isinstance(val, str) and (val.startswith("-") or val == "SELL"):
                return "color: #EB5B3C; font-weight: 600;"
            return ""

        with tab_rec:
            with lock:
                rec_codes = list(state["rec_codes"])
                is_scanning = state["rec_scanning"]
                scanned_date = state["rec_scanned_date"]
                scan_err = state["rec_last_error"]

            sc1, sc2 = st.columns([1.6, 1])
            with sc1:
                if is_scanning:
                    st.caption("⏳ Scanning 200 stocks (3x–4x 9:45 RelVol)...")
                elif scanned_date:
                    st.caption(f"9:45 RelVol (3x–4x) • {scanned_date}")
                else:
                    st.caption("Waiting for Nifty 200 scan...")
            with sc2:
                if st.button("🔄 Scan Now", width="stretch", disabled=is_scanning or not is_conn):
                    if is_conn and breeze_inst:
                        trigger_recommendation_scan(breeze_inst, MASTER_MAP, lock, state)
                        st.rerun()

            if scan_err:
                st.error(f"Scan error: {scan_err}")

            if is_scanning and not rec_codes:
                st.info("Scanning all 200 Nifty stocks (~20 seconds). Results will appear automatically...")
            elif rec_codes:
                rec_df = build_summary_table(rec_codes, include_signal=True)
                styled_rec = rec_df.style.map(color_pct, subset=["Open %", "9:45 %", "Call"])
                st.dataframe(styled_rec, width="stretch", hide_index=True, height=390)

                st.selectbox(
                    "Inspect Recommendation on Chart",
                    options=rec_codes,
                    index=rec_codes.index(selected_sym) if selected_sym in rec_codes else 0,
                    key="rec_quick_pick",
                    on_change=select_from_rec,
                )
            else:
                st.info("No Nifty 200 stocks matched 3x–4x 9:45 AM relative volume yet. Click **Scan Now**.")

        with tab_watch:
            wl = st.session_state["watchlist"]
            if not wl:
                st.info("Your watchlist is empty. Search any Nifty 200 stock above and click **Save to Watchlist**.")
            else:
                if is_conn and breeze_inst is not None:
                    for w_sym in wl:
                        resolve_and_subscribe(breeze_inst, w_sym, MASTER_MAP, lock, state)

                wl_df = build_summary_table(wl, include_signal=False)
                styled_wl = wl_df.style.map(color_pct, subset=["Open %", "9:45 %"])
                st.dataframe(styled_wl, width="stretch", hide_index=True, height=380)

                st.selectbox(
                    "Inspect Watchlist Stock on Chart",
                    options=wl,
                    index=wl.index(selected_sym) if selected_sym in wl else 0,
                    key="wl_quick_pick",
                    on_change=select_from_wl,
                )

# ==============================================================================
# TAB 2: PORTFOLIO (AUTO-TRADE AT 9:47 AM • ₹10K CAP • -1.5% SL • +3.0% TARGET)
# ==============================================================================
with main_tab_portfolio:
    with lock:
        pf_snap = json.loads(json.dumps(state["portfolio"]))
        rec_available = list(state["rec_codes"])

    positions = pf_snap.get("positions", [])
    cum_profit_base = float(pf_snap.get("cumulative_profit", 0.0))
    past_history = pf_snap.get("history", [])

    realized_today = sum(p["pnl_rs"] for p in positions if p["status"] != "OPEN")
    unrealized_today = sum(p["pnl_rs"] for p in positions if p["status"] == "OPEN")
    todays_total_profit = round(realized_today + unrealized_today, 2)

    live_cumulative_profit = round(cum_profit_base + unrealized_today, 2)
    total_invested = sum(p["invested"] for p in positions)
    open_count = sum(1 for p in positions if p["status"] == "OPEN")
    closed_count = len(positions) - open_count

    m1, m2, m3, m4 = st.columns(4)
    with m1:
        st.metric(
            "Today's Profit (₹)",
            f"₹{todays_total_profit:+,.2f}",
            f"Realized: ₹{realized_today:+,.2f} • Open: ₹{unrealized_today:+,.2f}",
        )
    with m2:
        st.metric(
            "Cumulative Profit (₹)",
            f"₹{live_cumulative_profit:+,.2f}",
            f"Settled Base: ₹{cum_profit_base:+,.2f}",
        )
    with m3:
        st.metric(
            "Capital Deployed Today",
            f"₹{total_invested:,.2f}",
            f"{open_count} Open • {closed_count} Closed (Max ₹10k/stock)",
        )
    with m4:
        st.metric(
            "SL / Target Rules",
            "SL -1.5% / TGT +3.0%",
            "Auto-Entry @ 09:47 IST • Reset @ 09:15 IST",
        )

    btn_col1, btn_col2, btn_col3 = st.columns([1.4, 1.2, 2.4], vertical_alignment="center")
    with btn_col1:
        if st.button(
            "⚡ Execute Recommended Trades Now",
            type="primary",
            width="stretch",
            disabled=len(rec_available) == 0,
        ):
            with lock:
                if execute_recommended_entries_locked(state, datetime.now(IST)):
                    save_persisted_portfolio(state["portfolio"])
            st.rerun()

    with btn_col2:
        if st.button("🔄 Reset Today's Trades", width="stretch", disabled=len(positions) == 0):
            with lock:
                today_realized = sum(p["pnl_rs"] for p in state["portfolio"]["positions"] if p["status"] != "OPEN")
                state["portfolio"]["cumulative_profit"] = round(
                    state["portfolio"]["cumulative_profit"] - today_realized, 2
                )
                state["portfolio"]["positions"] = []
                state["portfolio"]["trade_date"] = datetime.now(IST).strftime("%Y-%m-%d")
                save_persisted_portfolio(state["portfolio"])
            st.rerun()

    with btn_col3:
        st.caption(
            f"Trade Date: **{pf_snap.get('trade_date') or now_ist.strftime('%Y-%m-%d')}** • "
            f"Recommended Queue: **{', '.join(rec_available) if rec_available else 'Scanning...'}**"
        )

    st.divider()

    if positions:
        st.subheader("Today's Recommended Trades (Max ₹10,000 per stock)")
        pf_rows = []
        for p in positions:
            exit_or_ltp = p["exit_price"] if p["status"] != "OPEN" else p["current_ltp"]
            pf_rows.append({
                "Stock": p["stock"],
                "Call": p["side"],
                "Qty": p["qty"],
                "Entry LTP": f"₹{p['entry_ltp']:,.2f}",
                "Invested": f"₹{p['invested']:,.2f}",
                "SL (-1.5%)": f"₹{p['sl_price']:,.2f}",
                "Target (+3%)": f"₹{p['target_price']:,.2f}",
                "Current / Exit": f"₹{exit_or_ltp:,.2f}",
                "P&L %": f"{p['pnl_pct']:+.2f}%",
                "Profit (₹)": f"₹{p['pnl_rs']:+,.2f}",
                "Status": p["status"],
                "Time": p["exit_time"] or p["entry_time"],
            })

        pf_df = pd.DataFrame(pf_rows)

        def style_portfolio(val: str):
            if isinstance(val, str):
                if val.startswith("+") or val.startswith("₹+") or val in ("BUY", "TARGET_HIT"):
                    return "color: #00B386; font-weight: 600;"
                if val.startswith("-") or val.startswith("₹-") or val in ("SELL", "SL_HIT"):
                    return "color: #EB5B3C; font-weight: 600;"
            return ""

        styled_pf = pf_df.style.map(style_portfolio, subset=["Call", "P&L %", "Profit (₹)", "Status"])
        st.dataframe(styled_pf, width="stretch", hide_index=True)
    else:
        st.info(
            "No trades executed yet today. At **09:47 IST**, recommended stocks from the 9:45 AM Relative Volume "
            "scan are automatically bought/sold (up to ₹10,000 per stock) with a **-1.5% Stop-Loss** and **+3.0% Target**. "
            "You can also click **⚡ Execute Recommended Trades Now** above to simulate entry immediately."
        )

    if past_history:
        st.subheader("Previous Trading Days History")
        hist_table = pd.DataFrame([
            {
                "Trading Date": h["date"],
                "Trades": h["trades"],
                "Day's Profit (₹)": f"₹{h['day_profit']:+,.2f}",
                "Cumulative Profit (₹)": f"₹{h['cumulative_profit']:+,.2f}",
            }
            for h in reversed(past_history)
        ])
        st.dataframe(hist_table, width="stretch", hide_index=True)

# Auto-refresh while scanning, refreshing session, OR during live market hours
with lock:
    currently_scanning = state["rec_scanning"]
    currently_refreshing = state["session_refreshing"]

if currently_scanning or currently_refreshing:
    time.sleep(1.5)
    st.rerun()
elif is_market_open_ist(now_ist) and is_conn and not frozen:
    time.sleep(1.5)
    st.rerun()