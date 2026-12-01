"""
Forgiving loader + validator for the summary CSV a user uploads to the
dashboard.

Pure pandas (no Streamlit import) so it can be unit-tested. The rule of
thumb: problems we can safely fix (odd encoding or delimiter, header
casing, "1,234", yes/no flags, blank counts) are fixed and reported as
warnings; problems we can't fix (empty file, missing columns, no usable
rows) come back as errors with a plain-English explanation of what to do.
Nothing in here raises for bad input — the caller just renders
`ValidationResult.errors` and `.warnings`.
"""

from __future__ import annotations

import difflib
import io
import re
from dataclasses import dataclass, field

import pandas as pd

NAME_COLUMN = "mall_name"
LAT_COLUMN = "latitude"
LON_COLUMN = "longitude"

# Generous bounding box around Singapore — catches swapped, zeroed or
# wrong-country coordinates without rejecting legitimate offshore malls.
LAT_RANGE = (1.1, 1.5)
LON_RANGE = (103.5, 104.1)

# Header names (normalised, see _norm) that are accepted for mall_name.
_NAME_ALIASES = {"mallname", "name", "mall"}

_TRUE_WORDS = {"yes": 1, "y": 1, "true": 1, "t": 1, "no": 0, "n": 0, "false": 0, "f": 0}
_DELIMITERS = [",", ";", "\t", "|"]
_MAX_EXAMPLES = 3


@dataclass
class ValidationResult:
    df: pd.DataFrame | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.df is not None and not self.errors


def _norm(name: str) -> str:
    """Header comparison key: case, spaces and underscores ignored."""
    return re.sub(r"[\s_]+", "", str(name).replace("﻿", "")).lower()


def _examples(names, values=None) -> str:
    """'Nex: "abc", Tampines Mall: "-"' style sample for a warning."""
    names = list(names)
    shown = []
    for i, n in enumerate(names[:_MAX_EXAMPLES]):
        shown.append(f'{n}: "{values[i]}"' if values is not None else str(n))
    more = len(names) - _MAX_EXAMPLES
    return ", ".join(shown) + (f" (+{more} more)" if more > 0 else "")


def _decode(data: bytes) -> tuple[str | None, str | None]:
    """(text, error). utf-8 (with/without BOM) first, then latin-1, which
    accepts any byte and covers files saved by older Excel versions."""
    if b"\x00" in data[:4096]:
        return None, (
            "This doesn't look like a text CSV file (it contains binary data). "
            "If it's an Excel file, use File > Save As > CSV (UTF-8)."
        )
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        return data.decode("latin-1"), None


def _sniff_delimiter(text: str) -> str:
    header = next((ln for ln in text.splitlines() if ln.strip()), "")
    counts = {d: header.count(d) for d in _DELIMITERS}
    best = max(counts, key=counts.get)
    return best if counts[best] > 0 else ","


def _read_table(data: bytes, result: ValidationResult) -> pd.DataFrame | None:
    if not data or not data.strip():
        result.errors.append("The file is empty. Upload a CSV with a header row and one row per mall.")
        return None
    text, err = _decode(data)
    if err:
        result.errors.append(err)
        return None
    sep = _sniff_delimiter(text)
    if sep != ",":
        label = {";": "semicolon", "\t": "tab", "|": "pipe"}[sep]
        result.warnings.append(f"Detected a {label}-separated file and read it accordingly.")
    try:
        # dtype=str: every value is cleaned and converted by us below, so a
        # single "n/a" in a numeric column can't change how the column parses.
        df = pd.read_csv(io.StringIO(text), sep=sep, dtype=str, skip_blank_lines=True)
    except pd.errors.EmptyDataError:
        result.errors.append("The file is empty. Upload a CSV with a header row and one row per mall.")
        return None
    except (pd.errors.ParserError, ValueError) as exc:
        result.errors.append(
            "Couldn't parse this file as a CSV "
            f"({str(exc).splitlines()[0]}). Check that every row has the same "
            "number of columns, or re-export it as CSV (UTF-8)."
        )
        return None
    return df


def _resolve_headers(df: pd.DataFrame, canonical: list[str], result: ValidationResult) -> pd.DataFrame:
    """Strip junk from headers and rename near-misses ('hpm', 'Latitude ',
    'Mall Name') to the canonical names. Also drops the empty 'Unnamed: n'
    columns that trailing commas from Excel create."""
    df.columns = [re.sub(r"\s+", " ", str(c).replace("﻿", "")).strip() for c in df.columns]
    empty_unnamed = [
        c for c in df.columns if c.startswith("Unnamed:") and df[c].isna().all()
    ]
    df = df.drop(columns=empty_unnamed)

    by_norm = {_norm(c): c for c in canonical}
    rename = {}
    for col in df.columns:
        target = by_norm.get(_norm(col))
        if target is None and _norm(col) in _NAME_ALIASES:
            target = NAME_COLUMN
        if target and target != col and target not in df.columns and target not in rename.values():
            rename[col] = target
    if rename:
        df = df.rename(columns=rename)
        result.warnings.append(
            "Renamed column(s): " + ", ".join(f"`{a}` → `{b}`" for a, b in rename.items()) + "."
        )
    return df


def _numeric(series: pd.Series) -> pd.Series:
    """Text -> float, tolerating '1,234', ' 12 ', '45%' and '$3'."""
    cleaned = (
        series.astype("string").str.strip()
        .str.replace(r"[,%$\s]", "", regex=True)
        .replace("", pd.NA)
    )
    return pd.to_numeric(cleaned, errors="coerce").astype("float64")


def _bad_values(raw: pd.Series, parsed: pd.Series) -> pd.Series:
    """Cells that had content but didn't parse as a number."""
    has_text = raw.astype("string").str.strip().fillna("").ne("")
    return (has_text & parsed.isna()).astype(bool)


def load_and_validate_summary(
    data: bytes,
    required_columns: list[str],
    flag_columns: tuple[str, ...] = (),
    optional_numeric: tuple[str, ...] = (),
) -> ValidationResult:
    """Parse and sanity-check an uploaded summary CSV.

    required_columns: every column the app needs, including mall_name,
        latitude and longitude. All but mall_name must be numeric.
    flag_columns: required columns that hold 0/1 flags (yes/no accepted).
    optional_numeric: numeric columns used if present (never an error).
    """
    result = ValidationResult()
    df = _read_table(data, result)
    if df is None:
        return result

    canonical = list(dict.fromkeys([*required_columns, *optional_numeric]))
    df = _resolve_headers(df, canonical, result)

    if len(df.columns) < 2:
        result.errors.append(
            "Only one column was found. The file's delimiter may be unusual — "
            "re-export it as a comma-separated CSV (UTF-8)."
        )
        return result

    # Fall back to treating the first column as the mall name, as the app
    # always has — but only if it plausibly holds names, not numbers.
    if NAME_COLUMN not in df.columns:
        first = df.columns[0]
        if first not in required_columns and _numeric(df[first]).notna().mean() < 0.5:
            df = df.rename(columns={first: NAME_COLUMN})
            result.warnings.append(
                f"No `{NAME_COLUMN}` column found; using the first column (`{first}`) as the mall name."
            )

    missing = [c for c in required_columns if c not in df.columns]
    if missing:
        leftovers = [c for c in df.columns if c not in canonical]
        parts = []
        for col in missing:
            hint = difflib.get_close_matches(col, leftovers, n=1, cutoff=0.6)
            parts.append(f"`{col}`" + (f" (did you mean `{hint[0]}`?)" if hint else ""))
        result.errors.append("This CSV is missing required column(s): " + ", ".join(parts) + ".")
        return result

    if df.empty:
        result.errors.append("The file has a header row but no data rows.")
        return result

    df = df.dropna(how="all").copy()

    # --- mall names ------------------------------------------------------
    names = df[NAME_COLUMN].astype("string").str.strip()
    blank = names.isna() | names.eq("") | names.str.lower().eq("nan")
    if blank.any():
        result.warnings.append(f"Dropped {int(blank.sum())} row(s) with no mall name.")
        df, names = df[~blank].copy(), names[~blank]
    df[NAME_COLUMN] = names.astype(str)
    dupes = df[NAME_COLUMN].duplicated(keep="first")
    if dupes.any():
        result.warnings.append(
            f"Dropped {int(dupes.sum())} duplicate mall row(s), keeping the first of each: "
            + _examples(df.loc[dupes, NAME_COLUMN].unique())
        )
        df = df[~dupes].copy()

    # --- coordinates -----------------------------------------------------
    lat, lon = _numeric(df[LAT_COLUMN]), _numeric(df[LON_COLUMN])
    if lat.median() > 90 and lon.median() < 90:
        lat, lon = lon, lat
        result.warnings.append("`latitude` and `longitude` looked swapped, so they were swapped back.")
    in_range = lat.between(*LAT_RANGE) & lon.between(*LON_RANGE)
    if not in_range.all():
        bad_names = df.loc[~in_range, NAME_COLUMN]
        result.warnings.append(
            f"Dropped {len(bad_names)} mall(s) with missing or non-Singapore coordinates: "
            + _examples(bad_names)
        )
        df, lat, lon = df[in_range].copy(), lat[in_range], lon[in_range]
    df[LAT_COLUMN], df[LON_COLUMN] = lat, lon

    # --- 0/1 flags -------------------------------------------------------
    for col in flag_columns:
        raw = df[col]
        words = raw.astype("string").str.strip().str.lower().map(_TRUE_WORDS)
        parsed = _numeric(raw).fillna(words.astype("float64"))
        bad = _bad_values(raw, parsed)
        if bad.any():
            result.warnings.append(
                f"`{col}`: {int(bad.sum())} value(s) weren't 0/1 or yes/no, treated as 0 — "
                + _examples(df.loc[bad, NAME_COLUMN], raw[bad].tolist())
            )
        multi = parsed.gt(1)
        if multi.any():
            result.warnings.append(f"`{col}`: {int(multi.sum())} value(s) above 1 were treated as 1.")
        df[col] = parsed.fillna(0).gt(0).astype(int)

    # --- count columns ---------------------------------------------------
    skip = {NAME_COLUMN, LAT_COLUMN, LON_COLUMN, *flag_columns}
    count_cols = [c for c in required_columns if c not in skip]
    count_cols += [c for c in optional_numeric if c in df.columns and c not in count_cols]
    for col in count_cols:
        raw = df[col]
        parsed = _numeric(raw)
        bad = _bad_values(raw, parsed)
        negative = parsed.lt(0)
        blanks = int(parsed.isna().sum() - bad.sum())
        if bad.any():
            result.warnings.append(
                f"`{col}`: {int(bad.sum())} non-numeric value(s) treated as 0 — "
                + _examples(df.loc[bad, NAME_COLUMN], raw[bad].tolist())
            )
        if negative.any():
            result.warnings.append(
                f"`{col}`: {int(negative.sum())} negative value(s) treated as 0 — "
                + _examples(df.loc[negative, NAME_COLUMN], raw[negative].tolist())
            )
        if blanks > 0:
            result.warnings.append(f"`{col}`: {blanks} blank value(s) treated as 0.")
        parsed = parsed.mask(negative).fillna(0)
        df[col] = parsed.astype(int) if (parsed % 1 == 0).all() else parsed.astype(float)

    if df.empty:
        result.errors.append("No usable rows were left after cleaning, see the warnings for what was dropped.")
        return result

    result.df = df.reset_index(drop=True)
    return result
