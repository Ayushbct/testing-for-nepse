
"""
Trend Target Ribbon - T1 scanner for combined_excel.xlsx

Workbook assumptions
--------------------
- One worksheet per calendar date, named YYYY_MM_DD.
- Each date worksheet contains columns: Symbol, High, Low, Close.
- Some date worksheets may be exact copies of earlier market snapshots
  (for example, when no trading took place).
- The scanner selects the latest 100 UNIQUE market snapshots, not merely
  the latest 100 worksheet names.

Duplicate handling
------------------
A worksheet is treated as a duplicate only when its complete normalized
Symbol/High/Low/Close table is identical to a previously selected sheet.
Rows are not removed just because an individual stock's Close is unchanged.

Trend Target Ribbon settings
----------------------------
ALMA: length 34, offset 0.85, sigma 6
Deviation: standard deviation 34 * 0.65
ATR: 14
Slope lookback: 3
Minimum slope score: 0.08
Stop structure lookback: 12
Minimum stop distance: 0.75 ATR
Maximum stop distance: 3.0 ATR
T1: 1R

Output
------
t1_reached_stocks.xlsx

The report includes the latest position per symbol only if that position
has reached T1. Status indicates whether it is still active, was stopped,
or was closed by an opposite trend flip after reaching T1.

IMPORTANT
---------
This is a Python translation of the discussed Pine Script rules. Compare
its signals with TradingView before relying on it for trading decisions.
"""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from typing import Optional
import os
import numpy as np
import pandas as pd
from openpyxl import load_workbook
import sending_email
sending_mail= True
email_subject=""
email_body=""
attachment_file=""

# ============================== CONFIG ==================================

DEFAULT_EXCEL_PATH = "combined_excel.xlsx"
DEFAULT_OUTPUT_PATH = "t1_reached_stocks.xlsx"

# Number of unique market-data snapshots to load.
UNIQUE_TRADING_DAYS = 100

ALMA_LENGTH = 34
ALMA_OFFSET = 0.85
ALMA_SIGMA = 6.0

DEV_LENGTH = 34
DEV_MULTIPLIER = 0.65

ATR_LENGTH = 14
SLOPE_LENGTH = 3
MIN_SLOPE_SCORE = 0.08

STOP_LOOKBACK = 12
MIN_STOP_ATR = 0.75
MAX_STOP_ATR = 3.0

REQUIRED_COLUMNS = ["Symbol", "High", "Low", "Close"]


# ============================ INDICATORS ================================

def calculate_alma(
    series: pd.Series,
    length: int,
    offset: float,
    sigma: float,
) -> pd.Series:
    """Calculate Arnaud Legoux Moving Average."""
    m = int(np.floor(offset * (length - 1)))
    s = length / sigma

    weights = np.exp(
        -((np.arange(length) - m) ** 2) / (2 * s * s)
    )
    weights /= weights.sum()

    return series.rolling(
        window=length,
        min_periods=length,
    ).apply(
        lambda values: float(np.dot(values, weights)),
        raw=True,
    )


def calculate_rma(series: pd.Series, length: int) -> pd.Series:
    """Calculate Wilder's RMA, seeded with an SMA of the first length values."""
    values = series.to_numpy(dtype=float)
    result = np.full(len(values), np.nan, dtype=float)

    if len(values) < length:
        return pd.Series(result, index=series.index)

    # Find the first consecutive window containing only valid values.
    seed_start = None
    for i in range(len(values) - length + 1):
        if np.all(np.isfinite(values[i:i + length])):
            seed_start = i
            break

    if seed_start is None:
        return pd.Series(result, index=series.index)

    seed_end = seed_start + length
    result[seed_end - 1] = np.mean(values[seed_start:seed_end])

    for i in range(seed_end, len(values)):
        if np.isfinite(values[i]) and np.isfinite(result[i - 1]):
            result[i] = (
                result[i - 1] * (length - 1) + values[i]
            ) / length

    return pd.Series(result, index=series.index)


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Add the indicators and bullish/bearish setup conditions."""
    out = df.copy()

    previous_close = out["Close"].shift(1)

    true_range = pd.concat(
        [
            out["High"] - out["Low"],
            (out["High"] - previous_close).abs(),
            (out["Low"] - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1, skipna=True)

    out["ALMA"] = calculate_alma(
        out["Close"],
        ALMA_LENGTH,
        ALMA_OFFSET,
        ALMA_SIGMA,
    )

    # Pine ta.stdev() uses biased/population standard deviation by default.
    out["DEV"] = out["Close"].rolling(
        window=DEV_LENGTH,
        min_periods=DEV_LENGTH,
    ).std(ddof=0)

    out["ATR"] = calculate_rma(true_range, ATR_LENGTH)

    out["SLOPE_SCORE"] = (
        out["ALMA"] - out["ALMA"].shift(SLOPE_LENGTH)
    ) / out["ATR"]

    out["BULL_SETUP"] = (
        (out["SLOPE_SCORE"] > MIN_SLOPE_SCORE)
        & (
            out["Close"]
            > out["ALMA"] + out["DEV"] * DEV_MULTIPLIER
        )
    )

    out["BEAR_SETUP"] = (
        (out["SLOPE_SCORE"] < -MIN_SLOPE_SCORE)
        & (
            out["Close"]
            < out["ALMA"] - out["DEV"] * DEV_MULTIPLIER
        )
    )

    return out


# =========================== WORKBOOK READER ============================

# Cache stores normalized snapshots, not calculated signals. Only load a cache
# created by this script (pickle files must be trusted).
import pickle
import posixpath
import re
import xml.etree.ElementTree as ET
from zipfile import ZipFile

CACHE_VERSION = 1


def sheet_signatures(path: Path) -> dict:
    """Read ZIP metadata for each sheet; include shared strings in signature."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    relns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with ZipFile(path) as z:
        book = ET.fromstring(z.read("xl/workbook.xml"))
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        targets = {r.attrib["Id"]: r.attrib["Target"] for r in rels}
        shared = z.getinfo("xl/sharedStrings.xml").CRC if "xl/sharedStrings.xml" in z.namelist() else None
        signatures = {}
        for sheet in book.findall("m:sheets/m:sheet", ns):
            name = sheet.attrib["name"]
            if not re.fullmatch(r"\d{4}_\d{2}_\d{2}", name):
                continue
            target = targets[sheet.attrib[f"{{{relns}}}id"]]
            member = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("xl", target))
            info = z.getinfo(member)
            signatures[name] = (info.CRC, info.file_size, shared)
    return signatures


def normalize_sheet(ws) -> pd.DataFrame:
    rows = ws.iter_rows(values_only=True)
    header = next(rows, ())
    columns = {str(v).strip(): i for i, v in enumerate(header) if v is not None}
    if not all(c in columns for c in REQUIRED_COLUMNS):
        raise ValueError(f"Missing required columns in {ws.title}")
    indices = [columns[c] for c in REQUIRED_COLUMNS]
    records = [tuple(row[i] if i < len(row) else None for i in indices) for row in rows]
    df = pd.DataFrame(records, columns=REQUIRED_COLUMNS).dropna(subset=REQUIRED_COLUMNS)
    df["Symbol"] = df["Symbol"].astype(str).str.strip().str.upper()
    for col in ["High", "Low", "Close"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=REQUIRED_COLUMNS)
    df = df[df["Symbol"].ne("")].drop_duplicates("Symbol", keep="last")
    return df.sort_values("Symbol").reset_index(drop=True)


def snapshot_fingerprint(snapshot: pd.DataFrame) -> str:
    hashed = pd.util.hash_pandas_object(snapshot, index=False).to_numpy(dtype=np.uint64)
    return hashlib.sha256(hashed.tobytes()).hexdigest()


def read_date_sheets(excel_path: str | Path, unique_limit: int = UNIQUE_TRADING_DAYS) -> pd.DataFrame:
    path = Path(excel_path).resolve()
    if not path.exists():
        raise FileNotFoundError(f"Workbook not found: {path}")
    cache_path = path.with_name(path.stem + "_market_cache.pkl")
    signatures = sheet_signatures(path)
    cache = {}
    if cache_path.exists():
        try:
            with cache_path.open("rb") as f:
                saved = pickle.load(f)
            if saved.get("version") == CACHE_VERSION:
                cache = saved["sheets"]
        except (OSError, EOFError, pickle.UnpicklingError, KeyError, AttributeError):
            print("Rebuilding unreadable cache.")
    cache = {k: v for k, v in cache.items() if k in signatures}
    frames, seen = [], set()
    parsed = reused = duplicates = 0
    workbook = None
    try:
        for name in sorted(signatures, reverse=True):
            try:
                date = pd.to_datetime(name, format="%Y_%m_%d", errors="raise")
            except ValueError:
                continue
            entry = cache.get(name)
            if entry is not None and entry[0] == signatures[name]:
                _, snapshot, fingerprint = entry
                reused += 1
            else:
                if workbook is None:
                    workbook = load_workbook(path, read_only=True, data_only=True)
                snapshot = normalize_sheet(workbook[name])
                parsed += 1
                if snapshot.empty:
                    continue
                fingerprint = snapshot_fingerprint(snapshot)
                cache[name] = (signatures[name], snapshot, fingerprint)
            if fingerprint in seen:
                duplicates += 1
                continue
            seen.add(fingerprint)
            dated = snapshot.copy()
            dated.insert(0, "Date", date)
            frames.append(dated)
            if len(frames) >= unique_limit:
                break
    finally:
        if workbook is not None:
            workbook.close()
    if not frames:
        raise ValueError("No valid market snapshots found.")
    if parsed or not cache_path.exists():
        temp = cache_path.with_suffix(".tmp")
        with temp.open("wb") as f:
            pickle.dump({"version": CACHE_VERSION, "sheets": cache}, f, protocol=pickle.HIGHEST_PROTOCOL)
        temp.replace(cache_path)
    combined = pd.concat(frames, ignore_index=True).sort_values(["Symbol", "Date"]).reset_index(drop=True)
    # print(f"Sheets parsed: {parsed} | cached: {reused} | duplicates skipped: {duplicates}")
    # print(f"Unique snapshots: {len(frames)} | {combined['Date'].min().date()} to {combined['Date'].max().date()}")
    return combined


# ============================ POSITION LOGIC ============================

def scan_one_symbol(symbol_df: pd.DataFrame) -> Optional[dict]:
    """
    Reconstruct the trend and position state for one stock.

    Returns the latest position only if that position has reached T1.
    """
    df = (
        symbol_df
        .sort_values("Date")
        .reset_index(drop=True)
    )

    df = add_indicators(df)

    trend = 0  # +1 bullish, -1 bearish, 0 not established
    position = None
    latest_position = None

    for i in range(len(df)):
        row = df.iloc[i]

        if not (
            np.isfinite(row["SLOPE_SCORE"])
            and np.isfinite(row["ALMA"])
            and np.isfinite(row["DEV"])
            and np.isfinite(row["ATR"])
        ):
            continue

        bull_setup = bool(row["BULL_SETUP"])
        bear_setup = bool(row["BEAR_SETUP"])

        previous_trend = trend

        if bull_setup:
            trend = 1
        elif bear_setup:
            trend = -1

        bullish_flip = trend == 1 and previous_trend != 1
        bearish_flip = trend == -1 and previous_trend != -1
        trend_flip = bullish_flip or bearish_flip

        # Close an existing position on an opposite trend flip.
        if (
            position is not None
            and trend_flip
            and trend == -position["Direction"]
        ):
            position["Status"] = "CLOSED_BY_TREND_FLIP"
            position["Exit Date"] = row["Date"]
            position["Exit Price"] = float(row["Close"])

            latest_position = position.copy()
            position = None

        # Open a new position on a trend flip.
        if position is None and trend_flip:
            direction = 1 if bullish_flip else -1
            entry_price = float(row["Close"])

            # Pine structure stop uses the previous bar's rolling
            # lowest low / highest high over STOP_LOOKBACK.
            if i > 0:
                prior_start = max(0, i - STOP_LOOKBACK)
                prior_window = df.iloc[prior_start:i]

                if direction == 1:
                    structure_stop = float(prior_window["Low"].min())
                    raw_risk = entry_price - structure_stop
                else:
                    structure_stop = float(prior_window["High"].max())
                    raw_risk = structure_stop - entry_price
            else:
                raw_risk = 0.0

            atr = float(row["ATR"])

            risk_distance = max(
                raw_risk,
                atr * MIN_STOP_ATR,
            )
            risk_distance = min(
                risk_distance,
                atr * MAX_STOP_ATR,
            )

            stop_loss = entry_price - direction * risk_distance
            target1 = entry_price + direction * risk_distance

            position = {
                "Symbol": str(row["Symbol"]),
                "Signal": "LONG" if direction == 1 else "SHORT",
                "Direction": direction,
                "Entry Date": row["Date"],
                "Entry Price": entry_price,
                "Stop Loss": stop_loss,
                "T1 Target": target1,
                "T1 Reached": False,
                "T1 Date": pd.NaT,
                "Status": "ACTIVE",
                "Exit Date": pd.NaT,
                "Exit Price": np.nan,
                "Entry Index": i,
            }

        if position is None:
            continue

        # Stop is checked before target, and only after the entry bar.
        stopped = False

        if i > position["Entry Index"]:
            if (
                position["Direction"] == 1
                and float(row["Low"]) <= position["Stop Loss"]
            ):
                stopped = True

            elif (
                position["Direction"] == -1
                and float(row["High"]) >= position["Stop Loss"]
            ):
                stopped = True

        if stopped:
            position["Status"] = "STOPPED"
            position["Exit Date"] = row["Date"]
            position["Exit Price"] = position["Stop Loss"]

            latest_position = position.copy()
            position = None
            continue

        # T1 can be reached on the entry bar.
        if not position["T1 Reached"]:
            target_hit = (
                position["Direction"] == 1
                and float(row["High"]) >= position["T1 Target"]
            ) or (
                position["Direction"] == -1
                and float(row["Low"]) <= position["T1 Target"]
            )

            if target_hit:
                position["T1 Reached"] = True
                position["T1 Date"] = row["Date"]
                position["Status"] = "T1_REACHED"

    # If a position remains open, it is the latest position.
    if position is not None:
        latest_position = position.copy()

    if (
        latest_position is None
    ):
        return None

    latest_row = df.iloc[-1]

    latest_position["Latest Date"] = latest_row["Date"]
    latest_position["Latest Close"] = float(latest_row["Close"])

    if latest_position["Signal"] == "LONG":
        return_to_t1 = (
            latest_position["T1 Target"]
            / latest_position["Entry Price"] - 1
        ) * 100
    else:
        return_to_t1 = (
            latest_position["Entry Price"]
            / latest_position["T1 Target"] - 1
        ) * 100

    latest_position["Return to T1 (%)"] = return_to_t1

    latest_position.pop("Direction", None)
    latest_position.pop("Entry Index", None)

    return latest_position


def find_long_not_t1_stocks(
    excel_path: str | Path,
    unique_limit: int = UNIQUE_TRADING_DAYS,
) -> pd.DataFrame:

    combined = read_date_sheets(
        excel_path,
        unique_limit=unique_limit,
    )

    results = []

    # Latest 7 unique market dates
    latest_7_dates = (
        pd.to_datetime(combined["Date"])
        .drop_duplicates()
        .sort_values(ascending=False)
        .head(7)
    )

    print("Scanning for LONG signals that have not reached T1...")

    for symbol, symbol_df in combined.groupby("Symbol", sort=True):
        try:
            result = scan_one_symbol(symbol_df)

            if result is None:
                continue

            entry_date = pd.Timestamp(result["Entry Date"])

            # LONG + T1 not reached + still active
            if (
                result["Signal"] == "LONG"
                and not result["T1 Reached"]
                and result["Status"] == "ACTIVE"
                and entry_date in latest_7_dates.values
            ):
                results.append(result)

                # print(
                #     f"LONG pending T1: {symbol} | "
                #     f"Entry: {entry_date.date()} | "
                #     f"Entry Price: {result['Entry Price']} | "
                #     f"T1: {result['T1 Target']}"
                # )

        except Exception as exc:
            print(f"Error processing {symbol}: {exc}")

    columns = [
        "Symbol",
        "Signal",
        "Entry Date",
        "Entry Price",
        "Stop Loss",
        "T1 Target",
        "T1 Date",
        "Status",
        "Latest Date",
        "Latest Close",
    ]

    if not results:
        return pd.DataFrame(columns=columns)

    output = pd.DataFrame(results)
    output = output.reindex(columns=columns)

    output = output.sort_values(["Entry Date", "Symbol"],ascending=[False, True])
    global email_body

    email_body += "\n\nStocks whose position has reached Long but not T1:\n"

    if not output.empty:
        for _, row in output.iterrows():
            email_body += (
                f"\n{row['Symbol']} | "
                f"T1 Target: {row['T1 Target']:.2f} | "
                f"T1 Entry Date: {pd.Timestamp(row['Entry Date']).date()}"
            )
    else:
        email_body += "\nNo stocks have reached Long but not T1."

    return output.reset_index(drop=True)
    




# ================================ SCANNER ===============================

def find_t1_reached_stocks(
    excel_path: str | Path,
    unique_limit: int = UNIQUE_TRADING_DAYS,
) -> pd.DataFrame:
    """Return stocks whose latest reconstructed position has reached T1."""
    combined = read_date_sheets(
        excel_path,
        unique_limit=unique_limit,
    )

    results = []

    symbols = combined["Symbol"].dropna().unique()
    # print(f"\nScanning {len(symbols)} symbols...\n")
    
    for symbol, symbol_df in combined.groupby("Symbol", sort=True):
        try:
            result = scan_one_symbol(symbol_df)

            if result is not None:
                results.append(result)
                
                # print(
                #     f"T1 reached: {symbol} | "
                #     f"{result['Signal']} | "
                #     f"T1 date: {pd.Timestamp(result['T1 Date']).date()} | "
                #     f"Status: {result['Status']}"
                # )

        except Exception as exc:
            print(f"Error processing {symbol}: {exc}")

    columns = [
        "Symbol",
        "Signal",
        "Entry Date",
        "Entry Price",
        "Stop Loss",
        "T1 Target",
        "T1 Date",
        "Status",
        "Exit Date",
        "Exit Price",
        "Latest Date",
        "Latest Close",
        "Return to T1 (%)",
    ]

    if not results:
        return pd.DataFrame(columns=columns)

    output = pd.DataFrame(results)
    output = output.reindex(columns=columns)

    # Get the latest 7 unique market dates
    latest_7_dates = (
        pd.to_datetime(combined["Date"])
        .drop_duplicates()
        .sort_values(ascending=False)
        .head(7)
    )

    # Keep only stocks whose T1 was reached within those dates
    output["T1 Date"] = pd.to_datetime(output["T1 Date"])

    output = output[
    (output["T1 Date"].isin(latest_7_dates)) &
    (output["Signal"] == "LONG")
    ].copy()

    # Sort newest T1 hits first
    output = output.sort_values(
        ["T1 Date", "Symbol"],
        ascending=[False, True]
    ).reset_index(drop=True)

    global email_body

    email_body += "Stocks whose position has reached T1:\n"

    if not output.empty:
        for _, row in output.iterrows():
            email_body += (
                f"\n{row['Symbol']} | "
                f"T1 date: {pd.Timestamp(row['T1 Date']).date()}"
            )
    else:
        email_body += "\nNo stocks have reached T1."

    return output.reset_index(drop=True)


# ================================= MAIN ==================================

def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Scan combined_excel.xlsx for stocks whose latest "
            "Trend Target Ribbon position has reached T1."
        )
    )

    parser.add_argument(
        "--input",
        default=DEFAULT_EXCEL_PATH,
        help="Input Excel workbook (default: combined_excel.xlsx)",
    )

    parser.add_argument(
        "--output",
        default=DEFAULT_OUTPUT_PATH,
        help="Output Excel report (default: t1_reached_stocks.xlsx)",
    )

    parser.add_argument(
        "--days",
        type=int,
        default=UNIQUE_TRADING_DAYS,
        help=f"Number of unique snapshots to load (default: {UNIQUE_TRADING_DAYS})",
    )

    args = parser.parse_args()

    if args.days < 1:
        parser.error("--days must be at least 1")

    # print("=" * 65)
    # print("TREND TARGET RIBBON - T1 STOCK SCANNER")
    # print("=" * 65)
    # print(f"Input workbook: {Path(args.input).resolve()}")
    # print(f"Unique snapshots requested: {args.days}\n")

    results = find_t1_reached_stocks(
        args.input,
        unique_limit=args.days,
    )

    # print("\n" + "=" * 65)
    # print("SCAN RESULTS")
    # print("=" * 65)

    if results.empty:
        print("No latest positions have reached T1.")
    else:
        print(
            f"Found {len(results)} stock(s) whose latest position "
            "has reached T1:"
        )
        # print(results.to_string(index=False))

    output_path = Path(args.output)
    results.to_excel(
        output_path,
        index=False,
        engine="openpyxl",
    )

    print(f"Excel report saved to: {output_path.resolve()}")
    
    # Generate second report: LONG signals not yet reaching T1
    pending_results = find_long_not_t1_stocks(
        args.input,
        unique_limit=args.days,
    )

    pending_output = Path("long_stocks_pending_t1.xlsx")

    pending_results.to_excel(
        pending_output,
        index=False,
        engine="openpyxl",
    )

    
    print(
        f"Pending T1 report saved to: {pending_output.resolve()}"
    )

if __name__ == "__main__":
    main()
    if sending_mail:
        
        email_subject=f"Trend Target Ribbon - T1 Stock Scanner Report"
        print(f"{email_subject}")
        print(f"\n{email_body}")
        sending_email.send_email(email_subject, email_body)
        print(f"Email sent successfully.")
            
