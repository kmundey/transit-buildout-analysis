#!/usr/bin/env python3
"""
build_clean_aaa_data.py  --  combine multi-year Access Across America (AAA) files
=================================================================================
Silver Line Phase 1 project (Fairfax County, VA).  Cleans ONLY the AAA transit job-access data
(plus the 2010 tract shapes, which are dissolved from the 2014 AAA block shapefile, GEOMETRY_FILE).
ACS tables are handled by build_clean_acs_data.py.

WHAT THIS DOES
  One raw file per year  ->  one block-level panel and one tract-level panel of
  "jobs reachable within 30 minutes by transit".

FILE TYPES: one file per year, either a CSV (long format), a shapefile, or a GeoPackage (.gpkg, e.g. 2018/2019).
  GeoPackages are read directly with Python's sqlite3 (no geopandas/ArcGIS needed): the tr_30_minutes and
  tr_60_minutes tables are converted into the same format as the CSVs. Run --inspect FILE.gpkg first.

FILES: the file for each year is listed in JOB_FILES near the top of this script.

HOW TO RUN (from the repo root)
    python data/build_clean_aaa_data.py --discover          # list the raw files it can see
    python data/build_clean_aaa_data.py --inspect data/access_across_america/<file>.gpkg   # see tables/columns
    python data/build_clean_aaa_data.py                     # years 2014-2021
    python data/build_clean_aaa_data.py --years 2014 2015 2016 2017 2018 2019 2021
    python data/build_clean_aaa_data.py --skip-geometry     # don't rebuild tract shapes

OUTPUTS (written to data/access_across_america/cleaned/)
    job_access_block_wide.csv         one row per block, one column per year (jobs within 30 min)
    job_access_tract_panel.csv        one row per tract x year (median/mean over comparable blocks)
    job_access_block_diagnostics.csv  per-year counts (blocks in file, no data, zero, positive, ID match rate)
    job_access_balanced_summary.csv   how many blocks survive the "positive in every year" rule
    job_access_file_metadata.csv      which file was used for each year, units, duplicates
    tracts_fairfax_2010.gpkg          tract polygons (EPSG:32618), key = tract_id
    blocks_fairfax_2010.gpkg          block polygons (EPSG:32618), key = geoid

READING THE OUTPUTS IN A NOTEBOOK -- always read IDs as strings:
    pd.read_csv(path, dtype={"geoid": str, "tract_id": str})

CLEANING RULES (same as the Q1 notebook)
  * Job access = jobs reachable within 30 minutes by transit.
  * 2014-style files store -1 for "no data"                          -> NaN.
  * 2021-style files store seconds (1800 = 30 min). A block with 0 jobs at 30 min AND no jobs at
    60 min has no resident workers                                    -> NaN.
    A 0 at 30 min but > 0 at 60 min is a real zero and is kept.
  * Files without 60-minute rows (the 2014 file) cannot separate "no workers" from "real zero",
    so both show up as zero there. Both are excluded from the comparable set anyway.
  * Real zeros are kept in job_access_block_wide.csv. "Comparable" blocks (positive in EVERY year
    in the panel) are only used to build the tract panel, so each tract is measured on the same
    blocks in every year.
  * Tract value = median (mean also saved) of its comparable blocks.
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

# =============================================================================
# SETTINGS  (edit these, not the code below)
# =============================================================================
REPO_ROOT = Path(__file__).resolve().parents[1]
STUDY_FIPS = "51059"                       # Fairfax County, VA
TARGET_CRS = 32618                         # same UTM zone the notebooks use

THRESHOLDS_MIN = (30, 60)                  # minutes; 60 is only used to detect "no resident workers"
MIN_BLOCKS_PER_TRACT = 3                   # tracts with fewer comparable blocks are FLAGGED, not dropped
CSV_CHUNK_ROWS = 500_000

# ---- the AAA file used for each year (paths relative to data/) ----
JOB_FILES = {
    2014: f"access_across_america/raw/47900_tr_2014_0700-0859.csv",
    2015: f"access_across_america/raw/47900_tr_2015_0700-0859.csv",
    2016: f"access_across_america/raw/47900_tr_2016_0700-0859.csv",
    2017: f"access_across_america/raw/47900_tr_2017_0700-0859.csv",
    2018: f"access_across_america/raw/47900_tr_2018_0700-0859-avg.gpkg",
    2019: f"access_across_america/raw/47900_tr_2019_0700-0859-avg.gpkg",
    2021: f"access_across_america/raw/51000_tr_2021_0700-0859_block.csv",
}

# The tract polygons are dissolved from this block SHAPEFILE. It is used ONLY for shapes, never for job counts.
GEOMETRY_FILE = f"access_across_america/raw/47900_tr_2014_0700-0859.shp"

# GeoPackage (.gpkg) years only (2018, 2019): which column of the tr_30_minutes / tr_60_minutes tables holds
# the jobs-reachable count. Those tables carry TWO LEHD job-data years (suffixes such as _17 and _16), so a file
# can have more than one total-jobs column. If it does, the script stops and asks you to choose here.
# Run  --inspect FILE.gpkg  to see the options and the fieldname_descriptions table.
GPKG_JOBS_COLUMN: dict[int, str] = {
    2018: "w_c000_16",
    2019: "w_c000_17",
}

# Column names the script looks for (case-insensitive, first match wins).
GEOID_CANDS = ["geoid", "geoid10", "geoid20", "blockid", "block_id", "id"]
VALUE_CANDS = ["weighted_average", "tot_jobs", "jobs", "jobs_reachable"]
THRESH_CANDS = ["threshold", "travel_time", "minutes"]

JOBS_COL_PATTERN = r"(?:w_)?c000(?:_\d{2})?"
VECTOR_EXT = {".shp", ".gpkg", ".geojson"}
GPKG_EXT = {".gpkg"}
WARNINGS: list[str] = []


def warn(msg: str) -> None:
    WARNINGS.append(msg)
    print(f"  WARNING: {msg}")


# =============================================================================
# FINDING AND READING ONE YEAR
# =============================================================================
def resolve_job_file(year: int, data_dir: Path) -> Path:
    """Look up the file for one year in JOB_FILES and check that it exists."""
    if year not in JOB_FILES:
        raise FileNotFoundError(f"[{year}] is not in JOB_FILES. Years available: {sorted(JOB_FILES)}. "
                                f"Add it at the top of this script, or leave it out with --years.")
    p = data_dir / JOB_FILES[year]
    if not p.exists():
        raise FileNotFoundError(f"[{year}] file not found: {p}")
    return p


def _pick(cols, cands, what: str, path: Path) -> str:
    lower = {str(c).strip().lower(): c for c in cols}
    for c in cands:
        if c in lower:
            return lower[c]
    raise KeyError(f"Could not find a {what} column in {path.name}.\n"
                   f"  Columns found: {list(cols)}\n"
                   f"  Add the right name to GEOID_CANDS / VALUE_CANDS / THRESH_CANDS at the top of this script.")


def _read_vector_attributes(path: Path) -> pd.DataFrame:
    """Attribute table of a shapefile without loading geometry (falls back to geopandas)."""
    try:
        from pyogrio import read_dataframe
        return pd.DataFrame(read_dataframe(path, read_geometry=False))
    except ImportError:
        import geopandas as gpd
        g = gpd.read_file(path)
        return pd.DataFrame(g.drop(columns="geometry"))


# ---- GeoPackage reading (a .gpkg is a SQLite database; attribute layers are ordinary tables) ----
def _q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _gpkg_connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)


def _gpkg_tables(conn) -> dict:
    """{table_name: data_type} from gpkg_contents ('features' = shapes, 'attributes' = plain tables)."""
    try:
        return {r[0]: r[1] for r in conn.execute("SELECT table_name, data_type FROM gpkg_contents")}
    except sqlite3.Error as e:
        raise ValueError(f"This does not look like a GeoPackage (no gpkg_contents table): {e}")


def _gpkg_columns(conn, table: str) -> list:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({_q(table)})")]


def _strip_schema(name: str) -> str:
    return re.sub(r"^main\.", "", name, flags=re.I)


def _gpkg_transit_layers(tables: dict, path: Path) -> dict:
    """{threshold_minutes: table_name} for the tr_<minutes>_minutes tables we need."""
    found = {}
    for t in tables:
        m = re.fullmatch(r"tr_(\d+)_minutes", _strip_schema(t), flags=re.I)
        if m and int(m.group(1)) in THRESHOLDS_MIN:
            found[int(m.group(1))] = t
    if 30 not in found:
        raise ValueError(f"{path.name}: no 'tr_30_minutes' table. Tables found: {sorted(tables)}. "
                         f"Is this a transit ('tr') file?")
    return found


def _pick_gpkg_jobs_column(cols: list, year: int, path: Path) -> str:
    lower = {c.lower(): c for c in cols}
    want = GPKG_JOBS_COLUMN.get(year)
    if want:
        if want.lower() in lower:
            return lower[want.lower()]
        raise KeyError(f"[{year}] GPKG_JOBS_COLUMN says '{want}', but {path.name} has no such column. "
                       f"Run --inspect to see the columns.")
    for c in VALUE_CANDS:                                  # e.g. a file that already has a single jobs column
        if c in lower:
            return lower[c]
    cands = [c for c in cols if re.fullmatch(JOBS_COL_PATTERN, c, flags=re.I)]
    if len(cands) == 1:
        return cands[0]
    if len(cands) > 1:
        raise KeyError(f"[{year}] {path.name} has several total-jobs columns {cands} (they differ by LEHD job-data "
                       f"year). Choose one by adding it to GPKG_JOBS_COLUMN, e.g. GPKG_JOBS_COLUMN = "
                       f"{{{year}: '{cands[0]}'}}. Run --inspect to read the field descriptions first.")
    raise KeyError(f"[{year}] could not find a total-jobs column (expected c000 or c000_YY) in {path.name}. "
                   f"First columns: {cols[:40]}. Run --inspect, then set GPKG_JOBS_COLUMN.")


def _looks_like_block_geoid(values) -> bool:
    vals = [str(v).strip() for v in values if v is not None]
    return bool(vals) and all(re.fullmatch(r"\d{15}(\.0)?", v) for v in vals)


def _read_gpkg_long(path: Path, year: int, fips: str):
    """Read the tr_30_minutes / tr_60_minutes tables into a long frame [geoid, thr, jobs] (thr in minutes)."""
    conn = _gpkg_connect(path)
    try:
        tables = _gpkg_tables(conn)
        layers = _gpkg_transit_layers(tables, path)

        # The attribute tables are keyed by 'id'. Normally that IS the 15-digit block GEOID; if not,
        # fall back to the geoid column of the blocks layer.
        t30 = layers[30]
        cols30 = _gpkg_columns(conn, t30)
        idc = _pick(cols30, GEOID_CANDS, "block ID", path)
        sample = [r[0] for r in conn.execute(f"SELECT CAST({_q(idc)} AS TEXT) FROM {_q(t30)} LIMIT 20")]
        id_is_geoid = _looks_like_block_geoid(sample)
        id_source = f"{_strip_schema(t30)}.{idc}"

        jobs_col = None
        frames = []
        for thr, tbl in sorted(layers.items()):
            cols = _gpkg_columns(conn, tbl)
            idc = _pick(cols, GEOID_CANDS, "block ID", path)
            vc = _pick_gpkg_jobs_column(cols, year, path)
            jobs_col = jobs_col or vc
            if id_is_geoid:
                sql = (f"SELECT CAST({_q(idc)} AS TEXT) AS geoid, {_q(vc)} AS jobs FROM {_q(tbl)} "
                       f"WHERE CAST({_q(idc)} AS TEXT) LIKE ?")
                d = pd.read_sql_query(sql, conn, params=[fips + "%"])
            else:
                d = pd.read_sql_query(f"SELECT CAST({_q(idc)} AS TEXT) AS bid, {_q(vc)} AS jobs FROM {_q(tbl)}", conn)
            d["thr"] = thr
            frames.append(d)
        df = pd.concat(frames, ignore_index=True)

        if not id_is_geoid:
            blocks = next((t for t in tables if _strip_schema(t).lower() == "blocks"), None)
            if blocks is None:
                raise ValueError(f"{path.name}: the 'id' values ({sample[:3]}) are not 15-digit block GEOIDs and there "
                                 f"is no 'blocks' table to translate them. Run --inspect.")
            bcols = _gpkg_columns(conn, blocks)
            bid = _pick(bcols, ["id"], "id", path)
            gcol = next((c for c in bcols if c.lower() in ("geoid", "geoid10", "geoid20", "blockid", "block_id")), None)
            if gcol is None:
                raise ValueError(f"{path.name}: 'id' is not a block GEOID and the blocks table has no geoid column "
                                 f"(columns: {bcols[:15]}...). Run --inspect.")
            bl = pd.read_sql_query(f"SELECT CAST({_q(bid)} AS TEXT) AS bid, CAST({_q(gcol)} AS TEXT) AS geoid "
                                   f"FROM {_q(blocks)}", conn)
            df = df.merge(bl, on="bid", how="inner").drop(columns="bid")
            id_source = f"{_strip_schema(blocks)}.{gcol} (joined on id)"
    finally:
        conn.close()

    df["geoid"] = df.geoid.astype(str).str.replace(r"\.0$", "", regex=True).str.strip()
    df = df[df.geoid.str.startswith(fips, na=False)]
    return df[["geoid", "thr", "jobs"]], jobs_col, id_source


def inspect_gpkg(path: Path) -> None:
    """Print what is inside a GeoPackage so you can choose GPKG_JOBS_COLUMN."""
    conn = _gpkg_connect(path)
    try:
        tables = _gpkg_tables(conn)
        print(f"GeoPackage: {path}\n\nTables (layers):")
        for t, kind in tables.items():
            n = conn.execute(f"SELECT COUNT(*) FROM {_q(t)}").fetchone()[0]
            print(f"  {t:35s} {kind:11s} {n:>9,} rows")
        for thr, t in sorted(_gpkg_transit_layers(tables, path).items()):
            cols = _gpkg_columns(conn, t)
            jobs_like = [c for c in cols if re.fullmatch(JOBS_COL_PATTERN, c, flags=re.I)]
            print(f"\n{t}: {len(cols)} columns")
            print(f"  first columns: {cols[:12]}")
            print(f"  total-jobs candidates (c000...): {jobs_like or 'NONE FOUND'}")
            idc = _pick(cols, GEOID_CANDS, "block ID", path)
            ids = [r[0] for r in conn.execute(f"SELECT CAST({_q(idc)} AS TEXT) FROM {_q(t)} LIMIT 3")]
            print(f"  id column '{idc}' sample: {ids}  -> "
                  f"{'looks like a block GEOID' if _looks_like_block_geoid(ids) else 'NOT a 15-digit GEOID'}")
        fd = next((t for t in tables if _strip_schema(t).lower() == "fieldname_descriptions"), None)
        if fd:
            d = pd.read_sql_query(f"SELECT * FROM {_q(fd)}", conn)
            txt = d.astype(str).agg(" ".join, axis=1)
            hit = d[txt.str.contains(r"c000|total", case=False, regex=True)]
            print(f"\n{fd} (rows mentioning c000 / total):")
            print(hit.head(15).to_string(index=False) if len(hit) else "  (none)")
        print("\nNext: put the column you want in GPKG_JOBS_COLUMN at the top of the script, e.g. {2019: 'c000_17'}.")
    finally:
        conn.close()


def load_job_year(year: int, path: Path, fips: str = STUDY_FIPS):
    """Return (Series of cleaned 30-min jobs indexed by block geoid, metadata dict, set of geoids in file)."""
    id_source = "geoid column"
    if path.suffix.lower() in GPKG_EXT:
        df, v, id_source = _read_gpkg_long(path, year, fips)
    elif path.suffix.lower() in VECTOR_EXT:
        raw = _read_vector_attributes(path)
        g = _pick(raw.columns, GEOID_CANDS, "block ID", path)
        t = _pick(raw.columns, THRESH_CANDS, "threshold", path)
        v = _pick(raw.columns, VALUE_CANDS, "jobs", path)
        df = raw[[g, t, v]].rename(columns={g: "geoid", t: "thr", v: "jobs"})
        df["geoid"] = df.geoid.astype(str).str.strip()
        df = df[df.geoid.str.startswith(fips, na=False)]
    else:
        hdr = pd.read_csv(path, nrows=0, encoding="utf-8-sig").columns
        g = _pick(hdr, GEOID_CANDS, "block ID", path)
        t = _pick(hdr, THRESH_CANDS, "threshold", path)
        v = _pick(hdr, VALUE_CANDS, "jobs", path)
        parts = []
        for ch in pd.read_csv(path, usecols=[g, t, v], dtype=str, chunksize=CSV_CHUNK_ROWS, encoding="utf-8-sig"):
            ch = ch.rename(columns={g: "geoid", t: "thr", v: "jobs"})
            ch["geoid"] = ch.geoid.str.strip()
            parts.append(ch[ch.geoid.str.startswith(fips, na=False)])
        df = pd.concat(parts, ignore_index=True)

    if df.empty:
        raise ValueError(f"[{year}] no rows for county {fips} in {path.name} (check STUDY_FIPS / the geoid column).")

    df["thr"] = pd.to_numeric(df.thr, errors="coerce")
    df["jobs"] = pd.to_numeric(df.jobs, errors="coerce")
    df = df[df.thr.notna()].copy()                       # rows with an unreadable threshold cannot be used

    # thresholds are 5-120 minutes, or 300-7200 seconds
    in_seconds = df.thr > 120
    unit = "seconds" if in_seconds.all() else ("minutes" if not in_seconds.any() else "MIXED")
    if unit == "MIXED":
        warn(f"[{year}] threshold column mixes minutes and seconds; converting row by row.")
    df["thr_min"] = np.where(in_seconds, df.thr / 60.0, df.thr)
    df = df[df.thr_min.round().isin(THRESHOLDS_MIN)].copy()
    df["thr_min"] = df.thr_min.round().astype(int)
    if df.empty:
        raise ValueError(f"[{year}] no rows at the {THRESHOLDS_MIN} minute thresholds in {path.name} "
                         f"(threshold values look like {unit}).")

    n_dup = int(df.duplicated(["geoid", "thr_min"]).sum())
    if n_dup:
        warn(f"[{year}] {n_dup:,} duplicate block/threshold rows in {path.name}; keeping the first of each "
             f"(the notebook did the same). Check that the file has one row per block and threshold.")
        df = df.drop_duplicates(["geoid", "thr_min"], keep="first")

    piv = df.pivot(index="geoid", columns="thr_min", values="jobs")
    if 30 not in piv.columns:
        raise ValueError(f"[{year}] no 30-minute rows found in {path.name}.")

    j30 = piv[30].where(piv[30] >= 0)                    # -1 = no data
    if 60 in piv.columns:
        j30 = j30.where(piv[60].where(piv[60] >= 0) > 0)   # no jobs at 60 min either = no resident workers
        rule = "NaN if <0 at 30 min, or if jobs at 60 min is 0/missing (no resident workers)"
    else:
        rule = "NaN if <0 (-1 = no data); no 60-min rows, so no-worker blocks show as 0"
    j30.name = year

    meta = {"year": year, "file": str(path), "threshold_unit_in_file": unit,
            "blocks_in_file": int(len(piv)), "duplicate_rows_dropped": n_dup,
            "has_60min_rows": 60 in piv.columns, "no_data_rule": rule,
            "value_column": str(v), "block_id_source": id_source}
    return j30, meta, set(piv.index)


# =============================================================================
# COMBINING YEARS
# =============================================================================
def build_block_panel(years: list[int], data_dir: Path):
    series, meta, id_sets = {}, [], {}
    for y in years:
        path = resolve_job_file(y, data_dir)
        shown = path.relative_to(data_dir) if path.is_relative_to(data_dir) else path
        print(f"  {y}: {shown}")
        s, m, ids = load_job_year(y, path)
        series[y], id_sets[y] = s, ids
        meta.append(m)
    wide = pd.concat(series, axis=1).sort_index()        # outer join on block geoid; columns = years
    wide.index.name = "geoid"
    return wide, pd.DataFrame(meta), id_sets


def block_diagnostics(wide: pd.DataFrame, id_sets: dict):
    first, last = wide.columns[0], wide.columns[-1]
    ref = id_sets[first]
    rows = []
    for y in wide.columns:
        s = wide[y]
        in_file = len(id_sets[y])
        found = len(ref & id_sets[y]) / len(ref) if ref else np.nan
        rows.append({"year": y, "blocks_in_file": in_file,
                     f"share_of_{first}_blocks_found": round(found, 4),
                     "no_data_in_file": int(in_file - s.notna().sum()),
                     "zero_jobs": int((s == 0).sum()),
                     "positive_jobs": int((s > 0).sum())})
        if found < 0.9:
            warn(f"[{y}] only {found:.0%} of the {first} block IDs appear in the {y} file. "
                 f"Block IDs may use different census geography (2010 vs 2020 blocks); do not trust matched results.")
    diag = pd.DataFrame(rows)

    pos_all = (wide > 0).all(axis=1)
    summ = pd.Series({
        "years in panel": ", ".join(map(str, wide.columns)),
        "blocks in any year's file": len(wide),
        "blocks positive in EVERY year (comparable set)": int(pos_all.sum()),
        f"blocks zero in {first} but positive in {last} (dropped; possible Silver Line gains)":
            int(((wide[first] == 0) & (wide[last] > 0)).sum()),
        f"blocks positive in {first} but zero in {last} (dropped)":
            int(((wide[first] > 0) & (wide[last] == 0)).sum()),
    }, name="value")
    return diag, summ


def build_tract_panel(wide: pd.DataFrame) -> pd.DataFrame:
    """Tract x year medians over blocks that are positive in EVERY year (constant block set over time).
    Every tract that appears in any file gets a row for every year, with n_blocks = 0 if it has no
    comparable blocks, so tracts are never dropped silently."""
    keep = (wide > 0).all(axis=1)
    if not keep.any():
        raise ValueError("No block has positive job access in every year, so no tract panel can be built. "
                         "Check the block-ID match rates in the diagnostics above.")
    tract_of = pd.Series(wide.index.astype(str).str[:11], index=wide.index)

    cb = wide[keep].copy()
    cb["tract_id"] = tract_of[keep].to_numpy()
    long = cb.melt(id_vars="tract_id", var_name="year", value_name="jobs_30")
    agg = (long.groupby(["tract_id", "year"])["jobs_30"]
               .agg(jobs_30_median="median", jobs_30_mean="mean", n_blocks="size"))

    full = pd.MultiIndex.from_product([sorted(tract_of.unique()), list(wide.columns)], names=["tract_id", "year"])
    out = agg.reindex(full).reset_index()
    out["n_blocks"] = out.n_blocks.fillna(0).astype(int)
    out["n_blocks_any_file"] = out.tract_id.map(tract_of.value_counts()).astype(int)
    out["meets_min_blocks"] = out.n_blocks >= MIN_BLOCKS_PER_TRACT
    return out


# =============================================================================
# TRACT SHAPES  (dissolved from the 2014 block shapefile, as in the notebooks)
# =============================================================================
def build_tract_shapes(data_dir: Path, out_path: Path) -> set:
    shp = data_dir / GEOMETRY_FILE
    if not shp.exists():
        raise FileNotFoundError(f"Block shapefile for tract shapes not found: {shp}\n"
                                f"  Fix GEOMETRY_FILE at the top of this script, or use --skip-geometry.")
    if shp.suffix.lower() not in VECTOR_EXT:
        raise ValueError(f"GEOMETRY_FILE must be a shapefile/GeoPackage, but it is {shp.name}.")
    import geopandas as gpd
    try:
        blocks = gpd.read_file(shp, columns=["geoid"])
    except (TypeError, ValueError):                      # engine without `columns` support
        blocks = gpd.read_file(shp)
    gcol = _pick(blocks.columns, GEOID_CANDS, "block ID", shp)
    blocks = blocks.rename(columns={gcol: "geoid"})[["geoid", "geometry"]]
    blocks["geoid"] = blocks.geoid.astype(str).str.strip()
    blocks = blocks[blocks.geoid.str.startswith(STUDY_FIPS, na=False)].to_crs(TARGET_CRS)
    blocks["tract_id"] = blocks.geoid.str[:11]
    tracts = blocks[["tract_id", "geometry"]].dissolve("tract_id").reset_index()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tracts.to_file(out_path, driver="GPKG")
    blocks[["geoid", "tract_id", "geometry"]].to_file(out_path.with_name("blocks_fairfax_2010.gpkg"), driver="GPKG")
    print(f"  {len(tracts)} tracts written to {out_path.name} (EPSG:{TARGET_CRS})")
    return set(tracts.tract_id)


# =============================================================================
# MAIN
# =============================================================================
def discover(data_dir: Path) -> None:
    print("Access Across America candidates:")
    root = data_dir / "access_across_america/raw"
    if not root.exists():
        print(f"  (folder not found: {root})")
        return
    for p in sorted(root.rglob("*")):
        if p.suffix.lower() in {".csv", ".shp", ".gpkg"}:
            yrs = sorted(set(re.findall(r"(?:19|20)\d{2}", str(p.relative_to(root)))))
            print(f"  {p.relative_to(root)}   (years in name: {yrs})")


def run(a) -> int:
    data_dir = a.data_dir.resolve()
    out = (a.out_dir or data_dir / "access_across_america/cleaned").resolve()
    if a.inspect:
        inspect_gpkg(a.inspect.resolve())
        return 0
    if a.discover:
        discover(data_dir)
        return 0
    years = sorted(set(a.years))
    if len(years) < 2:
        raise ValueError("Give at least two years: the comparable-block rule and the before/after "
                         "comparison need more than one.")
    out.mkdir(parents=True, exist_ok=True)
    print(f"Data folder: {data_dir}\nOutput folder: {out}\n")

    print(f"[1/2] Access Across America, years {years}")
    wide, meta, id_sets = build_block_panel(years, data_dir)
    diag, summ = block_diagnostics(wide, id_sets)
    tract_jobs = build_tract_panel(wide)

    block_out = wide.add_prefix("jobs_30_").reset_index()
    block_out.insert(1, "tract_id", block_out.geoid.str[:11])
    block_out["positive_all_years"] = (wide > 0).all(axis=1).to_numpy()
    block_out.to_csv(out / "job_access_block_wide.csv", index=False)
    tract_jobs.to_csv(out / "job_access_tract_panel.csv", index=False)
    diag.to_csv(out / "job_access_block_diagnostics.csv", index=False)
    summ.to_csv(out / "job_access_balanced_summary.csv", header=True)
    meta.to_csv(out / "job_access_file_metadata.csv", index=False)

    print("\n  Block diagnostics:\n" + diag.to_string(index=False))
    print("\n  Balanced-panel summary:\n" + summ.to_string())
    y0 = tract_jobs[tract_jobs.year == years[0]]
    print(f"\n  Tract panel: {len(y0)} tracts x {len(years)} years; "
          f"{int((y0.n_blocks > 0).sum())} tracts have >= 1 comparable block, "
          f"{int(y0.meets_min_blocks.sum())} have >= {MIN_BLOCKS_PER_TRACT}")

    print("\n[2/2] Tract shapes")
    if a.skip_geometry:
        print("  skipped (--skip-geometry)")
    else:
        geo_ids = build_tract_shapes(data_dir, out / "tracts_fairfax_2010.gpkg")
        missing = sorted(set(tract_jobs.tract_id) - geo_ids)
        if missing:
            warn(f"{len(missing)} tracts in the job-access panel are not in the tract shapes: {missing[:5]}...")

    print("\nDone." if not WARNINGS else f"\nDone with {len(WARNINGS)} warning(s) -- read them above before using the files.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", type=Path, default=REPO_ROOT / "data", help="raw data folder (default: <repo>/data)")
    ap.add_argument("--out-dir", type=Path, default=None, help="output folder (default: <data-dir>/access_across_america/cleaned)")
    ap.add_argument("--years", type=int, nargs="+", default=sorted(JOB_FILES), help="job-access years to include")
    ap.add_argument("--skip-geometry", action="store_true", help="do not rebuild tracts_fairfax_2010.gpkg")
    ap.add_argument("--discover", action="store_true", help="list recognised raw files and exit")
    ap.add_argument("--inspect", type=Path, default=None, metavar="FILE.gpkg",
                    help="show the tables/columns inside a GeoPackage and exit")
    a = ap.parse_args(argv)
    try:
        return run(a)
    except (FileNotFoundError, KeyError, ValueError, sqlite3.Error) as e:
        print(f"\nERROR: {e.args[0] if isinstance(e, KeyError) and e.args else e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())