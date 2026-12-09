"""Header normalisation: make every Kotak export shape look like one shape.

Two shapes arrive in practice, and they disagree about which column holds the
date and which holds the time.

  Shape A -- the processed sheet the original scripts were written for:
      Call_connect_time   a DATE    2026-06-02
      Call_time           a TIME    18:11:27

  Shape B -- the raw ADO export, where the roles are split differently:
      Call_connect_time   a TIME    18:08:52
      <a date column>     a DATE    2026-06-02

In Shape B the date column has been spelled differently in every file seen so
far -- `date` (TW_June_ADO), `Call date` (CC_June_ADO), `Call_dates`
(Kotak Tw With Link Aug_2026) -- and sometimes there is no `Call_time` at all.
Matching on names alone would break again on the next export, so columns are
classified by what they CONTAIN; names only break ties.

  Shape C -- the raw Ozonetel dialer CDR (Kotak PL CDR): every column has its
      own name (`Recording URL`, `Caller No`, `UUI`, `Call Date`, `Start Time`)
      and is renamed first; see _from_cdr.

`normalize` rewrites Shape B and C frames into Shape A. Everything downstream
(naming, fill, download) only ever sees Shape A and needs no changes. It is
applied in sheets.load(), so all three routes get it.
"""

import pandas as pd

from .naming import as_text, is_time_only

DATE = "date"
TIME = "time"

CANONICAL_DATE_COLUMN = "Call_connect_time"
CANONICAL_TIME_COLUMN = "Call_time"

# When several columns qualify, prefer these names in this order.
#
# The time order matters. In the raw ADO export BOTH Call_connect_time
# (18:08:52) and Call_time (18:11:27) hold a time, and the processed sheet took
# its filename time from Call_time -- so Call_time must win to keep filenames
# byte-identical to the ones already delivered to the bank.
_TIME_PREFERENCE = ["Call_time", "Call_connect_time", "Start Time", "Call end time"]
_DATE_PREFERENCE = [
    "Call_connect_time",
    "Call_dates",
    "Call date",
    "Call_date",
    "date",
]

# Enough rows to tell a date column from a phone number, cheap on a 18k sheet.
_SAMPLE = 200


def classify(series):
    """Return DATE, TIME, or None for what a column actually holds."""
    # Numeric columns are excluded before anything else: pandas will happily
    # read an int64 phone number as epoch nanoseconds and call it a date.
    if pd.api.types.is_numeric_dtype(series):
        return None

    values = series.dropna().head(_SAMPLE)
    if values.empty:
        return None

    if all(is_time_only(v) for v in values):
        return TIME

    try:
        parsed = pd.to_datetime(values, errors="coerce", format="mixed")
    except (ValueError, TypeError):
        return None

    # Every sampled value must parse, so a text column with one date-like cell
    # is not mistaken for the date column.
    return DATE if parsed.notna().all() else None


def parse_dates(series):
    """Turn a text date column into datetimes, choosing DD-MM or MM-DD per file.

    Older exports wrote MM-DD-YYYY, newer ones DD-MM-YYYY, and 03-09-2026 is
    valid either way. A sheet covers one month, so the reading that parses the
    most rows into the fewest months wins; a tie keeps month-first, the old
    behaviour. Columns Excel already stored as dates are returned untouched.
    """
    if not (pd.api.types.is_object_dtype(series)
            or pd.api.types.is_string_dtype(series)):
        return series

    def read(dayfirst):
        parsed = pd.to_datetime(
            series, errors="coerce", format="mixed", dayfirst=dayfirst
        )
        return parsed, (parsed.notna().sum(), -parsed.dt.to_period("M").nunique())

    mdy, mdy_score = read(False)
    dmy, dmy_score = read(True)
    return dmy if dmy_score > mdy_score else mdy


def _pick(kinds, wanted, preference):
    candidates = [name for name, kind in kinds.items() if kind == wanted]
    for name in preference:
        if name in candidates:
            return name
    return candidates[0] if candidates else None


# Shape C -- the raw Ozonetel CDR (Kotak PL, Bandhan JLG). Plain renames:
_CDR_RENAMES = {
    "Recording URL": "Recording_Path",
    "Caller No": "phone_number",
    "UUI": "customer_id",   # the account id; blank on manual dials
}
# Excel's day zero. An .xlsb CDR stores Call Date as a day count (46296) and
# Start Time as a fraction of a day (0.7525) instead of real dates.
_EXCEL_EPOCH = "1899-12-30"


def _did(value):
    # 918040101910 -> 8040101910, matching did_no in the other books.
    digits = "".join(ch for ch in as_text(value) if ch.isdigit()) if pd.notna(value) else ""
    return digits[-10:]


def _from_cdr(df):
    """Rename a Shape C frame's columns to the canonical ones. Returns (df, mapping)."""
    if "Recording URL" not in df.columns or "Recording_Path" in df.columns:
        return df, {}
    df = df.rename(columns=_CDR_RENAMES)
    mapping = {new: old for old, new in _CDR_RENAMES.items()}

    for col in ("customer_id", "phone_number"):
        df[col] = df[col].map(as_text).astype(object)

    if pd.api.types.is_numeric_dtype(df.get("Call Date")):
        df["Call Date"] = pd.to_datetime(df["Call Date"], unit="D", origin=_EXCEL_EPOCH)
    if pd.api.types.is_numeric_dtype(df.get("Start Time")):
        seconds = (df["Start Time"] * 86400).round()
        df["Start Time"] = pd.to_datetime(seconds, unit="s").dt.strftime("%H:%M:%S")

    # The per-call DID is DynamicDid; when that is empty (manual dials, or the
    # Kotak PL days whose tail columns are shifted by one) it is in DID.
    if "did_no" not in df.columns and "DID" in df.columns:
        per_call = df["DynamicDid"] if "DynamicDid" in df.columns else df["DID"]
        df["did_no"] = per_call.where(per_call.notna(), df["DID"]).map(_did)
        mapping["did_no"] = "DynamicDid / DID"
    return df, mapping


def normalize(df):
    """Return (frame, mapping) with the date/time columns in canonical places.

    `mapping` records what was moved -- canonical name -> column it came from --
    and is empty when the sheet was already Shape A. The frame is returned
    untouched in that case.
    """
    df, cdr_mapping = _from_cdr(df)
    df, mapping = _normalize_dates(df)
    return df, {**cdr_mapping, **mapping}


def _normalize_dates(df):
    kinds = {name: classify(df[name]) for name in df.columns}

    date_column = _pick(kinds, DATE, _DATE_PREFERENCE)
    time_column = _pick(kinds, TIME, _TIME_PREFERENCE)

    # No date anywhere: leave it alone. The REQUIRED_COLUMNS check in
    # sheets.inspect() reports the problem in the user's own terms.
    if date_column is None:
        return df, {}

    # Read both source columns BEFORE writing: in the Aug export the time is
    # read out of Call_connect_time, which the date then overwrites.
    date_values = parse_dates(df[date_column])
    time_values = df[time_column] if time_column else None

    renamed = date_column != CANONICAL_DATE_COLUMN
    needs_date = renamed or date_values is not df[date_column]
    needs_time = time_column is not None and time_column != CANONICAL_TIME_COLUMN
    if not needs_date and not needs_time:
        return df, {}

    df = df.copy()
    mapping = {}

    if needs_date:
        df[CANONICAL_DATE_COLUMN] = date_values
        if renamed:
            mapping[CANONICAL_DATE_COLUMN] = date_column

    if needs_time:
        df[CANONICAL_TIME_COLUMN] = time_values
        mapping[CANONICAL_TIME_COLUMN] = time_column

    return df, mapping
