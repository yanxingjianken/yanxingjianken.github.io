"""Vernier (Ai2) 100-m station forecasts for the WxChallenge city, published to the Hugging Face dataset.

Vernier (Allen Institute for AI; arXiv 2611.39922, github.com/allenai/Vernier, weights huggingface.co/allenai/vernier)
is a transformer that corrects the 3-km HRRR forecast to a 100-m grid. It was trained on hourly station observations
(MADIS, ISD) and forecasts 2-m temperature, 2-m dew point and 10-m wind (no precipitation, no gusts), hourly, over
the HRRR domain (CONUS and adjacent Canada and Mexico).

For each new 06/12/18 UTC HRRR cycle this script
  1. picks the WxChallenge station (current period of assets/data/wxchallenge_schedule.json, else the next one if it
     starts within 7 days, else the schedule's fallback), and stops if it lies outside the HRRR domain (e.g. Alaska);
  2. cuts the terrain and OlmoEarth embedding layers around the station out of the public data release
     (fetch_static.py, about 60 MB of HTTP range reads instead of the 394 GB release);
  3. runs Searchlight on a 14.4-km square (one training tile) centred on the station for every hour of the
     WxChallenge day that follows the next 00 UTC deadline (06-06 UTC, 25 valid times):
     Vernier-Det (one field) and Vernier-Prob (the paper's operational pair of checkpoints, 16 + 16 members);
  4. keeps the 100-m pixel nearest the station, and publishes one JSON file per run to
     vernier/stations/<ICAO>/<RUN>.json plus vernier/index.json (last KEEP_RUNS runs per station).

Licence: Vernier code and weights are released under the OlmoEarth Artifact License (Ai2). Ai2 calls Vernier "a
research model, not an operational forecast product"; the page says so next to the forecasts.

Usage (GitHub Actions: .github/workflows/vernier_forecast.yml):
    python run_vernier.py --plan                  # decide station and cycle; writes todo/station/run to $GITHUB_OUTPUT
    HF_TOKEN=... python run_vernier.py --models /models
Local test (nothing uploaded):
    python run_vernier.py --models ~/models --station KCLE --run 2026120718 --dry-run --out /tmp/vernier_test
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..", "..")
SCHEDULE_JSON = os.path.join(ROOT, "assets", "data", "wxchallenge_schedule.json")
STATIONS_JSON = os.path.join(ROOT, "assets", "data", "asos_stations.json")
HRRR_S3 = "https://noaa-hrrr-bdp-pds.s3.amazonaws.com"
LCC = "+proj=lcc +lat_0=38.5 +lon_0=-97.5 +lat_1=38.5 +lat_2=38.5 +x_0=0 +y_0=0 +R=6371229 +units=m +no_defs"
HRRR_HALF_X, HRRR_HALF_Y = 1799 * 3000 / 2, 1059 * 3000 / 2     # HRRR CONUS grid, centred on the LCC origin
CYCLES = (6, 12, 18)          # the 00 UTC cycle cannot reach the end of the next WxChallenge day (lead 54 > 48)
DET = "vernier-det-ops-tau35"
PROB = ("vernier-prob-hrrr-ops-tau35", "vernier-prob-global-ops-tau35")
MEMBERS = int(os.environ.get("VERNIER_MEMBERS", "32"))
HALF_REGION_M = 7000.0        # the region; Searchlight runs on the smallest 8-px-aligned square holding it (144 px)
KEEP_RUNS = 12
VERNIER_COMMIT = "c1999f553ffc108ba8e8a21c04b562eacf1e01a8"
LICENSE_URL = "https://github.com/allenai/Vernier/blob/main/LICENSE"


def log(msg):
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


def K2F(k):
    return (np.asarray(k, float) - 273.15) * 1.8 + 32.0


def kt(x):
    return np.asarray(x, float) * 1.94384


def r1(a):
    return [None if not np.isfinite(v) else round(float(v), 1) for v in np.ravel(a)]


# ----------------------------------------------------------------------------- station and cycle
def load_station(icao):
    for s in json.load(open(STATIONS_JSON))["stations"]:
        if s["icao"] == icao:
            return s
    raise SystemExit(f"{icao} is not in {STATIONS_JSON}")


def competition_station(today=None):
    """Same rule as competitionStation() on the page."""
    sch = json.load(open(SCHEDULE_JSON))
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cur = nxt = None
    for p in sch.get("periods", []):
        if p["start"] <= today < p["end"]:
            cur = p
        if nxt is None and p["start"] > today:
            nxt = p
    if cur and cur.get("station"):
        return cur["station"]
    if nxt and nxt.get("station") and (datetime.fromisoformat(nxt["start"]) - datetime.fromisoformat(today)).days <= 7:
        return nxt["station"]
    return sch.get("fallback_station") or "KBOS"


def lcc_xy(lat, lon):
    from pyproj import Transformer
    return Transformer.from_crs("EPSG:4326", LCC, always_xy=True).transform(lon, lat)


def in_hrrr(st, margin=60e3):
    x, y = lcc_xy(st["lat"], st["lon"])
    return abs(x) < HRRR_HALF_X - margin and abs(y) < HRRR_HALF_Y - margin


def day_leads(init):
    """Lead hours of the WxChallenge day (06-06 UTC) that follows the first 00 UTC deadline after `init`."""
    deadline = (init + timedelta(days=1)).replace(hour=0)
    start = deadline + timedelta(hours=6)
    l0 = int((start - init).total_seconds() // 3600)
    return list(range(l0, l0 + 25)), start


def hrrr_ready(init, lead):
    url = f"{HRRR_S3}/hrrr.{init:%Y%m%d}/conus/hrrr.t{init:%H}z.wrfsfcf{lead:02d}.grib2.idx"
    try:
        return requests.head(url, timeout=30).status_code == 200
    except requests.RequestException:
        return False


def newest_cycle(now=None):
    now = now or datetime.now(timezone.utc)
    t = now.replace(minute=0, second=0, microsecond=0)
    for k in range(0, 36):
        init = t - timedelta(hours=k)
        if init.hour in CYCLES:
            leads, _ = day_leads(init)
            if hrrr_ready(init, leads[-1]):
                return init
    return None


def hf_index(repo):
    try:
        r = requests.get(f"https://huggingface.co/datasets/{repo}/resolve/main/vernier/index.json",
                         headers={"Cache-Control": "no-cache"}, timeout=60)
        if r.status_code == 200:
            return r.json()
    except requests.RequestException:
        pass
    return None


# ----------------------------------------------------------------------------- forecast
def region_geojson(st, path):
    from pyproj import Transformer
    x, y = lcc_xy(st["lat"], st["lon"])
    inv = Transformer.from_crs(LCC, "EPSG:4326", always_xy=True)
    h = HALF_REGION_M
    ring = [list(inv.transform(x + dx, y + dy)) for dx, dy in ((-h, -h), (h, -h), (h, h), (-h, h), (-h, -h))]
    json.dump({"type": "Feature", "properties": {"name": st["icao"]},
               "geometry": {"type": "Polygon", "coordinates": [ring]}}, open(path, "w"))


def searchlight(ckpts, args, extra, out):
    cmd = [sys.executable, "-m", "vernier.searchlight", *ckpts, "--data", args._static, "--region", args._region,
           "--init", args._init.strftime("%Y-%m-%dT%H"), "--leads", f"{args._leads[0]}:{args._leads[-1]}",
           "--out", out, "--hrrr-cache", args._hrrr_cache, "--device", "cpu", *extra]
    log("run: " + " ".join(os.path.basename(c) if c.endswith(("-tau35", ".pt")) else c for c in cmd[1:]))
    t0 = time.time()
    p = subprocess.run(cmd, text=True, capture_output=True)
    for line in (p.stdout + p.stderr).splitlines():
        if line.startswith(("[static]", "[searchlight]", "[hrrr]", "[done]", "[20")) or "rror" in line:
            print("   " + line[:300], flush=True)
    if p.returncode:
        print(p.stdout[-4000:], p.stderr[-4000:], sep="\n")
        raise SystemExit(f"searchlight failed ({p.returncode})")
    return time.time() - t0


def station_pixel(ds, st):
    x0, y0 = lcc_xy(st["lat"], st["lon"])
    j = int(np.abs(ds["x"].values - x0).argmin())
    i = int(np.abs(ds["y"].values - y0).argmin())
    return i, j, float(math.hypot(ds["x"].values[j] - x0, ds["y"].values[i] - y0))


def build(args, st, det_dir, prob_dir, timing):
    import glob
    import xarray as xr

    det = xr.open_zarr(os.path.join(det_dir, "fields.zarr"))
    prob = xr.open_zarr(os.path.join(prob_dir, "fields.zarr"))
    i, j, dist = station_pixel(prob, st)
    leads = [int(v) for v in prob["lead"].values]
    times = [datetime.fromtimestamp(int(t) / 1e9, timezone.utc) for t in prob["valid_time"].values[0].astype("int64")]

    def at(ds, var, member=True):
        a = ds[var].isel(init=0, y=i, x=j).values          # (lead, member) or (lead,)
        return a

    conv = {"t2m": K2F, "td": K2F, "wind_speed": kt}
    key = {"t2m": "t", "td": "td", "wind_speed": "ws"}
    det_s = {key[v]: conv[v](at(det, v)[:, 0]) for v in conv}
    mem = {key[v]: conv[v](at(prob, v)).T for v in conv}       # (member, lead)
    # HRRR interpolated to the 100-m grid, from the npz files of the deterministic run
    hr = {k: [] for k in key.values()}
    for lead in leads:
        f = glob.glob(os.path.join(det_dir, f"*_L{lead:03d}", "fields.npz")) or \
            glob.glob(os.path.join(det_dir, f"*_L{lead}", "fields.npz"))
        d = np.load(f[0], allow_pickle=True)
        names = [str(n) for n in d["variables"]]
        xs, ys = d["x"], d["y"]
        jj, ii = int(np.abs(xs - prob["x"].values[j]).argmin()), int(np.abs(ys - prob["y"].values[i]).argmin())
        bg = d["background"]
        for v in conv:
            hr[key[v]].append(float(conv[v](bg[names.index(v), ii, jj])) if v in names[:bg.shape[0]] else np.nan)

    # forecast-day summary: start and end hours included, as on the page (Table 2)
    tmax = mem["t"].max(1)
    tmin = mem["t"].min(1)
    wmax = mem["ws"].max(1)

    def dist5(a):
        return {"mean": round(float(np.mean(a)), 1), "p10": round(float(np.percentile(a, 10)), 1),
                "p50": round(float(np.percentile(a, 50)), 1), "p90": round(float(np.percentile(a, 90)), 1),
                "min": round(float(np.min(a)), 1), "max": round(float(np.max(a)), 1)}

    hrrr_arr = {k: np.asarray(v, float) for k, v in hr.items()}
    out = {
        "model": "Vernier", "station": st["icao"], "name": st["name"], "lat": st["lat"], "lon": st["lon"],
        "pixel": {"x": float(prob["x"].values[j]), "y": float(prob["y"].values[i]), "dist_m": round(dist)},
        "run": args._init.strftime("%Y%m%d%H"), "init": args._init.strftime("%Y-%m-%dT%H:00Z"), "leads": leads,
        "times": [t.strftime("%Y-%m-%dT%H:00Z") for t in times],
        "day": {"start": args._day.strftime("%Y-%m-%dT%H:00Z"),
                "end": (args._day + timedelta(days=1)).strftime("%Y-%m-%dT%H:00Z"),
                "ens": {"tmax": dist5(tmax), "tmin": dist5(tmin), "wmax": dist5(wmax)},
                "ens_members": {"tmax": r1(tmax), "tmin": r1(tmin), "wmax": r1(wmax)},
                "det": {"tmax": round(float(det_s["t"].max()), 1), "tmin": round(float(det_s["t"].min()), 1),
                        "wmax": round(float(det_s["ws"].max()), 1)},
                "hrrr": {"tmax": round(float(np.nanmax(hrrr_arr["t"])), 1), "tmin": round(float(np.nanmin(hrrr_arr["t"])), 1),
                         "wmax": round(float(np.nanmax(hrrr_arr["ws"])), 1)}},
        "units": {"t": "degF", "td": "degF", "ws": "kt"},
        "det": {k: r1(v) for k, v in det_s.items()},
        "hrrr": {k: r1(v) for k, v in hrrr_arr.items()},
        "ens": {k: {"mean": r1(v.mean(0)), "p10": r1(np.percentile(v, 10, axis=0)), "p50": r1(np.percentile(v, 50, axis=0)),
                    "p90": r1(np.percentile(v, 90, axis=0))} for k, v in mem.items()},
        "members": {k: [r1(row) for row in v] for k, v in mem.items()},
        "n_members": int(mem["t"].shape[0]),
        "checkpoints": {"det": DET, "prob": list(PROB)},
        "vernier_commit": VERNIER_COMMIT,
        "embedding_year": sorted({int(v) for v in (prob.attrs.get("embedding_year") or {}).values()}),
        "static_absent_chunks": args._static_info.get("absent_chunks", []),
        "runtime_s": {k: round(v) for k, v in timing.items()},
        "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=os.environ.get("HF_DATASET", "yanxingjianken/nh-forecast-6hourly"))
    ap.add_argument("--station", default=os.environ.get("VERNIER_STATION") or None)
    ap.add_argument("--run", default=os.environ.get("VERNIER_RUN") or None, help="force HRRR cycle YYYYMMDDHH")
    ap.add_argument("--models", default=os.path.expanduser("~/vernier_models"))
    ap.add_argument("--plan", action="store_true", help="only decide station and cycle (for the workflow)")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out")
    ap.add_argument("--max-leads", type=int, help="testing: forecast only the first N hours of the day")
    args = ap.parse_args()

    icao = (args.station or competition_station()).upper()
    st = load_station(icao)
    index = hf_index(args.repo)

    def say(todo, why, init=None):
        log(f"vernier: {why}")
        gh = os.environ.get("GITHUB_OUTPUT")
        if gh:
            with open(gh, "a") as f:
                f.write(f"todo={'true' if todo else 'false'}\nstation={icao}\nrun={init:%Y%m%d%H}\n" if init else
                        f"todo={'true' if todo else 'false'}\nstation={icao}\nrun=\n")
        return todo

    if not in_hrrr(st):
        say(False, f"{icao} ({st['name']}, {st['state']}) is outside the HRRR CONUS domain; Vernier does not cover it")
        return
    if args.run:
        init = datetime.strptime(args.run, "%Y%m%d%H").replace(tzinfo=timezone.utc)
        if init.hour not in CYCLES:
            raise SystemExit(f"cycle {init:%H} UTC is not used (only {CYCLES})")
    else:
        init = newest_cycle()
        if init is None:
            say(False, "no complete 06/12/18 UTC HRRR cycle found in the last 36 h")
            return
    rid = init.strftime("%Y%m%d%H")
    have = ((index or {}).get("stations", {}).get(icao, {}) or {}).get("runs", [])
    if not args.force and rid in have:
        say(False, f"{icao} {rid} already published")
        return
    if not args.force and have and have[0] > rid:
        say(False, f"{icao} {rid} is older than the published {have[0]}")
        return
    if args.plan:
        say(True, f"{icao} {rid}: to do", init)
        return

    args._init = init
    args._leads, args._day = day_leads(init)
    if args.max_leads:
        args._leads = args._leads[:args.max_leads]
    tmp = args.out if args.out else tempfile.mkdtemp(prefix="vernier_")
    os.makedirs(tmp, exist_ok=True)
    try:
        timing = {}
        t0 = time.time()
        sys.path.insert(0, HERE)
        from fetch_static import fetch
        args._static = os.path.join(tmp, "static_store")
        args._static_info = fetch(st["lat"], st["lon"], args._static, half_km=40.0, cache=os.path.join(tmp, "lists"))
        timing["static"] = time.time() - t0
        args._region = os.path.join(tmp, "region.geojson")
        region_geojson(st, args._region)
        args._hrrr_cache = os.path.join(tmp, "hrrr_cache")
        det_dir, prob_dir = os.path.join(tmp, "det"), os.path.join(tmp, "prob")
        for d in (det_dir, prob_dir):
            shutil.rmtree(d, ignore_errors=True)
        log(f"vernier: {icao} HRRR {rid}, leads {args._leads[0]}-{args._leads[-1]} (day {args._day:%Y-%m-%d %HZ}), {MEMBERS} members")
        timing["det"] = searchlight([os.path.join(args.models, DET)], args, ["--save-npz"], det_dir)
        timing["prob"] = searchlight([os.path.join(args.models, p) for p in PROB], args,
                                     ["--members", str(MEMBERS), "--member-batch", "8"], prob_dir)
        res = build(args, st, det_dir, prob_dir, timing)

        pub = os.path.join(tmp, "publish")
        os.makedirs(os.path.join(pub, "vernier", "stations", icao), exist_ok=True)
        path = f"vernier/stations/{icao}/{rid}.json"
        with open(os.path.join(pub, path), "w") as f:
            json.dump(res, f, separators=(",", ":"))
        runs = sorted({rid, *have}, reverse=True)
        keep, drop = runs[:KEEP_RUNS], runs[KEEP_RUNS:]
        idx = index or {}
        stations = dict(idx.get("stations", {}))
        stations[icao] = {"name": st["name"], "state": st["state"], "lat": st["lat"], "lon": st["lon"], "runs": keep}
        idx = {"label": "Vernier", "model": "Vernier (Ai2): HRRR corrected to 100 m, trained on station observations",
               "paper": "https://arxiv.org/abs/2611.39922", "code": "https://github.com/allenai/Vernier",
               "weights": "https://huggingface.co/allenai/vernier", "license": "OlmoEarth Artifact License",
               "license_url": LICENSE_URL, "path": "vernier/stations/{station}/{run}.json",
               "latest": {"station": icao, "run": rid}, "stations": stations, "members": MEMBERS,
               "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        with open(os.path.join(pub, "vernier", "index.json"), "w") as f:
            json.dump(idx, f, separators=(",", ":"), indent=None)
        d = res["day"]
        log(f"vernier: day {d['start'][:13]}: max {d['ens']['tmax']['p50']} F (det {d['det']['tmax']}, HRRR {d['hrrr']['tmax']}), "
            f"min {d['ens']['tmin']['p50']} F (det {d['det']['tmin']}, HRRR {d['hrrr']['tmin']}), "
            f"wind {d['ens']['wmax']['p50']} kt (det {d['det']['wmax']}, HRRR {d['hrrr']['wmax']}); "
            f"timing {res['runtime_s']}")
        if args.dry_run:
            log(f"vernier: dry run, files in {pub}")
            return
        from huggingface_hub import CommitOperationAdd, CommitOperationDelete, HfApi
        api = HfApi(token=os.environ["HF_TOKEN"])
        ops = [CommitOperationAdd(path_in_repo=os.path.relpath(os.path.join(dp, f), pub).replace(os.sep, "/"),
                                  path_or_fileobj=os.path.join(dp, f)) for dp, _, fs in os.walk(pub) for f in fs]
        existing = set(api.list_repo_files(args.repo, repo_type="dataset"))
        ops += [CommitOperationDelete(path_in_repo=f"vernier/stations/{icao}/{r}.json") for r in drop
                if f"vernier/stations/{icao}/{r}.json" in existing]
        api.create_commit(repo_id=args.repo, repo_type="dataset", operations=ops,
                          commit_message=f"Vernier {icao} {rid} ({MEMBERS} members + det)")
        log(f"vernier: published {path}")
    finally:
        if not args.out:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
