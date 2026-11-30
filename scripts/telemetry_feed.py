"""Stand-in for a machine gateway: posts GPS samples to a running Fleet Copilot.

    python scripts/telemetry_feed.py --tractor T2              # drive, stall, drive again
    python scripts/telemetry_feed.py --tractor T2 --mode silence   # drive, then go quiet (link loss)

The dashboard should show the fault coming from Machine Telemetry, the agents re-planning,
and (after the machine moves again) the tractor back in service. Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import time
import urllib.request


def post(url: str, sample: dict, token: str | None):
    req = urllib.request.Request(url, data=json.dumps(sample).encode(), method="POST",
                                 headers={"content-type": "application/json", **({"X-Fleet-Token": token} if token else {})})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read() or b"{}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000/api/telemetry")
    ap.add_argument("--tractor", default="T2")
    ap.add_argument("--mode", choices=["stall", "silence"], default="stall")
    ap.add_argument("--drive", type=float, default=6.0, help="seconds of normal driving before the fault")
    ap.add_argument("--fault", type=float, default=8.0, help="seconds the fault lasts")
    ap.add_argument("--after", type=float, default=6.0, help="seconds of driving after the fault")
    ap.add_argument("--hz", type=float, default=5.0)
    ap.add_argument("--lat", type=float, default=33.0700)
    ap.add_argument("--lon", type=float, default=-111.9800)
    ap.add_argument("--token", default=os.getenv("FLEET_TELEMETRY_TOKEN"))
    a = ap.parse_args()

    lat, lon, heading, t0 = a.lat, a.lon, 90.0, time.time()
    phases = [("driving", a.drive, 7.5), (a.mode, a.fault, 0.0), ("driving again", a.after, 7.0)]
    for name, secs, speed in phases:
        print(f"{name} for {secs:.0f}s")
        end = time.time() + secs
        while time.time() < end:
            if name != "silence":
                step = speed / 3.6 / a.hz  # metres this tick
                lon += step * math.sin(math.radians(heading)) / (111320 * math.cos(math.radians(lat)))
                lat += step * math.cos(math.radians(heading)) / 110540
                r = post(a.url, {"tractor": a.tractor, "speed": speed, "lat": round(lat, 7), "lon": round(lon, 7),
                                 "heading": heading, "status": "auto", "ts": round(time.time() - t0, 2)}, a.token)
                if r.get("errors"):
                    print("  server:", r["errors"])
            time.sleep(1 / a.hz)
    print("done")


if __name__ == "__main__":
    main()
