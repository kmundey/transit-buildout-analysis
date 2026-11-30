"""
build_clean_acs_data.py  --  combine ACS 5-year tract tables into ONE clean panel
=================================================================================
Silver Line Phase 1 project (Fairfax County, VA)

INPUT   data/ACS/raw/ACSDT5Y<end year>.<table>-<anything>.csv   (data.census.gov downloads, one flat folder)
        CSV files only; any .xlsx in the folder is ignored.
          B01003 population | B25001 housing units | B08301 means of transport to work | B08201 household vehicles
        Every window it finds is used (2013 = the 2009-2013 window, 2019 = 2015-2019, and so on),
        so adding a window just means dropping its four files into data/ACS/.
OUTPUT  data/ACS/cleaned/acs_tract_panel.csv  one row per tract x ACS window

HOW TO RUN (from the repo root)
    python path/to/build_clean_acs_data.py
    python path/to/build_clean_acs_data.py --acs-years 2013 2019      # only these windows

WHAT IS IN THE PANEL
  identifiers   tract_id (11-digit string), acs_end_year (2013), window ("2009-2013")
  counts        pop, housing_units,
                workers_total, drove_alone, carpooled, public_transit, motorcycle, bicycle, walked,
                other_means, worked_home,
                hh_total, veh_0, veh_1, veh_2, veh_3, veh_4plus
  shares        share_<each commute mode and vehicle category above>,
                share_car (= drove alone + carpooled), share_transit
  flags         commute_ok            row has all 13 share features (use for clustering)
                complete_all_windows  tract has population and housing in EVERY window in the panel
                base_positive         population and housing > 0 in the base window (BASE_ACS_YEAR)
                in_geometry           tract exists in tracts_fairfax_2010.gpkg (blank if that file is missing)
                study_set             complete_all_windows & base_positive & in_geometry
                in_original_set       the notebooks' original rule (2013 and 2019 only) -> the 255 tracts

NOTES
  * Tract IDs come from the column names ("Census Tract 4215.01, Fairfax County" -> 51059 + 421501).
  * Shares are NaN (not 0) where the denominator is missing or 0. Such tracts are simply not commute_ok.
  * Row positions in the commute/vehicle tables are checked against their labels, so a table with a different
    layout is flagged instead of silently mis-read.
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
BASE_ACS_YEAR = 2013                       # baseline window (end year) for the "positive" tract rule
ORIGINAL_ACS_YEARS = (2013, 2019)          # windows used in the notebooks so far
EXPECTED_ORIGINAL_TRACTS = 255             # tract count the notebooks report
TRACT_GPKG = "access_across_america/cleaned/tracts_fairfax_2010.gpkg"   # made by build_clean_aaa_data.py

ACS_RAW_DIR = "ACS/raw"                    # raw downloads, relative to data/ (one flat folder)
ACS_OUT_DIR = "ACS/cleaned"                # where acs_tract_panel.csv is written, relative to data/

# Rows to pull from each ACS table: name -> (row index in the table, keyword the row label must contain).
# Row 0 is the first data row (the "Total:" row).
ACS_ROWS = {
    "B01003": {"pop": (0, "total")},
    "B25001": {"housing_units": (0, "total")},
    "B08301": {
        "workers_total": (0, "total"),
        "drove_alone": (2, "drove alone"),
        "carpooled": (3, "carpooled"),
        "public_transit": (9, "public transportation"),
        "motorcycle": (16, "motorcycle"),
        "bicycle": (17, "bicycle"),
        "walked": (18, "walked"),
        "other_means": (19, "other"),
        "worked_home": (20, "worked"),
    },
    "B08201": {
        "hh_total": (0, "total"),
        "veh_0": (1, "no vehicle"),
        "veh_1": (2, "1 vehicle"),
        "veh_2": (3, "2 vehicles"),
        "veh_3": (4, "3 vehicles"),
        "veh_4plus": (5, "4 or more"),
    },
}
WORKER_MODES = ["drove_alone", "carpooled", "public_transit", "motorcycle",
                "bicycle", "walked", "other_means", "worked_home"]
VEHICLE_CATS = ["veh_0", "veh_1", "veh_2", "veh_3", "veh_4plus"]
FEATURE_COLS = [f"share_{c}" for c in WORKER_MODES + VEHICLE_CATS]     # the 13 clustering features

ACS_FILE_RE = re.compile(r"ACSDT5Y(\d{4})\.(B\d{5})", re.I)
TRACT_NAME_RE = re.compile(r"Census Tract ([\d.]+), Fairfax County")

WARNINGS: list[str] = []


def warn(msg: str) -> None:
    WARNINGS.append(msg)
    print(f"  WARNING: {msg}")


# =============================================================================
# FINDING AND READING THE FILES
# =============================================================================
def discover_acs(acs_dir: Path) -> dict:
    """{(table, end_year): path} from CSV names like ACSDT5Y2013.B08301-transport_to_work.csv"""
    found = {}
    if not acs_dir.exists():
        return found
    for p in sorted(acs_dir.glob("*.csv")):
        if p.name.startswith("~$"):
            continue
        m = ACS_FILE_RE.search(p.name)
        if not m:
            continue
        key = (m.group(2).upper(), int(m.group(1)))
        if key in found:
            newer = p if p.stat().st_mtime > found[key].stat().st_mtime else found[key]
            warn(f"Two CSV files for {key[0]} {key[1]}: using the most recently modified one ({newer.name}).")
            found[key] = newer
        else:
            found[key] = p
    return found


def read_acs_matrix(path: Path):
    """Return (labels, DataFrame[index=tract_id, columns=row number]) of ESTIMATES for Fairfax tracts.
    Reads both data.census.gov CSV layouts:
      A) one column per tract ('<tract>!!Estimate'), one row per line item   (e.g. population)
      B) one row per tract (GEO_ID, NAME, B25001_001E, ...), one column per line item  (e.g. housing)"""
    d = pd.read_csv(path, dtype=str, encoding="utf-8-sig")
    d.columns = [c.strip() for c in d.columns]
    num = lambda s: pd.to_numeric(s.astype(str).str.replace(",", "").str.strip(), errors="coerce")

    if "GEO_ID" in d.columns:                                  # layout B
        desc, body = d.iloc[0], d.iloc[1:]                     # row 0 = column descriptions
        body = body[body["GEO_ID"].astype(str).str.startswith("1400000US" + STUDY_FIPS)]
        est = {int(m.group(1)): c for c in d.columns if (m := re.fullmatch(r"B\d{5}_(\d{3})E", c))}
        if not est:
            raise ValueError(f"{path.name}: no estimate columns like B25001_001E found.")
        labels = [str(desc[est[i]]) if i in est else "" for i in range(1, max(est) + 1)]
        mat = pd.DataFrame({i - 1: num(body[c]).to_numpy(dtype=float) for i, c in est.items()},
                           index=body["GEO_ID"].str[-11:].to_numpy())
        mat = mat[~mat.index.duplicated()]
    else:                                                      # layout A
        labels = d.iloc[:, 0].astype(str).tolist()
        recs = {}
        for c in d.columns[1:]:
            if not c.endswith("!!Estimate"):
                continue
            m = TRACT_NAME_RE.search(c)
            if not m:
                continue
            tid = f"{STUDY_FIPS}{int(round(float(m.group(1)) * 100)):06d}"
            recs.setdefault(tid, num(d[c]).to_numpy(dtype=float))
        mat = pd.DataFrame.from_dict(recs, orient="index")
    mat.index.name = "tract_id"
    return labels, mat


def extract_acs_table(table: str, year: int, path: Path) -> pd.DataFrame:
    """Pull the rows we need out of one table, checking each row's label."""
    labels, mat = read_acs_matrix(path)
    if mat.empty:
        raise ValueError(f"{path.name}: no 'Census Tract ..., Fairfax County' estimate columns found.")
    out = {}
    for var, (idx, kw) in ACS_ROWS[table].items():
        row = idx if (idx < len(labels) and kw in labels[idx].lower()) else None
        if row is None:                                   # fall back to a UNIQUE label match
            hits = [i for i, l in enumerate(labels) if kw in l.lower()]
            if len(hits) == 1:
                row = hits[0]
                warn(f"{table} {year}: '{var}' not at row {idx}; using row {row} ('{labels[row].strip()}').")
        if row is None or row not in mat.columns:
            warn(f"{table} {year}: could not locate '{var}' (expected row {idx} to contain '{kw}'). Set to NaN.")
            out[var] = pd.Series(np.nan, index=mat.index)
        else:
            out[var] = mat[row]
    return pd.DataFrame(out)


# =============================================================================
# BUILD THE PANEL
# =============================================================================
def build_acs_panel(files: dict, years: list[int]) -> pd.DataFrame:
    frames = []
    for y in years:
        parts = []
        for table in ACS_ROWS:
            p = files.get((table, y))
            if p is None:
                warn(f"{table} is missing for the window ending {y}; those columns will be NaN.")
                parts.append(pd.DataFrame(columns=list(ACS_ROWS[table])))
            else:
                parts.append(extract_acs_table(table, y, p))
        df = pd.concat(parts, axis=1)
        df.index.name = "tract_id"
        df = df.reset_index()
        df.insert(1, "acs_end_year", y)
        df.insert(2, "window", f"{y - 4}-{y}")
        frames.append(df)
    panel = pd.concat(frames, ignore_index=True)

    # shares: NaN where the denominator is missing or 0
    w = panel.workers_total.where(panel.workers_total > 0)
    h = panel.hh_total.where(panel.hh_total > 0)
    for c in WORKER_MODES:
        panel[f"share_{c}"] = panel[c] / w
    for c in VEHICLE_CATS:
        panel[f"share_{c}"] = panel[c] / h
    panel["share_car"] = (panel.drove_alone + panel.carpooled) / w          # drove alone + carpooled
    panel["share_transit"] = panel.public_transit / w
    panel["commute_ok"] = panel[FEATURE_COLS].notna().all(axis=1)
    return panel


def tract_ids_from_gpkg(path: Path) -> set | None:
    """tract_id values stored in tracts_fairfax_2010.gpkg (read with sqlite3; no geopandas needed)."""
    if not path.exists():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        tbl = conn.execute("SELECT table_name FROM gpkg_contents WHERE data_type='features'").fetchone()
        if tbl is None:
            return None
        return {str(r[0]) for r in conn.execute(f'SELECT "tract_id" FROM "{tbl[0]}"')}
    finally:
        conn.close()


def add_flags(panel: pd.DataFrame, geo_ids: set | None) -> pd.DataFrame:
    p = panel.copy()
    windows = sorted(p.acs_end_year.unique())
    has_pop_hu = p["pop"].notna() & p["housing_units"].notna()

    p["complete_all_windows"] = (has_pop_hu.groupby(p.tract_id).transform("sum") == len(windows)).to_numpy()

    base = p[p.acs_end_year == BASE_ACS_YEAR].set_index("tract_id")
    base_pos = (base["pop"] > 0) & (base["housing_units"] > 0)
    p["base_positive"] = p.tract_id.map(base_pos).fillna(False).astype(bool)

    if geo_ids is None:
        p["in_geometry"] = np.nan
        geo_ok = True
    else:
        p["in_geometry"] = p.tract_id.isin(geo_ids)
        geo_ok = p["in_geometry"]
    p["study_set"] = p.complete_all_windows & p.base_positive & geo_ok

    # original rule from the notebooks: pop and housing present in 2013 AND 2019, positive in 2013, has geometry
    if all(y in windows for y in ORIGINAL_ACS_YEARS):
        two = p[p.acs_end_year.isin(ORIGINAL_ACS_YEARS)]
        both = (has_pop_hu.loc[two.index].groupby(two.tract_id).sum() == len(ORIGINAL_ACS_YEARS))
        orig = both & base_pos.reindex(both.index).fillna(False)
        if geo_ids is not None:
            orig = orig & orig.index.isin(geo_ids)
        p["in_original_set"] = p.tract_id.map(orig).fillna(False).astype(bool)
    else:
        p["in_original_set"] = False
    return p


# =============================================================================
# MAIN
# =============================================================================
def run(a) -> int:
    data_dir = a.data_dir.resolve()
    out = (a.out_dir or data_dir / ACS_OUT_DIR).resolve()
    out.mkdir(parents=True, exist_ok=True)
    print(f"Data folder: {data_dir}\nOutput folder: {out}\n")

    files = discover_acs(data_dir / ACS_RAW_DIR)
    if not files:
        raise FileNotFoundError(f"No ACS files named like 'ACSDT5Y2013.B08301-....csv' found in {data_dir / ACS_RAW_DIR}")
    years = sorted({y for (_, y) in files if a.acs_years is None or y in a.acs_years})
    if not years:
        raise ValueError(f"None of the requested ACS years {a.acs_years} were found. "
                         f"Windows available: {sorted({y for (_, y) in files})}")

    print("ACS files found:")
    any_missing = False
    for y in years:
        have = [t for t in ACS_ROWS if (t, y) in files]
        miss = [t for t in ACS_ROWS if (t, y) not in files]
        any_missing = any_missing or bool(miss)
        print(f"  window {y - 4}-{y}: {', '.join(have)}" + (f"   MISSING: {', '.join(miss)}" if miss else ""))
    ignored = [p.name for p in (data_dir / ACS_RAW_DIR).glob("*.xlsx") if not p.name.startswith("~$")]
    if any_missing and ignored:
        warn(f"{len(ignored)} .xlsx file(s) in {ACS_RAW_DIR} are ignored because only CSV files are read. "
             f"Download the missing tables as CSV.")
    panel = build_acs_panel(files, years)

    geo_ids = tract_ids_from_gpkg(data_dir / TRACT_GPKG)
    if geo_ids is None:
        print(f"\n  NOTE: {TRACT_GPKG} not found, so tracts are not checked against the 2010 tract shapes. "
              f"Run build_clean_aaa_data.py first for that check and for the 255-tract comparison.")
    panel = add_flags(panel, geo_ids)
    panel.to_csv(out / "acs_tract_panel.csv", index=False)

    # ---- summary ----
    print(f"\nPanel: {panel.tract_id.nunique()} tracts x {len(years)} windows = {len(panel)} rows")
    print(panel.groupby("window").agg(tracts=("tract_id", "size"),
                                      commute_ok=("commute_ok", "sum")).to_string())
    n_study = panel[panel.study_set].tract_id.nunique()
    print(f"\nstudy_set (population and housing in every window, positive in {BASE_ACS_YEAR}"
          f"{', in tract shapes' if geo_ids is not None else ''}): {n_study} tracts")
    n_orig = panel[panel.in_original_set].tract_id.nunique()
    print(f"in_original_set (2013 and 2019 only, the notebooks' rule): {n_orig} tracts "
          f"(notebooks report {EXPECTED_ORIGINAL_TRACTS})")
    if geo_ids is not None and n_orig != EXPECTED_ORIGINAL_TRACTS:
        warn(f"Original-rule tract count is {n_orig}, not {EXPECTED_ORIGINAL_TRACTS}. "
             f"Check the ACS files and the tract shapes before trusting new results.")
    if geo_ids is not None:
        for w, n in panel[~panel.in_geometry.astype(bool)].groupby("window").tract_id.nunique().items():
            warn(f"ACS window {w}: {n} tract IDs are not in the 2010 tract shapes "
                 f"(tract boundaries changed?). They will not merge to geometry.")

    print("\nDone." if not WARNINGS else f"\nDone with {len(WARNINGS)} warning(s) -- read them above before using the file.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", type=Path, default=REPO_ROOT / "data", help="raw data folder (default: <repo>/data)")
    ap.add_argument("--out-dir", type=Path, default=None, help="output folder (default: <data-dir>/ACS/cleaned)")
    ap.add_argument("--acs-years", type=int, nargs="+", default=None,
                    help="ACS window END years to include (default: every window found)")
    a = ap.parse_args(argv)
    try:
        return run(a)
    except (FileNotFoundError, KeyError, ValueError, sqlite3.Error) as e:
        print(f"\nERROR: {e.args[0] if isinstance(e, KeyError) and e.args else e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
