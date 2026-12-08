"""Cut the terrain and embedding layers Vernier needs around one station out of the public data release.

The release (huggingface.co/datasets/allenai/vernier-training) keeps these layers in 394 GB of tar files. They
are written deterministically (files in path order, 512-byte headers, no owner or time stamp), so MANIFEST.tsv
(the size of every file) and PACKS.tsv (the first and last file of every tar) give each chunk's byte offset.
This script fetches only the chunks around the station with HTTP range requests, checks each one against the
manifest's sha256, and writes a small store with the release's layout:

    <out>/static/terrain.zarr/...   <out>/static/oe64.zarr/...

which `python -m vernier.searchlight --data <out>` reads like the full release.

    python fetch_static.py --lat 41.4117 --lon -81.8497 --out static_kcle --half-km 40
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import os
import sys
import tarfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

BASE = os.environ.get("VERNIER_RELEASE_URL", "https://huggingface.co/datasets/allenai/vernier-training/resolve/main")
LCC = "+proj=lcc +lat_0=38.5 +lon_0=-97.5 +lat_1=38.5 +lat_2=38.5 +x_0=0 +y_0=0 +R=6371229 +units=m +no_defs"
TERRAIN_VARS = ["elevation", "slope", "aspect", "aspect_earth", "latitude", "longitude",
                "normal_e", "normal_n", "normal_up"]
EMBED_YEARS = [2025]          # Searchlight's rule clamps every forecast valid after Aug 2025 to the newest year


def get(url: str, rng: tuple[int, int] | None = None, tries: int = 5) -> bytes:
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={"Range": f"bytes={rng[0]}-{rng[1]}"} if rng else {})
            with urllib.request.urlopen(req, timeout=120) as r:
                data = r.read()
            if rng and len(data) != rng[1] - rng[0] + 1:
                raise OSError(f"short read {len(data)}")
            return data
        except Exception:  # noqa: BLE001 - retry any transient failure
            if k == tries - 1:
                raise
    raise AssertionError


def load_lists(cache: Path):
    cache.mkdir(parents=True, exist_ok=True)
    out = {}
    for name in ("MANIFEST.tsv", "PACKS.tsv"):
        p = cache / name
        if not p.exists():
            p.write_bytes(get(f"{BASE}/{name}"))
        out[name] = p.read_text().splitlines()
    manifest = {}
    for line in out["MANIFEST.tsv"]:
        if line.startswith("#") or not line.strip():
            continue
        sha, size, path = line.split("\t")
        manifest[path] = (sha, int(size))
    packs = []
    for line in out["PACKS.tsv"]:
        if line.startswith("#") or not line.strip():
            continue
        sha, size, tar, first, last = line.split("\t")
        packs.append((tar, first, last))
    return manifest, packs


class PackIndex:
    """Byte offset of every member of every tar file, computed from the manifest."""

    def __init__(self, manifest, packs):
        self.where: dict[str, tuple[str, int, int]] = {}
        by_folder: dict[str, list[str]] = {}
        for path in manifest:
            by_folder.setdefault(path.rsplit("/", 1)[0], []).append(path)
        for files in by_folder.values():
            files.sort()
        for tar, first, last in packs:
            folder = first.rsplit("/", 1)[0]
            files = by_folder[folder]
            i0, i1 = bisect.bisect_left(files, first), bisect.bisect_right(files, last)
            off = 0
            for path in files[i0:i1]:
                size = manifest[path][1]
                info = tarfile.TarInfo(path)
                info.size, info.mode, info.mtime = size, 0o644, 0
                hdr = len(info.tobuf(tarfile.PAX_FORMAT, tarfile.ENCODING, "surrogateescape"))
                self.where[path] = (tar, off + hdr, size)
                off += hdr + -(-size // 512) * 512

    def fetch(self, path: str) -> bytes:
        if path in self.where:
            tar, off, size = self.where[path]
            return get(f"{BASE}/{tar}", (off, off + size - 1)) if size else b""
        return get(f"{BASE}/{path}")


def axis(fetcher, root: str, name: str) -> np.ndarray:
    import numcodecs
    meta = json.loads(fetcher(f"{root}/{name}/.zarray"))
    n, c = meta["shape"][0], meta["chunks"][0]
    codec = numcodecs.get_codec(meta["compressor"])
    parts = [np.frombuffer(codec.decode(fetcher(f"{root}/{name}/{k}")), dtype=meta["dtype"])
             for k in range(-(-n // c))]
    return np.concatenate(parts)[:n]


def fetch(lat: float, lon: float, out: str, half_km: float = 40.0, cache: str | None = None, workers: int = 8) -> dict:
    return main(["--lat", str(lat), "--lon", str(lon), "--out", out, "--half-km", str(half_km), "--workers", str(workers)]
                + (["--cache", cache] if cache else []))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lat", type=float, required=True)
    ap.add_argument("--lon", type=float, required=True)
    ap.add_argument("--half-km", type=float, default=40.0, help="half-width of the square to cut (km)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--cache", default=os.path.expanduser("~/.cache/vernier_release_lists"))
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args(argv)

    from pyproj import Transformer
    manifest, packs = load_lists(Path(a.cache))
    idx = PackIndex(manifest, packs)
    x0, y0 = Transformer.from_crs("EPSG:4326", LCC, always_xy=True).transform(a.lon, a.lat)
    half = a.half_km * 1000.0
    out = Path(a.out)

    todo: list[str] = []
    for store, arrays, years in (("static/terrain.zarr", TERRAIN_VARS, None),
                                 ("static/oe64.zarr", ["embedding"], EMBED_YEARS)):
        # metadata files of the group and of every array, and the coordinate arrays (stored whole)
        todo += [p for p in manifest if p.startswith(store + "/") and
                 (p.rsplit("/", 1)[1].startswith(".") or p.split("/")[2] in ("x", "y", "band", "year"))]
        xs = axis(idx.fetch, store, "x")
        ys = axis(idx.fetch, store, "y")
        ix = np.flatnonzero((xs >= x0 - half) & (xs <= x0 + half))
        iy = np.flatnonzero((ys >= y0 - half) & (ys <= y0 + half))
        if not ix.size or not iy.size:
            sys.exit(f"{store}: station lies outside the store's grid")
        year_axis = axis(idx.fetch, store, "year").tolist() if years else None
        for arr in arrays:
            meta = json.loads(idx.fetch(f"{store}/{arr}/.zarray"))
            cy, cx = meta["chunks"][-2:]
            sep = meta.get("dimension_separator") or "."
            lead = [""] if years is None else [f"{year_axis.index(y)}{sep}0{sep}" for y in years]
            for pre in lead:
                for jy in range(iy[0] // cy, iy[-1] // cy + 1):
                    for jx in range(ix[0] // cx, ix[-1] // cx + 1):
                        todo.append(f"{store}/{arr}/{pre}{jy}{sep}{jx}")

    todo = sorted(set(todo))
    chunks = [p for p in todo if not p.rsplit("/", 1)[1].startswith(".")]
    absent = [p for p in todo if p not in manifest]
    print(f"station LCC x={x0:.0f} y={y0:.0f}; {len(todo)} files, {len(absent)} chunks not in the release")

    def one(path: str) -> int:
        if path not in manifest:
            return 0
        dest = out / path
        sha, size = manifest[path]
        if dest.exists() and dest.stat().st_size == size:
            return 0
        data = idx.fetch(path)
        if hashlib.sha256(data).hexdigest() != sha:
            raise ValueError(f"{path}: sha256 mismatch")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return size

    with ThreadPoolExecutor(a.workers) as pool:
        got = sum(pool.map(one, todo))
    print(f"wrote {got / 1e6:.1f} MB to {out}; {len(chunks)} data chunks wanted, {len(absent)} absent")
    info = {"source": BASE, "lat": a.lat, "lon": a.lon, "half_km": a.half_km, "absent_chunks": absent,
            "files": len(todo), "bytes_fetched": got}
    (out / "static" / "SOURCE.json").write_text(json.dumps(info, indent=1))
    return info


if __name__ == "__main__":
    main()
