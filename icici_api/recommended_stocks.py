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

# --- Strategy Parameters (matching backtest) ---
REL_VOL_MIN = 3.0
REL_VOL_MAX = 4.0        # Set to None for all > 3.0x
STOP_LOSS_PCT = 1.5      # -1.5%
TARGET_PCT = 3.0         # +3.0%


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


def _resolve_target_datetime(target_date: str | datetime | None) -> tuple[datetime, bool]:
    """
    Parses `target_date` (e.g., '2025-11-14') or defaults to today in IST.
    Returns (target_dt_ist, is_today).
    """
    now_ist = datetime.now(IST)
    if target_date is None or (isinstance(target_date, str) and not target_date.strip()):
        return now_ist, True

    if isinstance(target_date, str):
        parsed = datetime.strptime(target_date.strip(), "%Y-%m-%d")
        target_dt = IST.localize(parsed.replace(hour=15, minute=30, second=0, microsecond=0))
    else:
        target_dt = target_date.astimezone(IST) if target_date.tzinfo else IST.localize(target_date)

    is_today = target_dt.date() == now_ist.date()
    return target_dt, is_today


def _fetch_ltp_quote(breeze: BreezeConnect, isec_code: str) -> float:
    """Fetches the latest LTP from get_quotes."""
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
    target_dt: datetime,
    is_today: bool,
    live_depth_fallback: dict | None = None,
) -> dict | None:
    """
    Computes 09:15–09:45 IST volume for `target_dt` vs the prior 10 trading days.
    Uses 09:15–09:45 intraday VWAP (close_945 >= vwap_945 -> BUY, else SELL).
    If scanning a historical date, also simulates the rest-of-day Target/SL outcome.
    """
    isec_code = meta["isec_code"]
    from_dt = (target_dt - timedelta(days=25)).strftime("%Y-%m-%dT09:15:00.000Z")
    to_dt = target_dt.strftime("%Y-%m-%dT15:30:00.000Z")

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
        for col in ("open", "high", "low", "close", "volume"):
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["datetime", "open", "high", "low", "close"]).fillna({"volume": 0})
        df = df.drop_duplicates(subset=["datetime"]).sort_values("datetime").reset_index(drop=True)
        df["trade_date"] = df["datetime"].dt.date
        df["hm"] = df["datetime"].dt.hour * 100 + df["datetime"].dt.minute

        # Keep data only up to target_dt's date
        df = df[df["trade_date"] <= target_dt.date()]
        if df.empty:
            return None

        # Strictly 09:15 to 09:45 IST morning window
        morning_df = df[(df["hm"] >= 915) & (df["hm"] < 945)]
        if morning_df.empty:
            return None

        vol_by_day = morning_df.groupby("trade_date")["volume"].sum().sort_index()
        if target_dt.date() not in vol_by_day.index:
            if not is_today:
                return None
            eval_date = vol_by_day.index[-1]
        else:
            eval_date = target_dt.date()

        eval_idx = vol_by_day.index.get_loc(eval_date)
        if eval_idx < 10:
            return None

        eval_vol = float(vol_by_day.iloc[eval_idx])
        hist_10d = vol_by_day.iloc[eval_idx - 10 : eval_idx]
        avg_10d_vol = float(hist_10d.mean())

        if avg_10d_vol <= 0 or eval_vol <= 0:
            return None

        rel_vol = round(eval_vol / avg_10d_vol, 2)

        if rel_vol <= REL_VOL_MIN:
            return None
        if REL_VOL_MAX is not None and rel_vol >= REL_VOL_MAX:
            return None

        day_morning = morning_df[morning_df["trade_date"] == eval_date]
        close_945 = float(day_morning.iloc[-1]["close"])
        if close_945 <= 0:
            return None

        # Intraday VWAP (09:15–09:45 IST)
        typical_price = (day_morning["high"] + day_morning["low"] + day_morning["close"]) / 3.0
        vwap_945 = float((typical_price * day_morning["volume"]).sum() / eval_vol)

        # Backtest Signal Rule: Price vs. VWAP at 09:45 IST
        signal = "BUY" if close_945 >= vwap_945 else "SELL"

        if signal == "BUY":
            sl_price = round(close_945 * (1 - STOP_LOSS_PCT / 100.0), 2)
            tgt_price = round(close_945 * (1 + TARGET_PCT / 100.0), 2)
        else:
            sl_price = round(close_945 * (1 + STOP_LOSS_PCT / 100.0), 2)
            tgt_price = round(close_945 * (1 - TARGET_PCT / 100.0), 2)

        bid_total, ask_total = 0, 0
        buy_pct, sell_pct = 50.00, 50.00
        ltp = close_945

        if is_today:
            if live_depth_fallback and nse_sym in live_depth_fallback:
                fb = live_depth_fallback[nse_sym]
                bid_total = int(fb.get("Bid_Total", 0))
                ask_total = int(fb.get("Ask_Total", 0))

            if (bid_total + ask_total) == 0:
                bid_total, ask_total = _fetch_total_buy_sell_from_ws(
                    breeze, isec_code, meta["ws_token"]
                )

            total_orders = bid_total + ask_total
            if total_orders > 0:
                buy_pct = round((bid_total / total_orders) * 100, 2)
                sell_pct = round((ask_total / total_orders) * 100, 2)

            live_ltp = _fetch_ltp_quote(breeze, isec_code)
            if live_ltp > 0:
                ltp = live_ltp

        outcome = "LIVE"
        exit_price = None
        exit_time = None
        pnl_pct = None

        day_rest = df[(df["trade_date"] == eval_date) & (df["hm"] >= 945)]
        if not is_today and not day_rest.empty:
            outcome = "EOD_CLOSED"
            exit_price = float(day_rest.iloc[-1]["close"])
            exit_time = day_rest.iloc[-1]["datetime"].strftime("%H:%M")

            for _, candle in day_rest.iterrows():
                c_high = float(candle["high"])
                c_low = float(candle["low"])
                c_time = candle["datetime"].strftime("%H:%M")

                if signal == "BUY":
                    hit_sl = c_low <= sl_price
                    hit_tgt = c_high >= tgt_price
                else:
                    hit_sl = c_high >= sl_price
                    hit_tgt = c_low <= tgt_price

                if hit_sl:
                    outcome = "SL_HIT"
                    exit_price = sl_price
                    exit_time = c_time
                    break
                elif hit_tgt:
                    outcome = "TARGET_HIT"
                    exit_price = tgt_price
                    exit_time = c_time
                    break

            if signal == "BUY":
                pnl_pct = round(((exit_price - close_945) / close_945) * 100.0, 2)
            else:
                pnl_pct = round(((close_945 - exit_price) / close_945) * 100.0, 2)

        return {
            "Date": str(eval_date),
            "Stock": nse_sym,
            "Breeze_Code": isec_code,
            "Rel_Vol": rel_vol,
            "Today_945_Vol": int(eval_vol),
            "Avg_10D_945_Vol": int(avg_10d_vol),
            "Entry_945": round(close_945, 2),
            "VWAP_945": round(vwap_945, 2),
            "Signal": signal,
            "SL_Price": sl_price,
            "Target_Price": tgt_price,
            "LTP": round(ltp, 2),
            "Buy_Pct": buy_pct,
            "Sell_Pct": sell_pct,
            "Bid_Total": bid_total,
            "Ask_Total": ask_total,
            "Outcome": outcome,
            "Exit_Price": round(exit_price, 2) if exit_price is not None else None,
            "Exit_Time": exit_time,
            "PnL_Pct": pnl_pct,
        }
    except Exception:
        return None


def get_todays_recommendations(
    breeze: BreezeConnect,
    master_map: dict | None = None,
    max_workers: int = 4,
    live_depth_fallback: dict | None = None,
    target_date: str | datetime | None = None,
) -> tuple[list[str], list[dict]]:
    """
    Scans all 200 Nifty stocks for 09:15–09:45 Relative Volume between REL_VOL_MIN and REL_VOL_MAX,
    assigns BUY/SELL using Price vs. VWAP at 09:45 IST, and returns (recommended_codes, candidate_details).

    Pass `target_date="YYYY-MM-DD"` to backtest a specific historical date,
    or leave it as None to automatically use today's date (IST).
    """
    if master_map is None:
        master_map = load_nifty200_master()

    target_dt, is_today = _resolve_target_datetime(target_date)
    candidates = []

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                _evaluate_single_stock,
                breeze,
                sym,
                meta,
                target_dt,
                is_today,
                live_depth_fallback,
            ): sym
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

    user_date = input("Enter date to scan (YYYY-MM-DD) or press Enter for today: ").strip()
    target_date_arg = user_date if user_date else None

    target_dt, is_today = _resolve_target_datetime(target_date_arg)
    if is_today:
        breeze_client.ws_connect()

    master = load_nifty200_master()
    print(f"Loaded CSV from: {find_project_file('nifty200_breeze_codes.csv')}")
    print(
        f"Scanning {len(master)} Nifty 200 stocks for {target_dt.strftime('%Y-%m-%d')} "
        f"(RelVol {REL_VOL_MIN}x–{REL_VOL_MAX}x | Signal: Price vs VWAP @ 09:45)..."
    )

    t0 = time.time()
    rec_list, details = get_todays_recommendations(
        breeze_client,
        master,
        target_date=target_date_arg,
    )
    print(f"\nCompleted in {time.time() - t0:.1f}s")
    print("RECOMMENDED_STOCKS =", rec_list)
    if details:
        print("\nDetailed Breakdown:")
        print(pd.DataFrame(details).to_string(index=False))
        if not is_today:
            pnl_vals = [d["PnL_Pct"] for d in details if d["PnL_Pct"] is not None]
            if pnl_vals:
                print(f"\nDay Average P&L: {sum(pnl_vals) / len(pnl_vals):+.2f}% across {len(pnl_vals)} trades")
    else:
        print("\nNo stocks matched the criteria for this date.")