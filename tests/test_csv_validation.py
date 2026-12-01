import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from csv_validation import load_and_validate_summary  # noqa: E402

REQUIRED = [
    "mall_name", "latitude", "longitude", "HPM", "Total",
    "has_bike_rack", "has_playground", "HDP Outlet",
]
FLAGS = ("HPM", "has_bike_rack", "has_playground")
OPTIONAL = ("supermarket_outlet_count",)
HEADER = "mall_name,latitude,longitude,HPM,Total,has_bike_rack,has_playground,HDP Outlet"
SAMPLE_CSV = Path(__file__).resolve().parent.parent / "mall_locations_summary.csv"


def load(text, **kw):
    data = text if isinstance(text, bytes) else text.encode("utf-8")
    return load_and_validate_summary(data, REQUIRED, FLAGS, OPTIONAL, **kw)


def rows(*lines):
    return "\n".join([HEADER, *lines]) + "\n"


GOOD = rows("Nex,1.35,103.87,1,36,1,1,32", "Jem,1.333,103.74,0,20,0,1,5")


def test_clean_file_has_no_errors_or_warnings():
    r = load(GOOD)
    assert r.ok and r.errors == [] and r.warnings == []
    assert list(r.df["mall_name"]) == ["Nex", "Jem"]
    assert r.df["Total"].dtype.kind == "i"


def test_shipped_sample_csv_is_clean():
    from csv_validation import load_and_validate_summary as f

    required = REQUIRED + [
        "Gym (GeoJSON)", "Gym/Sports (CSV)", "Clinic (PHPC)", "Clinic (CHAS)",
        "hpb_event_count", "hpb_session_count", "total_participation",
        "edsh_store_count", "edsh_scan_count_12m", "catchment_population",
        "catchment_seniors",
    ]
    r = f(SAMPLE_CSV.read_bytes(), required, FLAGS, OPTIONAL)
    assert r.errors == [] and r.warnings == []
    assert len(r.df) == 186


@pytest.mark.parametrize("data", [b"", b"   \n\n", b"\xef\xbb\xbf"])
def test_empty_file_is_error(data):
    r = load(data)
    assert not r.ok and "empty" in r.errors[0].lower()


def test_header_only_is_error():
    r = load(HEADER + "\n")
    assert not r.ok and "no data rows" in r.errors[0]


def test_single_column_is_error():
    r = load("mall_name\nNex\nJem\n")
    assert not r.ok and "one column" in r.errors[0].lower()


def test_binary_file_is_error():
    r = load(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    assert not r.ok and "binary" in r.errors[0]


def test_ragged_rows_are_error_not_exception():
    r = load(HEADER + "\nNex,1.35,103.87,1,36,1,1,32,9,9,9\nJem,1.3\n")
    # Either parsed leniently or reported — it must never raise.
    assert r.ok or r.errors


def test_utf8_bom_and_latin1():
    assert load(b"\xef\xbb\xbf" + GOOD.encode()).ok
    latin = rows("Caf\xe9 Mall,1.35,103.87,1,36,1,1,32").encode("latin-1")
    r = load(latin)
    assert r.ok and r.df["mall_name"][0] == "Caf\xe9 Mall"


def test_semicolon_delimited():
    r = load(GOOD.replace(",", ";"))
    assert r.ok and len(r.df) == 2
    assert any("semicolon" in w for w in r.warnings)


def test_header_case_and_spacing_renamed():
    text = GOOD.replace("HPM", " hpm ").replace("mall_name", "Mall Name")
    r = load(text)
    assert r.ok and "HPM" in r.df.columns and "mall_name" in r.df.columns
    assert any("Renamed" in w for w in r.warnings)


def test_first_column_used_as_name_when_unlabelled():
    r = load(GOOD.replace("mall_name", "Shopping Centre"))
    assert r.ok
    assert any("first column" in w for w in r.warnings)


def test_missing_column_error_with_hint():
    r = load(GOOD.replace("HDP Outlet", "HDP Outlets"))
    # "HDP Outlets" normalises to nothing canonical -> missing + did-you-mean
    assert not r.ok
    assert "`HDP Outlet`" in r.errors[0] and "did you mean `HDP Outlets`" in r.errors[0]


def test_text_in_numeric_column_becomes_zero_with_example():
    r = load(rows("Nex,1.35,103.87,1,abc,1,1,32", "Jem,1.333,103.74,0,20,0,1,5"))
    assert r.ok and r.df["Total"].tolist() == [0, 20]
    assert any("`Total`" in w and "Nex" in w and "abc" in w for w in r.warnings)


def test_thousands_separator_and_blank_counts():
    r = load(rows('Nex,1.35,103.87,1,"1,234",1,1,', "Jem,1.333,103.74,0,20,0,1,5"))
    assert r.ok and r.df["Total"][0] == 1234
    assert r.df["HDP Outlet"][0] == 0
    assert any("blank" in w and "HDP Outlet" in w for w in r.warnings)


def test_negative_counts_become_zero():
    r = load(rows("Nex,1.35,103.87,1,-4,1,1,32"))
    assert r.ok and r.df["Total"][0] == 0
    assert any("negative" in w for w in r.warnings)


def test_out_of_range_and_missing_coordinates_dropped():
    r = load(rows(
        "Nex,1.35,103.87,1,36,1,1,32",
        "Far,51.5,-0.1,1,36,1,1,32",
        "Blank,,,1,36,1,1,32",
    ))
    assert r.ok and r.df["mall_name"].tolist() == ["Nex"]
    assert any("Dropped 2 mall(s)" in w and "Far" in w for w in r.warnings)


def test_swapped_lat_lon_are_fixed():
    r = load(rows("Nex,103.87,1.35,1,36,1,1,32", "Jem,103.74,1.333,0,20,0,1,5"))
    assert r.ok and r.df["latitude"][0] == pytest.approx(1.35)
    assert any("swapped" in w for w in r.warnings)


def test_duplicate_and_blank_names():
    r = load(rows(
        "Nex,1.35,103.87,1,36,1,1,32",
        "Nex,1.35,103.87,1,99,1,1,32",
        ",1.30,103.80,1,10,1,1,2",
    ))
    assert r.ok and len(r.df) == 1 and r.df["Total"][0] == 36
    assert any("duplicate" in w for w in r.warnings)
    assert any("no mall name" in w for w in r.warnings)


def test_names_are_stripped_and_trailing_empty_rows_ignored():
    r = load(rows("  Nex  ,1.35,103.87,1,36,1,1,32", ",,,,,,,", ",,,,,,,"))
    assert r.ok and r.df["mall_name"].tolist() == ["Nex"]


def test_yes_no_flags():
    r = load(rows("Nex,1.35,103.87,Yes,36,no,TRUE,32", "Jem,1.333,103.74,maybe,20,0,2,5"))
    assert r.ok
    assert r.df["HPM"].tolist() == [1, 0]
    assert r.df["has_bike_rack"].tolist() == [0, 0]
    assert r.df["has_playground"].tolist() == [1, 1]
    assert any("`HPM`" in w and "maybe" in w for w in r.warnings)
    assert any("above 1" in w for w in r.warnings)


def test_optional_column_is_coerced_when_present_and_ok_when_absent():
    assert load(GOOD).ok
    text = GOOD.replace("HDP Outlet", "HDP Outlet,supermarket_outlet_count")
    text = text.replace(",32", ",32,x").replace(",5\n", ",5,3\n")
    r = load(text)
    assert r.ok and r.df["supermarket_outlet_count"].tolist() == [0, 3]


def test_all_rows_dropped_is_error():
    r = load(rows("Far,51.5,-0.1,1,36,1,1,32"))
    assert not r.ok and "No usable rows" in r.errors[0]
    assert r.warnings  # explains what was dropped
