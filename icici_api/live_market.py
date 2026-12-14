import io
import zipfile
import pandas as pd
import requests

# 1. Fetch official Nifty 200 constituent symbols from NSE Indices
nse_url = "https://www.niftyindices.com/IndexConstituent/ind_nifty200list.csv"
headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://www.niftyindices.com/",
}
nse_resp = requests.get(nse_url, headers=headers, timeout=15)
nse_resp.raise_for_status()

nifty200_df = pd.read_csv(io.BytesIO(nse_resp.content))
nse_symbols = set(nifty200_df["Symbol"].astype(str).str.strip())

# 2. Download & extract ICICI Direct Security Master
master_url = "https://directlink.icicidirect.com/NewSecurityMaster/SecurityMaster.zip"
resp = requests.get(master_url, headers=headers, timeout=30)
resp.raise_for_status()

with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
    with z.open("NSEScripMaster.txt") as f:
        breeze_df = pd.read_csv(f, low_memory=False)

# Clean column names and string values
breeze_df.columns = [c.strip().strip('"') for c in breeze_df.columns]
for col in ["Series", "ExchangeCode", "ShortName", "CompanyName", "Token"]:
    if col in breeze_df.columns:
        breeze_df[col] = breeze_df[col].astype(str).str.strip().str.strip('"')

# 3. Filter for Nifty 200 EQ stocks
nifty200_breeze = (
    breeze_df[(breeze_df["Series"] == "EQ") & (breeze_df["ExchangeCode"].isin(nse_symbols))]
    .drop_duplicates(subset=["ExchangeCode"])
    .sort_values("ExchangeCode")
    .reset_index(drop=True)
)

# Print all 200 stocks cleanly in the terminal
pd.set_option("display.max_rows", 250)
pd.set_option("display.max_columns", 10)
pd.set_option("display.width", 1000)

result_df = nifty200_breeze[["ExchangeCode", "ShortName", "CompanyName", "Token"]].rename(
    columns={
        "ExchangeCode": "NSE_Symbol",
        "ShortName": "Breeze_Code",
        "CompanyName": "Company_Name",
        "Token": "WS_Token",
    }
)

print(f"Total Nifty 200 Stocks Matched: {len(result_df)}\n")
print(result_df.to_string(index=True))

# Optional: Save to CSV so you can open or inspect all 200 anytime
result_df.to_csv("nifty200_breeze_codes.csv", index=False)
print("\nSaved full list to nifty200_breeze_codes.csv")