import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
import pandas as pd
import pytz
from breeze_connect import BreezeConnect
from dotenv import load_dotenv

IST = pytz.timezone("Asia/Kolkata")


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


def _extract_buy_sell_pct(breeze: BreezeConnect, isec_code: str) -> tuple[float, float, float, int, int]:
    """
    Fetches NSE quote + total order book quantities.
    Returns (buy_pct, sell_pct, ltp, bid_total, ask_total) formatted to 2 decimals.
    """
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
            ltp = float(data.get("ltp") or 0)

            buy_qty = None
            for k in ("total_buy_qty", "bqty", "bQty", "best_bid_quantity", "bid_qty"):
                val = data.get(k)
                if val is not None and str(val).strip() != "" and float(val) > 0:
                    buy_qty = float(val)
                    break

            sell_qty = None
            for k in (
                "total_sell_qty",
                "sqty",
                "sQty",
                "best_ask_quantity",
                "best_offer_quantity",
                "ask_qty",
                "offer_qty",
            ):
                val = data.get(k)
                if val is not None and str(val).strip() != "" and float(val) > 0:
                    sell_qty = float(val)
                    break

            if buy_qty is not None and sell_qty is not None and (buy_qty + sell_qty) > 0:
                buy_pct = round((buy_qty / (buy_qty + sell_qty)) * 100, 2)
                sell_pct = round(100.0 - buy_pct, 2)
                return buy_pct, sell_pct, ltp, int(buy_qty), int(sell_qty)

            return 50.00, 50.00, ltp, 0, 0
    except Exception:
        pass
    return 50.00, 50.00, 0.0, 0, 0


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
            # Unpack all 5 values returned by _extract_buy_sell_pct
            buy_pct, sell_pct, ltp, bid_total, ask_total = _extract_buy_sell_pct(breeze, isec_code)

            # Fallback 1: Live WebSocket depth from Streamlit if available
            if buy_pct == 50.00 and sell_pct == 50.00 and live_depth_fallback:
                fb = live_depth_fallback.get(nse_sym)
                if fb:
                    buy_pct = float(fb.get("Buy_Pct", 50.00))
                    sell_pct = float(fb.get("Sell_Pct", 50.00))

            today_morning = morning_df[morning_df["trade_date"] == today_date]
            open_915 = float(today_morning.iloc[0]["open"])
            close_945 = float(today_morning.iloc[-1]["close"])

            if ltp <= 0:
                ltp = close_945

            # Determine BUY vs SELL: use order book % if available, else 9:15->9:45 price direction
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
    evaluates Buy % vs Sell %, and returns (recommended_codes, candidate_details).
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