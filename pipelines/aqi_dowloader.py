import base64
import datetime
import os
import urllib.parse
import requests

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BULLETINS_DIR = os.path.join(SCRIPT_DIR, "bulletins")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/pdf,*/*",
}

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def build_bulletin_url(target_date: datetime.date) -> str:
    """Build CPCB's new base64-encoded public-files URL for a given date."""
    date_suffix = target_date.strftime("%Y%m%d")
    relative_path = f"daily_aqi_bulletin/AQI_Bulletin_{date_suffix}.pdf"
    encoded_path = base64.b64encode(relative_path.encode("utf-8")).decode("ascii")
    quoted_code = urllib.parse.quote(encoded_path, safe="")
    return f"https://cpcb.gov.in/backend/api/public-files?code={quoted_code}"


def get_bulletin_path(target_date: datetime.date) -> str:
    """Return the canonical bulletin PDF path for a given date."""
    return os.path.join(BULLETINS_DIR, f"CPCB_AQI_Bulletin_{target_date.strftime('%Y-%m-%d')}.pdf")


def is_valid_pdf_bytes(data: bytes, content_type: str = "") -> bool:
    return (
        len(data) > 10000
        and ("pdf" in content_type.lower() or data.startswith(b"%PDF-"))
    )


def is_valid_pdf(response: requests.Response) -> bool:
    content_type = response.headers.get("Content-Type", "")
    return response.status_code == 200 and is_valid_pdf_bytes(response.content, content_type)


def is_valid_pdf_file(path: str) -> bool:
    if not os.path.exists(path) or os.path.getsize(path) <= 10000:
        return False
    with open(path, "rb") as f:
        return f.read(5) == b"%PDF-"


def download_bulletin(target_date: datetime.date, out_path: str, timeout: int = 30) -> bool:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    url = build_bulletin_url(target_date)
    print(f"Targeting URL for {target_date.isoformat()}: {url}")
    response = requests.get(url, headers=HEADERS, timeout=timeout)

    if is_valid_pdf(response):
        with open(out_path, "wb") as f:
            f.write(response.content)
        print(f"Success! Saved valid PDF ({len(response.content)} bytes) to {out_path}")
        return True

    print(
        f"Bulletin unavailable for {target_date.isoformat()} "
        f"(Status: {response.status_code}, Content-Type: {response.headers.get('Content-Type')}, "
        f"Bytes: {len(response.content)})."
    )
    return False


def main() -> None:
    os.makedirs(BULLETINS_DIR, exist_ok=True)

    # Use IST date since CPCB publishes daily bulletins in India around 4:00 PM IST
    today = datetime.datetime.now(IST).date()
    today_path = get_bulletin_path(today)

    if not download_bulletin(today, today_path):
        yesterday = today - datetime.timedelta(days=1)
        # Save under yesterday's ACTUAL date so pdf_extractor.py never stamps wrong dates
        yesterday_path = get_bulletin_path(yesterday)
        print(f"Trying fallback to yesterday's bulletin ({yesterday.isoformat()})...")
        if not download_bulletin(yesterday, yesterday_path):
            raise RuntimeError(
                f"Both today's ({today.isoformat()}) and yesterday's "
                f"({yesterday.isoformat()}) CPCB bulletin downloads failed."
            )


if __name__ == "__main__":
    main()