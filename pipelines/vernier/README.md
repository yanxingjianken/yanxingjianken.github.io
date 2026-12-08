# Vernier station forecasts

`run_vernier.py` runs on GitHub Actions (`.github/workflows/vernier_forecast.yml`, checked hourly). After each
06, 12 and 18 UTC HRRR cycle it runs Ai2's [Vernier](https://github.com/allenai/Vernier)
([paper](https://arxiv.org/abs/2611.39922), [weights](https://huggingface.co/allenai/vernier)) for the WxChallenge
city. It covers every hour of the forecast day that follows the next 00 UTC deadline (06 to 06 UTC, 25 valid times),
which is HRRR lead hours 24 to 48 for the 06 UTC cycle, 18 to 42 for 12 UTC and 12 to 36 for 18 UTC. The 00 UTC
cycle is not used because it cannot reach the end of that day (lead 54 > 48).

Vernier corrects HRRR to a 100-m grid with a transformer trained on hourly station observations. It forecasts 2-m
temperature, 2-m dew point and 10-m wind only, with no precipitation or gusts, and only inside the HRRR domain
(the contiguous US). When the city is outside that domain, for example Yakutat, Alaska, the job does nothing.

Each run:

1. `fetch_static.py` cuts the terrain and OlmoEarth embedding layers around the station (±40 km, about 60 MB) out of
   Ai2's data release on Hugging Face. It uses HTTP range requests into the release's tar files, at offsets computed
   from its `MANIFEST.tsv` and `PACKS.tsv`, and checks every chunk against the manifest's sha256. This avoids
   downloading the release's 394 GB of static layers.
2. `python -m vernier.searchlight` runs on a 14.4 km square (one training tile, 144 × 144 px) centred on the station.
   It runs Vernier-Det, then Vernier-Prob with 32 members, 16 from each of the paper's two operational checkpoints
   (`vernier-prob-hrrr-ops-tau35`, `vernier-prob-global-ops-tau35`). HRRR comes from NOAA's AWS archive
   (about 12 MB per hour).
3. The 100-m pixel nearest the station is kept: hourly series of the ensemble mean, 10th, 50th and 90th
   percentiles, every member, Vernier-Det, and HRRR interpolated to that pixel. The day's maximum and minimum
   temperature and peak wind are also kept, member by member, since a member keeps its random draw for the whole
   day (`noise_key=init`).

Published to the Hugging Face dataset `yanxingjianken/nh-forecast-6hourly`:

    vernier/index.json                         stations, their last 12 runs, licence and source links
    vernier/stations/<ICAO>/<YYYYMMDDHH>.json  one run (about 20 kB)

Cost on a standard `ubuntu-latest` runner (4 vCPU, 16 GB), CPU only:

| Step | Time | Peak memory |
|---|---|---|
| Vernier-Det | about 5 s per hour | 3.6 GB |
| Vernier-Prob | about 2 min per hour | 7.1 GB |
| Whole run | about 1 h | |

These are from a 4-core WSL test. Set the repository variable or env `VERNIER_MEMBERS` lower to make it faster.

**Licence.** The Vernier code and weights are under the
[OlmoEarth Artifact License](https://github.com/allenai/Vernier/blob/main/LICENSE). It allows free use except for
military or surveillance and extractive-industry purposes, and requires credit to Ai2 with a link to the licence.
Ai2 calls Vernier "a research model, not an operational forecast product". The page credits Ai2, links the licence
and says this next to the forecasts.

**Secret:** `HF_TOKEN`, the same one the WeatherNext 3 job uses.

Local test, with nothing uploaded. Linux, Python 3.12, `pip install -r requirements.txt`, Vernier installed
editable from a clone at `VERNIER_COMMIT` (`pip install -e "Vernier[hrrr]"`; a non-editable install leaves out
`vernier/data/hrrr_grid.yaml` and Searchlight fails on import), and the three checkpoints from
`hf download allenai/vernier --include "<name>/*" --local-dir ~/models` (one `--include` per call):

    VERNIER_MEMBERS=4 python run_vernier.py --models ~/models --station KCLE --run 2026120718 --dry-run --out /tmp/vt --max-leads 3
