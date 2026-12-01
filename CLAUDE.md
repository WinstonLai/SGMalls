# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```
pip install -r requirements.txt            # dashboard deps
pip install -r requirements-pipeline.txt   # pipeline deps (includes the above, adds geopandas etc.)

streamlit run mall_dashboard.py            # dashboard
python mall_transformation_pipeline.py     # rebuild mall_locations_summary.csv (-v dumps DataFrames)

pip install pytest
pytest                                     # all tests
pytest tests/test_csv_validation.py::test_yes_no_flags   # single test
```

There is no linter or formatter configured. Only `csv_validation.py` has tests; the dashboard and pipeline are checked by running them (the sample CSV should load with no warnings).

## Architecture

Two entry points share one logic module and one data directory:

```
openv5.py (NOT in repo) -> _data/full_df.csv
_data/*  -> mall_transformation_pipeline.py -> mall_locations_summary.csv -> mall_dashboard.py
```

- **`mall_transformation_pipeline.py`**: batch script that joins every amenity source in `_data/` onto the mall list and merges `datamart_summary.csv`. It writes `mall_locations_summary.csv`, which is also the dashboard's sample data. Failures there are `log` messages or plain tracebacks; there is no input validation.
- **`mall_dashboard.py`**: one Streamlit script. The tabs (`st.tabs`), the sidebar and the map all render in a single run, so widget state is shared and never reset by switching tabs. Keep it that way rather than moving to multipage.
- **`mall_common.py`**: the `satisfy` rule (`compute_satisfy_groups` / `recompute_satisfy`), its default thresholds and HDP outlet de-duplication. Both entry points import it so the committed CSV's `satisfy` always equals the dashboard's default. Change the rule here, never in one caller.
- **`csv_validation.py`**: cleans and validates user uploads for the dashboard. It has no Streamlit import and never raises on bad input; it returns a `ValidationResult` with `errors` (fatal) and `warnings` (auto-fixed or dropped). `REQUIRED_COLUMNS`, `FLAG_COLUMNS` and `OPTIONAL_NUMERIC_COLUMNS` live in `mall_dashboard.py`. If you add a column the dashboard reads, add it there, or uploads without it will crash later instead of getting a clear error.

### Things that aren't obvious from one file

- **The dashboard overrides some CSV columns live.** After load it recomputes `has_bike_rack` (distance slider, against the raw bike rack GeoJSON) and `HDP Outlet` (from `_data/full_df.csv` + `_data/clean_hdp_FINAL.csv`), then always recomputes `satisfy`. A `satisfy` column in an upload is ignored. Malls not in `full_df.csv` keep their uploaded `HDP Outlet` value.
- **`_data/` is read at runtime by the dashboard.** If those files are missing it falls back to the uploaded CSV's values with a sidebar warning, so it can look fine while using stale numbers.
- **`openv5.py` (the OneMap geocoder that produces `full_df.csv`) is not in this repo.** Fix bad `full_df.csv` rows by hand, and re-apply the manual corrections listed in the README Notes if it is ever regenerated.
- **Postal codes** are always zero-padded 6-character strings. Read them with `dtype=str` or leading zeros are lost, as in `clinic_df.csv`.
- **Bike racks** are matched by distance (SVY21 / EPSG:3414 projection), not by postal code. The pipeline uses a 200 m buffer (`X_METERS`) and the dashboard slider defaults to 200.
- **`satisfy` treats NaN counts as failing** their group, and the supermarket check is skipped when `supermarket_outlet_count` is absent. Uploads are cleaned so counts become 0 rather than NaN.

The README holds the `_data/` source table, the gym and HDP counting rules, and the weighted HPM Index description. Keep it in sync when behaviour changes.
