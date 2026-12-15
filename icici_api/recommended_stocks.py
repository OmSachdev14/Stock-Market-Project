import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
import pandas as pd
import pytz
from breeze_connect import BreezeConnect
from dotenv import load_dotenv

IST = pytz.timezone("Asia/Kolkata")
_WS_LOCK = threading.Lock()


def find_project_file(filename: str) -> str:
    """
    Searches the current script's directory, current working directory,
    and up to 3 parent folders to locate `filename`.
    """
    start_dirs = [
        os.path.dirname(os.path.abspath(__file__)),
        os.getcwd(),
    ]
    checked = set()
    for start in start_dirs:
        curr = start
        for _ in range(4):
            if curr in checked:
                break
            checked.add(curr)
            candidate = os.path.join(curr, filename)
            if os.path.exists(candidate):
                return candidate
            parent = os.path.dirname(curr)
            if parent == curr:
                break
            curr = parent
    raise FileNotFoundError(
        f"Could not find '{filename}' in {os.path.dirname(os.path.abspath(__file__))} or its parent folders."
    )


try:
    load_dotenv(find_project_file(".env"), override=True)
except FileNotFoundError:
    load_dotenv(override=True)


def load_nifty200_master(csv_path: str | None = None) -> dict:
    if csv_path is None:
        csv_path = find_project_file("nifty200_breeze_codes.csv")
    df = pd.read_csv(csv_path)
    master = {}
    for _, row in df.iterrows():
        nse_sym = str(row["NSE_Symbol"]).strip()
        master[nse_sym] = {
            "isec_code": str(row["Breeze_Code"]).strip(),
            "company_name": str(row["Company_Name"]).strip(),
            "ws_token": f"4.1!{str(row['WS_Token']).strip()}",
        }
    return master


def _fetch_ltp_quote(breeze: BreezeConnect, isec_code: str) -> float:
    """Fetches the latest LTP from get_quotes (ignoring Level-1 best_bid_quantity / best_offer_quantity)."""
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
            data = next(
                (r for r in records if str(r.get("exchange_code", "")).upper() == "NSE"),
                records[0],
            )
            return float(data.get("ltp") or 0)
    except Exception:
        pass
    return 0.0


def _fetch_total_buy_sell_from_ws(
    breeze: BreezeConnect,
    isec_code: str,
    ws_token: str,
    timeout: float = 2.5,
) -> tuple[int, int]:
    """
    Subscribes to Breeze market depth feed for `isec_code` and captures
    `totalBuyQt` and `totalSellQ` from the live WebSocket tick.
    """
    totals = {"buy": 0, "sell": 0}

    with _WS_LOCK:
        prev_cb = getattr(breeze, "on_ticks", None)

        def _temp_on_ticks(ticks):
            if callable(prev_cb):
                try:
                    prev_cb(ticks)
                except Exception:
                    pass
            tick_list = ticks if isinstance(ticks, list) else [ticks]
            for t in tick_list:
                if not isinstance(t, dict):
                    continue
                sym = str(t.get("symbol", "")).strip()
                if sym and sym != ws_token:
                    continue

                raw_buy = t.get("totalBuyQt") if t.get("totalBuyQt") is not None else t.get("total_buy_qty")
                raw_sell = t.get("totalSellQ") if t.get("totalSellQ") is not None else t.get("total_sell_qty")

                if raw_buy is not None and raw_sell is not None:
                    b_int = int(float(raw_buy))
                    s_int = int(float(raw_sell))
                    if (b_int + s_int) > 0:
                        totals["buy"] = b_int
                        totals["sell"] = s_int

        try:
            breeze.on_ticks = _temp_on_ticks
            breeze.subscribe_feeds(
                exchange_code="NSE",
                stock_code=isec_code,
                product_type="cash",
                get_exchange_quotes=True,
                get_market_depth=True,
            )
            deadline = time.time() + timeout
            while time.time() < deadline:
                if (totals["buy"] + totals["sell"]) > 0:
                    break
                time.sleep(0.1)
        except Exception:
            pass
        finally:
            if prev_cb is not None:
                breeze.on_ticks = prev_cb

    return totals["buy"], totals["sell"]


def _evaluate_single_stock(
    breeze: BreezeConnect,
    nse_sym: str,
    meta: dict,
    now_ist: datetime,
    live_depth_fallback: dict | None = None,
) -> dict | None:
    """
    Computes 09:15–09:45 IST volume for today vs the prior 10 trading days.
    Returns candidate dict if 3.0 < rel_vol < 4.0, else None.
    """
    isec_code = meta["isec_code"]
    from_dt = (now_ist - timedelta(days=22)).strftime("%Y-%m-%dT09:15:00.000Z")
    to_dt = now_ist.strftime("%Y-%m-%dT15:30:00.000Z")

    records = []
    for attempt in range(2):
        try:
            resp = breeze.get_historical_data_v2(
                interval="5minute",
                from_date=from_dt,
                to_date=to_dt,
                stock_code=isec_code,
                exchange_code="NSE",
                product_type="cash",
            )
            records = resp.get("Success", []) if isinstance(resp, dict) else []
            if records:
                break
        except Exception:
            time.sleep(0.35 * (attempt + 1))

    if not records:
        return None

    try:
        df = pd.DataFrame(records)
        df["datetime"] = pd.to_datetime(df["datetime"])
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0)
        df["open"] = pd.to_numeric(df["open"], errors="coerce")
        df["close"] = pd.to_numeric(df["close"], errors="coerce")
        df = df.dropna(subset=["datetime", "close"]).sort_values("datetime")
        df["trade_date"] = df["datetime"].dt.date

        # Strictly 09:15 to 09:45 IST morning window
        hm = df["datetime"].dt.hour * 100 + df["datetime"].dt.minute
        morning_df = df[(hm >= 915) & (hm < 945)]
        if morning_df.empty:
            return None

        vol_by_day = morning_df.groupby("trade_date")["volume"].sum().sort_index()
        if len(vol_by_day) < 3:
            return None

        today_date = vol_by_day.index[-1]
        today_vol = float(vol_by_day.iloc[-1])
        hist_10d = vol_by_day.iloc[:-1].tail(10)
        avg_10d_vol = float(hist_10d.mean())

        if avg_10d_vol <= 0 or today_vol <= 0:
            return None

        rel_vol = round(today_vol / avg_10d_vol, 2)

        if 3.0 < rel_vol < 4.0:
            bid_total = 0
            ask_total = 0

            # 1. Reuse live WebSocket totalBuyQt / totalSellQ from Streamlit if already subscribed
            if live_depth_fallback and nse_sym in live_depth_fallback:
                fb = live_depth_fallback[nse_sym]
                bid_total = int(fb.get("Bid_Total", 0))
                ask_total = int(fb.get("Ask_Total", 0))

            # 2. Otherwise fetch `totalBuyQt` & `totalSellQ` directly from Breeze WebSocket
            if (bid_total + ask_total) == 0:
                bid_total, ask_total = _fetch_total_buy_sell_from_ws(
                    breeze, isec_code, meta["ws_token"]
                )

            total_orders = bid_total + ask_total
            if total_orders > 0:
                buy_pct = round((bid_total / total_orders) * 100, 2)
                sell_pct = round((ask_total / total_orders) * 100, 2)
            else:
                buy_pct, sell_pct = 50.00, 50.00

            today_morning = morning_df[morning_df["trade_date"] == today_date]
            open_915 = float(today_morning.iloc[0]["open"])
            close_945 = float(today_morning.iloc[-1]["close"])

            ltp = _fetch_ltp_quote(breeze, isec_code)
            if ltp <= 0:
                ltp = close_945

            # Determine BUY vs SELL strictly from totalBuyQt vs totalSellQ (fallback to 9:15->9:45 price direction if 0)
            if buy_pct > sell_pct:
                signal = "BUY"
            elif sell_pct > buy_pct:
                signal = "SELL"
            else:
                signal = "BUY" if close_945 >= open_915 else "SELL"

            return {
                "Stock": nse_sym,
                "Breeze_Code": isec_code,
                "Rel_Vol": rel_vol,
                "Today_945_Vol": int(today_vol),
                "Avg_10D_945_Vol": int(avg_10d_vol),
                "Buy_Pct": buy_pct,
                "Sell_Pct": sell_pct,
                "Bid_Total": bid_total,
                "Ask_Total": ask_total,
                "Signal": signal,
                "LTP": ltp,
            }
    except Exception:
        return None
    return None


def get_todays_recommendations(
    breeze: BreezeConnect,
    master_map: dict | None = None,
    max_workers: int = 4,
    live_depth_fallback: dict | None = None,
) -> tuple[list[str], list[dict]]:
    """
    Scans all 200 Nifty stocks for 3.0x < 9:45 Relative Volume < 4.0x,
    evaluates totalBuyQt vs totalSellQ %, and returns (recommended_codes, candidate_details).
    """
    if master_map is None:
        master_map = load_nifty200_master()

    now_ist = datetime.now(IST)
    candidates = []

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(_evaluate_single_stock, breeze, sym, meta, now_ist, live_depth_fallback): sym
            for sym, meta in master_map.items()
        }
        for future in as_completed(futures):
            res = future.result()
            if res is not None:
                candidates.append(res)

    candidates.sort(key=lambda x: x["Rel_Vol"], reverse=True)
    recommended_codes = [c["Stock"] for c in candidates]
    return recommended_codes, candidates


if __name__ == "__main__":
    api_key = os.getenv("BREEZE_API_KEY", "").strip()
    api_secret = os.getenv("BREEZE_API_SECRET", "").strip()
    session_token = os.getenv("BREEZE_SESSION_TOKEN", "").strip()

    breeze_client = BreezeConnect(api_key=api_key)
    breeze_client.generate_session(api_secret=api_secret, session_token=session_token)
    breeze_client.ws_connect()

    master = load_nifty200_master()
    print(f"Loaded CSV from: {find_project_file('nifty200_breeze_codes.csv')}")
    print(f"Scanning {len(master)} Nifty 200 stocks...")
    t0 = time.time()
    rec_list, details = get_todays_recommendations(breeze_client, master)
    print(f"\nCompleted in {time.time() - t0:.1f}s")
    print("RECOMMENDED_STOCKS =", rec_list)
    if details:
        print("\nDetailed Breakdown:")
        print(pd.DataFrame(details).to_string(index=False))