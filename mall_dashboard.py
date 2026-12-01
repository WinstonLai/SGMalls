"""
Mall Amenities Dashboard.

Combines the adjustable satisfy criteria (with a plain amenity-counts
table) and the weighted HPM Index score in one script, in separate tabs
(st.tabs) that share one sidebar (data upload, bike rack distance, satisfy
criteria, filters) and one map at the bottom. The bike rack and HDP outlet
columns are recomputed live from the raw files in _data/.
Tabs render in a single script run rather than as separate pages, so
switching between them can't reset any widget's state.
"""

import json
from pathlib import Path

import altair as alt
import numpy as np
import pandas as pd
import pydeck as pdk
import streamlit as st
from pyproj import Transformer

from csv_validation import load_and_validate_summary
from mall_common import (
    DEFAULT_INCLUDE_BIKE_RACK,
    DEFAULT_INCLUDE_PLAYGROUND,
    DEFAULT_MIN_HDP_OUTLETS,
    DEFAULT_MIN_HPB_EVENTS,
    DEFAULT_MIN_SUPERMARKET,
    compute_satisfy_groups,
    dedupe_hdp_outlets,
    recompute_satisfy,
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
st.set_page_config(page_title="Mall Amenities Dashboard v3", layout="wide")

# Map fill colours (RGBA): the dataviz palette's blue and orange.
MAP_SATISFY_COLOR = [42, 120, 214, 210]
MAP_FAIL_COLOR = [235, 104, 52, 200]

# Every column the tabs, map and scoring read. supermarket_outlet_count is
# optional (the criteria and Cat A adapt when it's absent).
REQUIRED_COLUMNS = [
    "mall_name", "latitude", "longitude", "HPM", "Total",
    "has_bike_rack", "has_playground", "Gym (GeoJSON)", "Gym/Sports (CSV)",
    "Clinic (PHPC)", "Clinic (CHAS)", "HDP Outlet",
    "hpb_event_count", "hpb_session_count", "total_participation",
    "edsh_store_count", "edsh_scan_count_12m",
    "catchment_population", "catchment_seniors",
]


# 0/1 columns (yes/no accepted on upload) and numeric columns that are used
# if present but never required.
FLAG_COLUMNS = ("HPM", "has_bike_rack", "has_playground")
OPTIONAL_NUMERIC_COLUMNS = ("supermarket_outlet_count",)


@st.cache_data
def load_summary(data: bytes):
    """Parses + validates the CSV bytes (see csv_validation.py). Returns a
    ValidationResult — never raises for a bad file; the page below shows its
    errors/warnings instead."""
    return load_and_validate_summary(
        data, REQUIRED_COLUMNS, FLAG_COLUMNS, OPTIONAL_NUMERIC_COLUMNS
    )


# Resolve relative to this script (not a local machine path) so it works
# the same way here and once deployed — _data/LTABicycleRackGEOJSON.geojson
# is committed alongside this file in the repo.
APP_DIR = Path(__file__).resolve().parent
BIKE_RACK_GEOJSON_PATH = APP_DIR / "_data" / "LTABicycleRackGEOJSON.geojson"
FULL_DF_PATH = APP_DIR / "_data" / "full_df.csv"
HDP_CURRENT_PATH = APP_DIR / "_data" / "clean_hdp_FINAL.csv"

_TO_SVY21 = Transformer.from_crs("EPSG:4326", "EPSG:3414", always_xy=True)


@st.cache_data
def load_bike_rack_points(path):
    """Loads raw bike rack point coordinates and projects them to SVY21
    (metres) once. Recomputing has_bike_rack for a new slider value is then
    just a distance check against these cached points, not a re-parse of
    the geojson."""
    with open(path) as f:
        gj = json.load(f)
    lonlat = np.array([feat["geometry"]["coordinates"][:2] for feat in gj["features"]])
    x, y = _TO_SVY21.transform(lonlat[:, 0], lonlat[:, 1])
    return x, y


def compute_has_bike_rack(mall_lon, mall_lat, bike_x, bike_y, distance_m):
    """Recomputes has_bike_rack (0/1) per mall for an arbitrary distance
    threshold, in metres. Equivalent to a buffer + spatial-join against bike
    rack locations, done here as a min-distance check so it's cheap enough
    to run on every slider move."""
    mall_x, mall_y = _TO_SVY21.transform(mall_lon.to_numpy(), mall_lat.to_numpy())
    dx = mall_x[:, None] - bike_x[None, :]
    dy = mall_y[:, None] - bike_y[None, :]
    dist = np.sqrt(dx**2 + dy**2)
    return (dist.min(axis=1) <= distance_m).astype(int)


@st.cache_data
def load_mall_postals(path):
    """(postal, mall_name) pairs from full_df.csv — a mall can have
    multiple postal codes (different entrances/buildings under one mall
    name), so this is a many-postals-to-one-mall table, not a simple
    mall_name -> single-postal lookup. Same shape
    mall_transformation_pipeline.py's malls_for_merge uses. Needed to
    recompute HDP Outlet counts live from a raw postal-code list, the same
    way compute_has_bike_rack() above recomputes bike rack flags live from
    raw coordinates instead of a pre-baked column."""
    df = pd.read_csv(path, dtype={"postal": str})
    df = df.rename(columns={"name": "mall_name"})
    df["mall_name"] = df["mall_name"].astype(str).str.strip()
    df["postal"] = df["postal"].astype(str).str.strip().str.zfill(6)
    return df[["postal", "mall_name"]]


@st.cache_data
def load_hdp_postals(path, postal_column):
    """Raw list of HDP outlet postal codes (one row per distinct outlet —
    repeat listings of an outlet under several categories are collapsed by
    mall_common.dedupe_hdp_outlets) from whichever source CSV is selected,
    zero-padded to 6 digits — Singapore postal codes are always 6 digits,
    and some source files drop leading zeros."""
    df = pd.read_csv(path, dtype=str)
    df[postal_column] = df[postal_column].astype(str).str.strip().str.zfill(6)
    return dedupe_hdp_outlets(df.rename(columns={postal_column: "postal"}))["postal"]


def compute_hdp_outlet_count(mall_postal_pairs, hdp_postals):
    """Counts how many HDP outlet postal codes match any of a mall's
    postal codes — the same exact-match-then-groupby approach
    mall_transformation_pipeline.py's build_amenity_summary() uses for the
    HDP Outlet column, done here so the sidebar toggle below can swap
    sources live instead of needing a full pipeline re-run. Returns a
    Series indexed by mall_name (malls with zero matches are absent, not
    zero — the caller reindexes/fills that)."""
    hdp_df = pd.DataFrame({"postal": hdp_postals})
    mapped = pd.merge(hdp_df, mall_postal_pairs, how="left", on="postal")
    matched = mapped[mapped["mall_name"].notnull()]
    return matched.groupby("mall_name").size()


st.title("🏬 Mall Amenities Dashboard")
st.caption("HDP outlets, gyms, clinics, and bike rack proximity across Singapore malls.")

# ---------------------------------------------------------------------------
# Data source — mall_locations_summary.csv is committed directly in this
# (private) repo, right alongside this script. See
# mall_transformation_pipeline.py in the main repo for how it's produced.
# ---------------------------------------------------------------------------
summary_file = st.file_uploader("Upload CSV", type="csv")
butt = st.checkbox("Use sample data")

DEFAULT_SUMMARY_PATH = APP_DIR / "mall_locations_summary.csv"
if butt:
    if summary_file is not None:
        st.warning("\"Use sample data\" is ticked, so the uploaded file is being ignored.")
    summary_file = DEFAULT_SUMMARY_PATH

if summary_file is None:
    st.info("Upload a CSV to get started.")
    st.stop()

summary_bytes = (
    summary_file.read_bytes() if isinstance(summary_file, Path) else summary_file.getvalue()
)
validation = load_summary(summary_bytes)

if validation.errors:
    for message in validation.errors:
        st.error(message)
    if validation.warnings:
        with st.expander("What was changed before this failed"):
            for message in validation.warnings:
                st.markdown(f"- {message}")
    with st.expander("Expected CSV format"):
        st.markdown(
            "One row per mall, with these columns (see `mall_locations_summary.csv` "
            "for an example):\n\n"
            + ", ".join(f"`{c}`" for c in REQUIRED_COLUMNS)
            + "\n\nOptional: "
            + ", ".join(f"`{c}`" for c in OPTIONAL_NUMERIC_COLUMNS)
            + ". Any `satisfy` column is ignored and recomputed. "
            "Save as CSV (UTF-8) if exporting from Excel."
        )
    st.stop()

summary = validation.df.copy()
if validation.warnings:
    st.warning(
        f"Loaded {len(summary)} malls, but the file needed cleaning. "
        "Check the details below to make sure nothing important changed."
    )
    with st.expander("Data cleaning details"):
        for message in validation.warnings:
            st.markdown(f"- {message}")

# ---------------------------------------------------------------------------
# Bike rack distance (dynamic) — recomputes has_bike_rack + satisfy live.
# Does not change mall_locations_summary.csv on disk in any way — only
# what this dashboard session shows.
# ---------------------------------------------------------------------------
st.sidebar.header("Bike rack proximity")
bike_distance_m = st.sidebar.slider(
    "Bike rack distance threshold (m)", 0, 1000, 200, step=10,
    help="How close a bike rack must be to a mall to count as 'has a bike rack'. "
    "Recomputes has_bike_rack and the satisfy criteria live for this session only."
)
try:
    bike_x, bike_y = load_bike_rack_points(BIKE_RACK_GEOJSON_PATH)
    summary["has_bike_rack"] = compute_has_bike_rack(
        summary["longitude"], summary["latitude"], bike_x, bike_y, bike_distance_m
    )
except FileNotFoundError:
    st.sidebar.warning(
        "Couldn't find LTABicycleRackGEOJSON.geojson in _data — showing "
        "has_bike_rack as-is from the loaded data instead."
    )

# ---------------------------------------------------------------------------
# HDP outlets — recomputes the "HDP Outlet" count per mall live from the
# raw postal-code list, the same way the bike rack section above recomputes
# has_bike_rack. Does not change mall_locations_summary.csv on disk in any
# way — only what this dashboard session shows.
#
# Tampines 1's postal used to be wrong (529540) and was patched here with a
# hardcoded override. The fix now lives upstream instead, in openv5.py's own
# manual-override dict (same place every other multi-postal/bad-geocode mall
# is corrected) — full_df.csv already reflects the corrected postal (529536),
# so no special-casing is needed at this layer anymore.
# ---------------------------------------------------------------------------
try:
    mall_postal_pairs = load_mall_postals(FULL_DF_PATH)
    hdp_postals = load_hdp_postals(HDP_CURRENT_PATH, "postal")
    hdp_counts_by_mall = compute_hdp_outlet_count(mall_postal_pairs, hdp_postals)
    # Only malls full_df.csv knows about get the live count; any other mall
    # in an uploaded CSV keeps its own HDP Outlet value instead of a
    # misleading 0.
    known_malls = summary["mall_name"].isin(mall_postal_pairs["mall_name"])
    live_hdp = summary["mall_name"].map(hdp_counts_by_mall).fillna(0).astype(int)
    summary["HDP Outlet"] = live_hdp.where(known_malls, summary["HDP Outlet"])
    if not known_malls.all():
        st.sidebar.warning(
            f"{int((~known_malls).sum())} mall(s) in this CSV aren't in _data/full_df.csv, "
            "so they keep the HDP Outlet value from the CSV instead of a live count."
        )
except FileNotFoundError:
    st.sidebar.warning(
        "Couldn't find full_df.csv or the HDP postal source file in "
        "_data — showing HDP Outlet as-is from the loaded data instead."
    )

# ---------------------------------------------------------------------------
# Satisfy criteria (configurable) — see recompute_satisfy() above for exactly
# how these combine.
# ---------------------------------------------------------------------------
st.sidebar.header("Satisfy criteria")

if "satisfy_include_bike_rack" not in st.session_state:
    st.session_state["satisfy_include_bike_rack"] = DEFAULT_INCLUDE_BIKE_RACK
if "satisfy_include_playground" not in st.session_state:
    st.session_state["satisfy_include_playground"] = DEFAULT_INCLUDE_PLAYGROUND
if "satisfy_min_hpb" not in st.session_state:
    st.session_state["satisfy_min_hpb"] = DEFAULT_MIN_HPB_EVENTS
if "satisfy_min_hdp" not in st.session_state:
    st.session_state["satisfy_min_hdp"] = DEFAULT_MIN_HDP_OUTLETS
if "satisfy_min_supermarket" not in st.session_state:
    st.session_state["satisfy_min_supermarket"] = DEFAULT_MIN_SUPERMARKET

def _reset_satisfy_criteria():
    st.session_state["satisfy_include_bike_rack"] = DEFAULT_INCLUDE_BIKE_RACK
    st.session_state["satisfy_include_playground"] = DEFAULT_INCLUDE_PLAYGROUND
    st.session_state["satisfy_min_hpb"] = DEFAULT_MIN_HPB_EVENTS
    st.session_state["satisfy_min_hdp"] = DEFAULT_MIN_HDP_OUTLETS
    st.session_state["satisfy_min_supermarket"] = DEFAULT_MIN_SUPERMARKET

st.sidebar.button("Reset to default criteria", on_click=_reset_satisfy_criteria)

satisfy_include_bike_rack = st.sidebar.checkbox(
    "Bike rack nearby counts", key="satisfy_include_bike_rack"
)
satisfy_include_playground = st.sidebar.checkbox(
    "Playground counts", key="satisfy_include_playground"
)
satisfy_min_hpb = st.sidebar.slider(
    "Minimum HPB events", 0, 10, key="satisfy_min_hpb"
)

has_supermarket_data = "supermarket_outlet_count" in summary.columns
satisfy_min_hdp = st.sidebar.slider(
    "Minimum HDP outlets", 0, 10, key="satisfy_min_hdp"
)
if has_supermarket_data:
    satisfy_min_supermarket = st.sidebar.slider(
        "Minimum supermarkets", 0, 5, key="satisfy_min_supermarket"
    )
else:
    satisfy_min_supermarket = DEFAULT_MIN_SUPERMARKET
    st.sidebar.caption(
        "(Supermarket count isn't available in the loaded data, so only "
        "HDP outlets count here.)"
    )

# Recomputed regardless of whether the bike geojson loaded above —
# if it failed, has_bike_rack just falls back to whatever was already in the
# loaded CSV, and satisfy still reflects the criteria chosen below.
summary["satisfy"] = recompute_satisfy(
    summary,
    include_bike_rack=satisfy_include_bike_rack,
    include_playground=satisfy_include_playground,
    min_hpb_events=satisfy_min_hpb,
    min_hdp_outlets=satisfy_min_hdp,
    min_supermarket=satisfy_min_supermarket,
)

def _describe_satisfy_criteria():
    active_living_parts = []
    if satisfy_include_bike_rack:
        active_living_parts.append("a bike rack nearby")
    if satisfy_include_playground:
        active_living_parts.append("a playground")
    lines = []
    if active_living_parts:
        lines.append(", or ".join(active_living_parts))
    lines.append(f"At least {satisfy_min_hpb} HPB event{'s' if satisfy_min_hpb != 1 else ''}")
    if has_supermarket_data:
        lines.append(f"At least {satisfy_min_hdp} HDP outlet{'s' if satisfy_min_hdp != 1 else ''}")
        lines.append(
            f"At least {satisfy_min_supermarket} supermarket{'s' if satisfy_min_supermarket != 1 else ''}"
        )
    else:
        lines.append(
            f"At least {satisfy_min_hdp} HDP (Healthier Dining Programme) "
            f"outlet{'s' if satisfy_min_hdp != 1 else ''}"
        )
    return lines

# ---------------------------------------------------------------------------
# Sidebar filters
# ---------------------------------------------------------------------------
st.sidebar.header("Filters")
search = st.sidebar.text_input("Search mall name")
current_hpm_only = st.sidebar.checkbox("Show current HPMs")
satisfy_current = st.sidebar.checkbox("Show malls that satisfy current HPM criteria")
_criteria_lines = "".join(f" \n - {line}" for line in _describe_satisfy_criteria())
st.sidebar.info(f"To satisfy current HPM criteria, the mall must meet ALL of the following (each can be met in more than one way):{_criteria_lines} \n\n"
"Note: NOT ALL data are available, so current HPM malls might show up as not satisfying current HPM criteria.")

filtered = summary.copy()
if search:
    filtered = filtered[filtered["mall_name"].str.contains(search, case=False, na=False)]
if current_hpm_only:
    filtered = filtered[filtered["HPM"] == 1]
if satisfy_current:
    filtered = filtered[filtered["satisfy"] == 1]

# ---------------------------------------------------------------------------
# KPIs — shared across both tabs below
# ---------------------------------------------------------------------------
col1, col2, col3, col4 = st.columns(4)
col1.metric("Malls shown", len(filtered))
col2.metric("Current HPM Malls", len(filtered[filtered["HPM"] == 1]))
col3.metric("Malls satisfying criteria", int(filtered["satisfy"].sum()))
col4.metric(
    "% satisfying criteria",
    f"{(filtered['satisfy'].mean() * 100 if len(filtered) else 0):.0f}%",
)

# ---------------------------------------------------------------------------
# Tabs — the two things that used to be separate scripts. Everything above
# this point (data load, criteria, filters, KPIs) and the map below it are
# shared by both.
# ---------------------------------------------------------------------------
st.divider()
tab_criteria, tab_score = st.tabs(["Criteria table", "Weighted HPM Index"])

with tab_criteria:
    st.subheader("Malls matching current HPM criteria")
    st.caption(
        "Raw amenity counts that feed into the satisfy criteria above — no "
        "composite scoring here, see the Weighted HPM Index tab for that."
    )
    table_df = filtered.sort_values(["satisfy", "mall_name"], ascending=[False, True])
    table_cols = [
        "mall_name", "HPM", "satisfy", "has_bike_rack", "has_playground",
        "Gym/Sports (CSV)", "Gym (GeoJSON)", "hpb_event_count", "HDP Outlet",
    ]
    if "supermarket_outlet_count" in table_df.columns:
        table_cols.append("supermarket_outlet_count")
    st.dataframe(
        table_df[table_cols].rename(columns={"satisfy": "Satisfies criteria"}),
        width="stretch",
        hide_index=True,
    )

    # -----------------------------------------------------------------
    # Current HPM malls that DON'T satisfy the criteria above — built from
    # the full (unfiltered-by-checkbox) summary, not `filtered`, since the
    # "Show current HPMs" / "Show malls that satisfy..." sidebar checkboxes
    # would otherwise hide exactly the malls this section exists to show.
    # The search box still applies, for consistency with the rest of the
    # page. Uses compute_satisfy_groups() so the failing group(s) can be
    # called out per mall rather than just showing a single satisfy flag.
    # -----------------------------------------------------------------
    st.divider()
    st.subheader("Current HPM malls not satisfying criteria")
    st.caption(
        "Current HPM malls (HPM == 1) that don't meet the satisfy criteria "
        "above, given the current thresholds. Ignores the \"Show current "
        "HPMs\" / \"Show malls that satisfy...\" filters (those would "
        "otherwise hide this exact set) but still respects the search box."
    )

    hpm_gap = summary[(summary["HPM"] == 1) & (summary["satisfy"] == 0)].copy()
    if search:
        hpm_gap = hpm_gap[hpm_gap["mall_name"].str.contains(search, case=False, na=False)]

    st.metric("Current HPM malls not satisfying criteria", len(hpm_gap))

    if hpm_gap.empty:
        st.success("Every current HPM mall satisfies the current criteria.")
    else:
        active_living_ok, events_ok, hdp_ok, supermarket_ok = compute_satisfy_groups(
            hpm_gap,
            include_bike_rack=satisfy_include_bike_rack,
            include_playground=satisfy_include_playground,
            min_hpb_events=satisfy_min_hpb,
            min_hdp_outlets=satisfy_min_hdp,
            min_supermarket=satisfy_min_supermarket,
        )
        hpm_gap["Active living OK"] = active_living_ok
        hpm_gap["HPB events OK"] = events_ok
        hpm_gap["HDP outlets OK"] = hdp_ok

        gap_cols = [
            "mall_name", "Active living OK", "HPB events OK", "HDP outlets OK",
            "has_bike_rack", "has_playground", "hpb_event_count", "HDP Outlet",
        ]
        if "supermarket_outlet_count" in hpm_gap.columns:
            hpm_gap["Supermarket OK"] = supermarket_ok
            gap_cols.insert(4, "Supermarket OK")
            gap_cols.append("supermarket_outlet_count")

        st.dataframe(
            hpm_gap[gap_cols].sort_values("mall_name"),
            width="stretch",
            hide_index=True,
        )
        st.caption(
            "A False in any of the \"OK\" columns is the group that mall is "
            "failing — see recompute_satisfy() / compute_satisfy_groups() "
            "for exactly how each is defined."
        )

with tab_score:
    st.subheader("Proposed HPM Index")
    st.caption(
        "Cat A: HDP outlets" + (" + supermarkets" if "supermarket_outlet_count" in filtered.columns else "") + ". "
        "Cat B: bike racks + playgrounds + gyms/sports facilities (GeoJSON + CSV). "
        "Cat C: HPB event/session counts, total participation, and H365 (EDSH store "
        "count + 12-month scans). "
        "Cat D: CHAS + PHPC clinics. "
        "Cat E: catchment population + catchment seniors."
    )
    st.latex(r"""
    \text{HPM Index} =
    \left( \bar{r}_A \times Weight_A \right) +
    \left( \bar{r}_B \times Weight_B \right) +
    \left( \bar{r}_C \times Weight_C \right) +
    \left( \bar{r}_D \times Weight_D \right) +
    \left( \bar{r}_E \times Weight_E \right)
    """)
    st.caption(
        "Each Cat's r̄ (\"r-bar\") is the average, across that category's own "
        "fields, of (that field's value ÷ its own max across all malls) — so "
        "every field counts equally toward its category regardless of raw "
        "scale (e.g. Cat C's edsh_scan_count_12m, which can run into the "
        "thousands, no longer drowns out hpb_event_count, which is usually "
        "single digits), before the category's weight is applied."
    )
    st.space("medium")

    scored = filtered.copy()

    # Each category sums the raw columns that feed it (see the caption above);
    # Cat A optionally folds in supermarket_outlet_count when that column is loaded,
    # same as the satisfy criteria's retail/dining group.
    _cat_a_cols = ["HDP Outlet"] + (["supermarket_outlet_count"] if "supermarket_outlet_count" in scored.columns else [])
    CATEGORY_DEFS = [
        ("a", "Cat A: Healthy Dining Ecosystem", _cat_a_cols),
        ("b", "Cat B: Active Living Infrastructure", ["has_bike_rack", "has_playground", "Gym (GeoJSON)", "Gym/Sports (CSV)"]),
        ("c", "Cat C: HPB & H365 Engagement", ["hpb_event_count", "hpb_session_count", "total_participation", "edsh_store_count", "edsh_scan_count_12m"]),
        ("d", "Cat D: Healthcare Ecosystem", ["Clinic (PHPC)", "Clinic (CHAS)"]),
        ("e", "Cat E: Population Demographics", ["catchment_population", "catchment_seniors"]),
    ]
    # Colours are the dataviz skill's validated categorical palette, slots
    # 1-5 in fixed order (never cycled): blue, orange, aqua, yellow, magenta.
    CATEGORY_COLORS = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4"]

    # Normalize each field to 0-1 (value / that field's own max across all
    # malls) BEFORE combining anything, then average the normalized fields
    # within each category. That average is already a 0-1 ratio, so no
    # further per-category max-normalization step is needed before
    # weighting — unlike summing the raw fields first (the previous
    # approach), where a category could be dominated by whichever field
    # happened to have the largest raw scale. The max comes from `summary`
    # (every mall), not `filtered`, so search/HPM filters don't move scores.
    for key, _label, cols in CATEGORY_DEFS:
        normalized_fields = pd.DataFrame({
            col: scored[col] / max(summary[col].max(), 1) for col in cols
        })
        scored[f"cat_{key}_ratio"] = normalized_fields.mean(axis=1)

    # Sliders with callbacks — every category's weight key defaults once,
    # then _rebalance_weights() keeps all of them summing to 100 regardless
    # of how many categories there are (generalizes the old hardcoded
    # pairwise 3-category rebalance to N categories).
    DEFAULT_WEIGHTS = {"a": 25, "b": 20, "c": 20, "d": 20, "e": 15}  # sums to 100
    weight_keys = [f"w_cat_{key}" for key, _label, _cols in CATEGORY_DEFS]
    for key, default in DEFAULT_WEIGHTS.items():
        wkey = f"w_cat_{key}"
        if wkey not in st.session_state:
            st.session_state[wkey] = default

    def _rebalance_weights(changed_key):
        """Whatever slider the user just moved keeps its new value; the
        remainder (100 - changed) is redistributed across the other
        sliders in proportion to their current relative weights (or split
        evenly if those are all currently zero). Largest-remainder rounding
        hands out the leftover points, so every slider stays >= 0 and the
        total is always exactly 100."""
        rem = 100 - st.session_state[changed_key]
        other_keys = [k for k in weight_keys if k != changed_key]
        other_sum = sum(st.session_state[k] for k in other_keys)
        if other_sum > 0:
            raw = {k: rem * st.session_state[k] / other_sum for k in other_keys}
        else:
            raw = {k: rem / len(other_keys) for k in other_keys}
        shares = {k: int(raw[k]) for k in other_keys}
        leftover = rem - sum(shares.values())
        for k in sorted(other_keys, key=lambda k: raw[k] - shares[k], reverse=True)[:leftover]:
            shares[k] += 1
        for k, share in shares.items():
            st.session_state[k] = share

    def _make_on_change(key):
        return lambda: _rebalance_weights(key)

    weight_cols = st.columns(len(CATEGORY_DEFS))
    weights = {}
    for col, (key, label, _cols) in zip(weight_cols, CATEGORY_DEFS):
        wkey = f"w_cat_{key}"
        weights[key] = col.slider(f"{label} (%)", 0, 100, key=wkey, on_change=_make_on_change(wkey))

    for key, _label, _cols in CATEGORY_DEFS:
        scored[f"cat_{key}_score"] = scored[f"cat_{key}_ratio"] * weights[key]

    score_cols = [f"cat_{key}_score" for key, _label, _cols in CATEGORY_DEFS]
    scored["readiness_score"] = scored[score_cols].sum(axis=1)

    score_top_n = st.slider("Show top N by HPM Index", 5, 50, 15, key="score_top_n")
    top_scored = scored.sort_values("readiness_score", ascending=False).head(score_top_n)

    top_scored_long = top_scored.melt(
        id_vars=["mall_name", "readiness_score"],
        value_vars=score_cols,
        var_name="category",
        value_name="score_contribution"
    )

    category_labels = {f"cat_{key}_score": label for key, label, _cols in CATEGORY_DEFS}
    category_order = [label for _key, label, _cols in CATEGORY_DEFS]
    top_scored_long["category"] = top_scored_long["category"].map(category_labels)

    score_chart = (
        alt.Chart(top_scored_long)
        .mark_bar()
        .encode(
            x=alt.X("mall_name:N", sort=top_scored["mall_name"].tolist(), title="Mall"),
            y=alt.Y("score_contribution:Q", title="HPM Index (0-100)"),
            color=alt.Color(
                "category:N",
                title="Category Component",
                scale=alt.Scale(
                    domain=category_order,
                    range=CATEGORY_COLORS
                )
            ),
            tooltip=[
                alt.Tooltip("mall_name:N", title="Mall"),
                alt.Tooltip("category:N", title="Category"),
                alt.Tooltip("score_contribution:Q", title="Category Score", format=".1f"),
                alt.Tooltip("readiness_score:Q", title="HPM Index", format=".1f")
            ]
        )
    )

    st.altair_chart(score_chart, width="stretch")

    score_table_rename = {"readiness_score": "HPM Index"}
    score_table_rename.update({f"cat_{key}_score": f"Cat {key.upper()} Score" for key, _label, _cols in CATEGORY_DEFS})
    st.dataframe(
        top_scored[["mall_name", "readiness_score"] + score_cols + ["HPM"]].rename(columns=score_table_rename),
        width="stretch",
        hide_index=True,
    )

# ---------------------------------------------------------------------------
# Map — every mall in view, sized/coloured by criteria & HPM status. Shared
# by both tabs above (identical in both source scripts), so it lives here
# once rather than being duplicated per tab.
# ---------------------------------------------------------------------------
st.divider()
st.subheader("Malls map")
map_df = filtered.dropna(subset=["latitude", "longitude"]).copy()

if map_df.empty:
    st.info("No malls with coordinates in the current filter.")
else:
    size_col, _ = st.columns(2)
    size = size_col.slider("Size slider", 0, 1000, 330, key="map_size")
    map_df["radius"] = size
    # Blue vs orange (colour-blind safe, same palette as the HPM Index chart);
    # the tooltip repeats the status in words so colour isn't the only cue.
    map_df["color"] = map_df["satisfy"].apply(
        lambda satisfy: MAP_SATISFY_COLOR if satisfy else MAP_FAIL_COLOR
    )
    map_df["line_color"] = map_df["HPM"].apply(lambda hpm: [20, 20, 20, 255] if hpm == 1 else [0, 0, 0, 0])
    map_df["line_width"] = map_df["HPM"].apply(lambda hpm: 40 if hpm == 1 else 0)
    # Tooltip fields get plain names (no spaces) so the {field} templates resolve.
    map_df["tip_satisfy"] = map_df["satisfy"].map({1: "Yes", 0: "No"})
    map_df["tip_hpm"] = map_df["HPM"].map({1: "Yes", 0: "No"})
    map_df["tip_bike"] = map_df["has_bike_rack"].map({1: "Yes", 0: "No"})
    map_df["tip_playground"] = map_df["has_playground"].map({1: "Yes", 0: "No"})
    map_df["tip_hdp"] = map_df["HDP Outlet"]
    map_df["tip_hpb"] = map_df["hpb_event_count"]

    layer = pdk.Layer(
        "ScatterplotLayer",
        data=map_df,
        get_position="[longitude, latitude]",
        get_radius="radius",
        get_fill_color="color",
        get_line_color="line_color",
        get_line_width="line_width",
        stroked=True,
        pickable=True,
    )
    view_state = pdk.ViewState(
        latitude=map_df["latitude"].mean(),
        longitude=map_df["longitude"].mean(),
        zoom=10.5,
    )
    tooltip = {
        "text": "{mall_name}\nSatisfies criteria: {tip_satisfy}\nCurrent HPM: {tip_hpm}\n"
        "Bike rack nearby: {tip_bike}\nPlayground: {tip_playground}\n"
        "HDP outlets: {tip_hdp}\nHPB events: {tip_hpb}\nTotal amenities: {Total}"
    }
    st.pydeck_chart(
        pdk.Deck(layers=[layer], initial_view_state=view_state, tooltip=tooltip),
        width="stretch"
    )
    st.caption(
        ":blue[Blue] = satisfies current HPM criteria, :orange[Orange] = does not satisfy current HPM criteria. "
        "A dark ring = current HPM mall. Hover a mall for its status and counts."
    )
