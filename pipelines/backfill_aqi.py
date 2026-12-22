"""Historical CPCB AQI bulletin backfill orchestrator.

Downloads missing daily PDFs over a date range using CPCB's Base64 public-files
endpoint (HTTP GET only), extracts each PDF explicitly by path, normalizes
city/state/pollutant fields using the existing pipeline rules, merges rows into
data/aqi_master_updated.csv with (date, area) deduplication, and rebuilds
data/aqi_features.csv once at the end.

Example usage:
    python pipelines/backfill_aqi.py --start-date 2026-12-02 --end-date 2026-12-22
    python pipelines/backfill_aqi.py --start-date 2026-12-02 --end-date 2026-12-22 --dry-run
    python pipelines/backfill_aqi.py --start-date 2026-12-21 --end-date 2026-12-22 --download-only
"""

import argparse
import datetime
import os
import re
import subprocess
import sys
import time
from typing import Dict, List, Tuple

import requests

PIPELINES_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(PIPELINES_DIR)
DATA_DIR = os.path.join(PROJECT_ROOT, "data")

if PIPELINES_DIR not in sys.path:
    sys.path.insert(0, PIPELINES_DIR)

from aqi_dowloader import (  # noqa: E402
    BULLETINS_DIR,
    HEADERS,
    IST,
    build_bulletin_url,
    get_bulletin_path,
    is_valid_pdf,
    is_valid_pdf_file,
)

REQUIRED_COLUMNS = [
    "date",
    "state",
    "area",
    "prominent_pollutants",
    "aqi_value",
    "air_quality_status",
]


def parse_iso_date(value: str) -> datetime.date:
    try:
        return datetime.date.fromisoformat(value.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid date '{value}'. Expected YYYY-MM-DD."
        ) from exc


def iter_dates(start_date: datetime.date, end_date: datetime.date) -> List[datetime.date]:
    days = (end_date - start_date).days
    return [start_date + datetime.timedelta(days=offset) for offset in range(days + 1)]


def download_with_retry(
    target_date: datetime.date,
    out_path: str,
    retries: int = 2,
    timeout: int = 30,
) -> Tuple[bool, str]:
    """Fetch a single bulletin PDF via GET with retries on transient errors."""
    url = build_bulletin_url(target_date)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    last_reason = "unknown error"
    for attempt in range(retries + 1):
        try:
            response = requests.get(url, headers=HEADERS, timeout=timeout)
            if is_valid_pdf(response):
                with open(out_path, "wb") as f:
                    f.write(response.content)
                return True, f"downloaded ({len(response.content)} bytes)"

            content_type = response.headers.get("Content-Type", "")
            last_reason = (
                f"HTTP {response.status_code}, Content-Type={content_type}, "
                f"Bytes={len(response.content)}"
            )
            # Only retry on transient server / rate-limit statuses
            if response.status_code not in (429, 500, 502, 503, 504):
                return False, last_reason
        except requests.RequestException as exc:
            last_reason = f"request error: {exc}"

        if attempt < retries:
            time.sleep(2 ** attempt)

    return False, last_reason


def extract_pdf_rows(pdf_path: str) -> List[Dict]:
    """Extract city AQI rows from a single explicit bulletin PDF path."""
    import pdfplumber

    filename = os.path.basename(pdf_path)
    match = re.search(r"(\d{4}-\d{2}-\d{2})", filename)
    if match is None:
        raise ValueError(
            f"Could not extract YYYY-MM-DD date from PDF filename: {filename}"
        )

    report_date = match.group(1)
    rows: List[Dict] = []

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            tables = page.extract_tables() or []
            for table in tables:
                if not table:
                    continue
                for row in table[1:]:
                    try:
                        if row is None or len(row) < 6:
                            continue

                        city = str(row[1]).strip()
                        air_quality = str(row[2]).replace("\n", " ")
                        aqi_value = int(float(row[3]))
                        pollutant = str(row[4]).replace("\n", " ")

                        rows.append(
                            {
                                "date": report_date,
                                "area": city,
                                "prominent_pollutants": pollutant,
                                "aqi_value": aqi_value,
                                "air_quality_status": air_quality,
                            }
                        )
                    except Exception:
                        # Skip non-data headers/footers cleanly
                        continue

    return rows


def clean_and_map_batch(rows: List[Dict], base_df):
    """Apply existing state mapping and pollutant cleaning logic to batch rows."""
    import pandas as pd

    from pollutant_cleaning import clean_pollutants
    from state_mapping import MANUAL_STATE_MAP, normalize_area

    batch = pd.DataFrame(rows)
    if batch.empty:
        return batch

    batch.drop_duplicates(subset=["date", "area"], keep="last", inplace=True)
    batch["area"] = normalize_area(batch["area"])

    ref = base_df.copy()
    ref["area"] = normalize_area(ref["area"])
    city_state = (
        ref[["area", "state"]]
        .dropna(subset=["state"])
        .drop_duplicates(subset=["area"], keep="first")
    )

    batch = batch.merge(city_state, on="area", how="left")
    missing_mask = batch["state"].isna()
    batch.loc[missing_mask, "state"] = batch.loc[missing_mask, "area"].map(MANUAL_STATE_MAP)

    batch["prominent_pollutants"] = (
        batch["prominent_pollutants"]
        .astype(str)
        .apply(clean_pollutants)
    )
    batch["date"] = pd.to_datetime(batch["date"])
    return batch[REQUIRED_COLUMNS]


def merge_into_master(master_df, batch_df, save_path: str):
    import pandas as pd

    master = master_df[REQUIRED_COLUMNS].copy()
    master["date"] = pd.to_datetime(master["date"])

    batch = batch_df[REQUIRED_COLUMNS].copy()
    batch["date"] = pd.to_datetime(batch["date"])

    merged = pd.concat([master, batch], ignore_index=True)
    before = len(merged)
    merged.drop_duplicates(subset=["date", "area"], keep="last", inplace=True)
    duplicates_removed = before - len(merged)

    merged = merged.sort_values(["area", "date"]).reset_index(drop=True)
    os.makedirs(os.path.dirname(save_path), exist_ok=True)
    merged.to_csv(save_path, index=False)
    return merged, duplicates_removed


def print_summary(
    all_dates: List[datetime.date],
    downloaded: List[str],
    reused: List[str],
    unavailable: List[Tuple[str, str]],
    rows_per_date: Dict[str, int],
    merged_df=None,
    duplicates_removed: int = 0,
    unmapped_cities: List[str] | None = None,
    features_path: str | None = None,
) -> None:
    print("\n" + "=" * 60)
    print("AQI BACKFILL SUMMARY REPORT")
    print("=" * 60)
    print(f"Requested Range : {all_dates[0].isoformat()} to {all_dates[-1].isoformat()} ({len(all_dates)} days)")
    print(f"Downloaded      : {len(downloaded)} PDF(s)")
    print(f"Reused Existing : {len(reused)} PDF(s)")
    print(f"Unavailable     : {len(unavailable)} day(s)")

    if unavailable:
        print("\nUnavailable / Skipped Dates:")
        for date_str, reason in unavailable:
            print(f"  - {date_str}: {reason}")

    if rows_per_date:
        print("\nExtracted Rows Per Date:")
        for date_str in sorted(rows_per_date.keys()):
            print(f"  - {date_str}: {rows_per_date[date_str]} cities")

    if merged_df is not None:
        dup_check = int(merged_df.duplicated(subset=["date", "area"]).sum())
        recovered_dates = set(
            merged_df["date"].dt.strftime("%Y-%m-%d").unique()
        )
        missing_in_master = [
            d.isoformat() for d in all_dates if d.isoformat() not in recovered_dates
        ]

        print("\nMaster Dataset Verification:")
        print(f"  - Shape              : {merged_df.shape}")
        print(f"  - Date Range         : {merged_df['date'].min().date()} to {merged_df['date'].max().date()}")
        print(f"  - Unique Cities      : {merged_df['area'].nunique()}")
        print(f"  - Duplicates Removed : {duplicates_removed}")
        print(f"  - Remaining Dupes    : {dup_check}")
        print(f"  - Missing in Range   : {missing_in_master if missing_in_master else 'None'}")

    if unmapped_cities:
        print(f"\nCities Missing State Mapping ({len(unmapped_cities)}):")
        print("  " + ", ".join(unmapped_cities))
    elif merged_df is not None:
        print("\nCities Missing State Mapping: None")

    if features_path and os.path.exists(features_path):
        import pandas as pd

        feat_df = pd.read_csv(features_path, usecols=["date", "area"])
        feat_dates = pd.to_datetime(feat_df["date"])
        print("\nEngineered Features Verification:")
        print(f"  - File       : {features_path}")
        print(f"  - Rows       : {len(feat_df)}")
        print(f"  - Date Range : {feat_dates.min().date()} to {feat_dates.max().date()}")
        print(f"  - Cities     : {feat_df['area'].nunique()}")
    print("=" * 60)


def parse_args() -> argparse.Namespace:
    today_ist = datetime.datetime.now(IST).date()
    parser = argparse.ArgumentParser(
        description="Backfill missing CPCB daily AQI bulletins into master and feature CSVs."
    )
    parser.add_argument(
        "--start-date",
        type=parse_iso_date,
        default=datetime.date(2026, 12, 2),
        help="Start date in YYYY-MM-DD format (default: 2026-12-02).",
    )
    parser.add_argument(
        "--end-date",
        type=parse_iso_date,
        default=today_ist,
        help="End date in YYYY-MM-DD format (default: today IST).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="Seconds to sleep between HTTP requests (default: 1.0).",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Re-download PDFs even if valid files already exist locally.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print target dates and URLs without downloading or modifying files.",
    )
    parser.add_argument(
        "--download-only",
        action="store_true",
        help="Only download PDFs into pipelines/bulletins/ without touching data CSVs.",
    )
    parser.add_argument(
        "--skip-features",
        action="store_true",
        help="Skip running feature_engineering.py after updating master CSV.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    if args.start_date > args.end_date:
        raise SystemExit(
            f"ERROR: --start-date ({args.start_date}) must be <= --end-date ({args.end_date})."
        )

    all_dates = iter_dates(args.start_date, args.end_date)

    if args.dry_run:
        print(f"DRY RUN: {len(all_dates)} day(s) from {args.start_date} to {args.end_date}")
        for d in all_dates:
            print(f"  {d.isoformat()} -> {build_bulletin_url(d)}")
        return

    os.makedirs(BULLETINS_DIR, exist_ok=True)

    downloaded: List[str] = []
    reused: List[str] = []
    unavailable: List[Tuple[str, str]] = []
    available_pdfs: List[Tuple[datetime.date, str]] = []

    print(f"Starting CPCB bulletin backfill: {args.start_date} to {args.end_date} ({len(all_dates)} days)")
    for idx, target_date in enumerate(all_dates):
        pdf_path = get_bulletin_path(target_date)
        date_str = target_date.isoformat()

        if not args.overwrite and is_valid_pdf_file(pdf_path):
            print(f"[{idx + 1}/{len(all_dates)}] {date_str}: reusing existing valid PDF")
            reused.append(date_str)
            available_pdfs.append((target_date, pdf_path))
            continue

        print(f"[{idx + 1}/{len(all_dates)}] {date_str}: fetching bulletin...")
        ok, info = download_with_retry(target_date, pdf_path)
        if ok:
            print(f"  OK -> {info}")
            downloaded.append(date_str)
            available_pdfs.append((target_date, pdf_path))
        else:
            print(f"  SKIPPED -> {info}")
            unavailable.append((date_str, info))

        if idx < len(all_dates) - 1 and args.delay > 0:
            time.sleep(args.delay)

    if args.download_only:
        print_summary(all_dates, downloaded, reused, unavailable, rows_per_date={})
        return

    if not available_pdfs:
        raise SystemExit(
            "ERROR: No valid CPCB bulletin PDFs were available in the requested range."
        )

    master_updated_path = os.path.join(DATA_DIR, "aqi_master_updated.csv")
    master_base_path = os.path.join(DATA_DIR, "aqi_final_merged_291cities.csv")

    if not os.path.exists(master_updated_path) and not os.path.exists(master_base_path):
        raise SystemExit(
            f"ERROR: Master dataset not found in '{DATA_DIR}'. "
            "Run this script inside the repository containing data/aqi_master_updated.csv "
            "(or pass --download-only to just fetch PDFs)."
        )

    import pandas as pd

    print("\nExtracting rows from bulletin PDFs...")
    all_rows: List[Dict] = []
    rows_per_date: Dict[str, int] = {}
    for target_date, pdf_path in available_pdfs:
        date_str = target_date.isoformat()
        extracted = extract_pdf_rows(pdf_path)
        rows_per_date[date_str] = len(extracted)
        all_rows.extend(extracted)
        print(f"  {date_str}: extracted {len(extracted)} rows")

    if not all_rows:
        raise SystemExit("ERROR: Zero rows extracted from the downloaded bulletin PDFs.")

    master_source_path = master_updated_path if os.path.exists(master_updated_path) else master_base_path
    state_ref_path = master_base_path if os.path.exists(master_base_path) else master_updated_path

    master_df = pd.read_csv(master_source_path)
    state_ref_df = pd.read_csv(state_ref_path)

    print(f"\nLoaded master dataset from {master_source_path} ({master_df.shape})")
    batch_df = clean_and_map_batch(all_rows, state_ref_df)
    unmapped_cities = sorted(
        batch_df.loc[batch_df["state"].isna(), "area"].dropna().unique().tolist()
    )

    merged_df, duplicates_removed = merge_into_master(
        master_df, batch_df, master_updated_path
    )
    print(f"Saved updated master dataset to {master_updated_path} ({merged_df.shape})")

    features_path = os.path.join(DATA_DIR, "aqi_features.csv")
    if not args.skip_features:
        print("\nRebuilding engineered features once via feature_engineering.py...")
        subprocess.run(
            [sys.executable, "feature_engineering.py"],
            cwd=PIPELINES_DIR,
            check=True,
        )
    else:
        print("\nSkipped feature_engineering.py (--skip-features).")

    print_summary(
        all_dates=all_dates,
        downloaded=downloaded,
        reused=reused,
        unavailable=unavailable,
        rows_per_date=rows_per_date,
        merged_df=merged_df,
        duplicates_removed=duplicates_removed,
        unmapped_cities=unmapped_cities,
        features_path=features_path if not args.skip_features else None,
    )


if __name__ == "__main__":
    main()
