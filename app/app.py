import os
import threading
import time
from datetime import datetime
import pandas as pd
import pytz
import streamlit as st
from breeze_connect import BreezeConnect
from dotenv import load_dotenv

load_dotenv(override=True)

IST = pytz.timezone("Asia/Kolkata")
MARKET_OPEN = (9, 15)
MARKET_CLOSE = (15, 30)

BREEZE_CODES = [
    "RELIND", "TCS", "HDFBAN", "INFTEC", "ICIBAN",
    "BHAAIR", "STABAN", "LARTOU", "ITC", "TATMOT"
]

# Optional quantity per ISEC code for Today's Profit calculation
QTY_MAP = {code: 1 for code in BREEZE_CODES}


def get_env_credentials() -> tuple[str, str, str]:
    return (
        os.getenv("BREEZE_API_KEY", "").strip(),
        os.getenv("BREEZE_API_SECRET", "").strip(),
        os.getenv("BREEZE_SESSION_TOKEN", "").strip(),
    )


def is_market_open_ist(now_ist: datetime) -> bool:
    """True only on Mon-Fri between 09:15 and 15:30 IST."""
    if now_ist.weekday() >= 5:
        return False
    current_hm = (now_ist.hour, now_ist.minute)
    return MARKET_OPEN <= current_hm < MARKET_CLOSE


@st.cache_resource
def get_shared_store():
    lock = threading.Lock()
    state = {
        "connected": False,
        "error": None,
        "last_tick_ist": None,
        "frozen_at_close": False,
        "token_to_ticker": {},
        "live_data": {},
    }
    for code in BREEZE_CODES:
        state["live_data"][code] = {
            "Stock": code,
            "LTP_Num": None,
            "Prev_Close": None,
            "Qty": QTY_MAP.get(code, 1),
            "Profit_Num": None,
            "Volume_Num": None,
            "Buy_Pct": 50.0,
            "Sell_Pct": 50.0,
            "Updated_At": "Waiting...",
        }
    return lock, state


def compute_buy_sell_pct(tick: dict, fallback_buy: float, fallback_sell: float) -> tuple[float, float]:
    buy_val = None
    sell_val = None
    for k in ("total_buy_qty", "bQty", "bqty", "best_bid_quantity", "buy_qty"):
        if k in tick and tick[k] is not None and str(tick[k]).strip() != "":
            buy_val = float(tick[k])
            break
    for k in ("total_sell_qty", "sQty", "sqty", "best_ask_quantity", "sell_qty"):
        if k in tick and tick[k] is not None and str(tick[k]).strip() != "":
            sell_val = float(tick[k])
            break

    if buy_val is None and sell_val is None:
        return fallback_buy, fallback_sell

    b = buy_val if buy_val is not None else 0.0
    s = sell_val if sell_val is not None else 0.0
    total = b + s
    if total <= 0:
        return 50.0, 50.0
    buy_pct = round((b / total) * 100, 1)
    sell_pct = round(100.0 - buy_pct, 1)
    return buy_pct, sell_pct


def start_stream(api_key: str, api_secret: str, session_token: str):
    lock, state = get_shared_store()
    with lock:
        if state["connected"]:
            return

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
                ticker = state["token_to_ticker"].get(ws_sym)
                if not ticker or ticker not in state["live_data"]:
                    continue

                row = state["live_data"][ticker]
                ltp = tick.get("last")
                vol = tick.get("ttq")
                prev_close = tick.get("close") or tick.get("previous_close")

                if prev_close is not None and float(prev_close) > 0:
                    row["Prev_Close"] = float(prev_close)

                if ltp is not None:
                    ltp_f = float(ltp)
                    row["LTP_Num"] = ltp_f
                    if row["Prev_Close"] is None:
                        row["Prev_Close"] = ltp_f
                    row["Profit_Num"] = round((ltp_f - row["Prev_Close"]) * row["Qty"], 2)

                if vol is not None:
                    row["Volume_Num"] = int(float(vol))

                buy_pct, sell_pct = compute_buy_sell_pct(tick, row["Buy_Pct"], row["Sell_Pct"])
                row["Buy_Pct"] = buy_pct
                row["Sell_Pct"] = sell_pct
                row["Updated_At"] = now_ist.strftime("%H:%M:%S")
                updated_any = True

            if updated_any:
                state["last_tick_ist"] = now_ist.strftime("%H:%M:%S")
                state["frozen_at_close"] = False

    def worker():
        try:
            breeze = BreezeConnect(api_key=api_key)
            breeze.generate_session(api_secret=api_secret, session_token=session_token)

            local_token_map = {}
            local_rows = {}

            for code in BREEZE_CODES:
                info = breeze.get_names(exchange_code="NSE", stock_code=code)
                ws_symbol = info["isec_token_level1"].strip()
                nse_ticker = info.get("exchange_stock_code", code)
                local_token_map[ws_symbol] = nse_ticker
                local_rows[nse_ticker] = {
                    "Stock": nse_ticker,
                    "LTP_Num": None,
                    "Prev_Close": None,
                    "Qty": QTY_MAP.get(code, 1),
                    "Profit_Num": None,
                    "Volume_Num": None,
                    "Buy_Pct": 50.0,
                    "Sell_Pct": 50.0,
                    "Updated_At": "Waiting...",
                }

            with lock:
                state["token_to_ticker"] = local_token_map
                state["live_data"] = local_rows

            # Assign callback BEFORE connecting, then subscribe
            breeze.on_ticks = on_ticks
            breeze.ws_connect()

            for code in BREEZE_CODES:
                breeze.subscribe_feeds(
                    exchange_code="NSE",
                    stock_code=code,
                    product_type="cash",
                    get_exchange_quotes=True,
                    get_market_depth=False,
                )

            with lock:
                state["connected"] = True
                state["error"] = None

            while True:
                now_ist = datetime.now(IST)
                if (now_ist.hour, now_ist.minute) >= MARKET_CLOSE:
                    with lock:
                        state["frozen_at_close"] = True
                    try:
                        breeze.ws_disconnect()
                    except Exception:
                        pass
                    break
                time.sleep(0.5)
        except Exception as exc:
            with lock:
                state["error"] = str(exc)
                state["connected"] = False

    threading.Thread(target=worker, daemon=True).start()


# --- Streamlit UI ---
st.set_page_config(page_title="Live NSE Feed (Breeze)", layout="wide")
st.title("Live NSE Feed — ICICI Breeze")

env_key, env_secret, env_token = get_env_credentials()

with st.sidebar:
    st.header("Credentials (.env)")
    api_key = st.text_input("BREEZE_API_KEY", value=env_key, type="password")
    api_secret = st.text_input("BREEZE_API_SECRET", value=env_secret, type="password")
    session_token = st.text_input("BREEZE_SESSION_TOKEN", value=env_token, type="password")
    connect_btn = st.button("Connect WebSocket", type="primary")

lock, state = get_shared_store()

if "auto_started" not in st.session_state:
    st.session_state["auto_started"] = False

if not st.session_state["auto_started"] and all([env_key, env_secret, env_token]):
    st.session_state["auto_started"] = True
    start_stream(env_key, env_secret, env_token)

if connect_btn:
    if not (api_key and api_secret and session_token):
        st.sidebar.error("Missing API key, secret, or session token.")
    else:
        start_stream(api_key.strip(), api_secret.strip(), session_token.strip())

now_ist = datetime.now(IST)
market_open_now = is_market_open_ist(now_ist)

with lock:
    err = state["error"]
    connected = state["connected"]
    last_tick = state["last_tick_ist"]
    frozen = state["frozen_at_close"] or (not market_open_now and (now_ist.hour, now_ist.minute) >= MARKET_CLOSE)
    rows = list(state["live_data"].values())

if err:
    st.error(f"Breeze error: {err}")

if frozen:
    st.info(f"Market closed at 3:30 PM IST — showing frozen snapshot (Last tick: {last_tick or '3:30 PM'} IST).")
elif connected:
    st.success(f"Connected ({now_ist.strftime('%H:%M:%S')} IST) | Last tick: {last_tick or 'Waiting...'}")
else:
    st.warning("Set credentials in `.env` and click **Connect WebSocket**.")

if rows:
    df_raw = pd.DataFrame(rows)
    display_df = pd.DataFrame(
        {
            "Stock": df_raw["Stock"],
            "LTP (₹)": df_raw["LTP_Num"].map(lambda x: "Waiting..." if pd.isna(x) else f"{float(x):,.2f}"),
            "Today's Profit (₹)": df_raw["Profit_Num"].map(lambda x: "-" if pd.isna(x) else f"{float(x):+,.2f}"),
            "Volume": df_raw["Volume_Num"].map(lambda x: "-" if pd.isna(x) else f"{int(float(x)):,}"),
            "Buy %": df_raw["Buy_Pct"].map(lambda x: "-" if pd.isna(x) else f"{float(x):.1f}%"),
            "Sell %": df_raw["Sell_Pct"].map(lambda x: "-" if pd.isna(x) else f"{float(x):.1f}%"),
            "Updated (IST)": df_raw["Updated_At"],
        }
    )
    st.dataframe(display_df, width="stretch", hide_index=True)
if market_open_now and connected and not frozen:
    time.sleep(0.5)
    st.rerun()