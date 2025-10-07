#!/usr/bin/env python3
"""
netdata_scraper.py - Continuously pull metrics from a remote Netdata agent
and save them locally as CSV files, with headers.
"""

import csv, time, requests, datetime, os

PI_HOST = "192.168.1.13:19999"
CHARTS = ["system.cpu", "system.ram", "system.load"]  # add more if needed
INTERVAL = 2   # seconds between pulls

def fetch_with_header(chart):
    """Fetch one row of data with a header line from Netdata (using help=yes)."""
    url = f"http://{PI_HOST}/api/v1/data?chart={chart}&format=csv&points=1&after=-{INTERVAL}&help=yes"
    r = requests.get(url, timeout=5)
    r.raise_for_status()
    lines = r.text.strip().splitlines()
    header, row = lines[0], lines[-1]
    return header.split(","), row.split(",")

def fetch_row(chart):
    """Fetch just the last row of data (no header)."""
    url = f"http://{PI_HOST}/api/v1/data?chart={chart}&format=csv&points=1&after=-{INTERVAL}"
    r = requests.get(url, timeout=5)
    r.raise_for_status()
    return r.text.strip().splitlines()[-1].split(",")

def main():
    print("Collecting data...")
    files = {}
    writers = {}

    for chart in CHARTS:
        filename = f"{chart.replace('.', '_')}.csv"
        file_exists = os.path.exists(filename)

        f = open(filename, "a", newline="")
        writer = csv.writer(f)

        # Only write header if the file is new/empty
        if not file_exists or os.path.getsize(filename) == 0:
            try:
                header, row = fetch_with_header(chart)
                writer.writerow(["timestamp"] + header)
                # write first row immediately so file isn't just a header
                ts = datetime.datetime.now(datetime.UTC).isoformat()
                writer.writerow([ts] + row)
            except Exception as e:
                print(f"[warn] {chart}: could not fetch header ({e})")

        files[chart] = f
        writers[chart] = writer

    try:
        while True:
            ts = datetime.datetime.now(datetime.UTC).isoformat()
            for chart in CHARTS:
                try:
                    row = fetch_row(chart)
                    writers[chart].writerow([ts] + row)
                except Exception as e:
                    print(f"[warn] {chart}: {e}")
            time.sleep(INTERVAL)
    except KeyboardInterrupt:
        print("Stopping…")
    finally:
        for f in files.values():
            f.close()

if __name__ == "__main__":
    main()
