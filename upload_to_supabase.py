#!/usr/bin/env python3
"""Upsert AVERT enrollee / vaccination-status / audit-trail / blood-smear CSVs into Supabase.

Run this locally AFTER the download + process pipeline has produced the
per-country CSVs in data/burkina and data/uganda. Lab microscopy results are
read from the newest data/lab_data/AVERT_<CC>_smear_formatted_<date>.csv. It is idempotent: every
row is UPSERTed on its natural key, so re-running the same files changes
nothing. Empty CSVs (e.g. vaccination_status / audittrail before any data
exists) are a no-op, not an error.

Each table stores a small set of typed columns used by the dashboard plus a
`raw` JSONB column holding the full source row, so new survey fields don't
require a schema migration.

Environment (required):
  SUPABASE_URL                 https://<project-ref>.supabase.co
  SUPABASE_SERVICE_ROLE_KEY    service-role key (server secret; never ship to app)

These can be set via `export` in your shell, or by keeping a supabase.env
file (see supabase.env.example) next to this script -- it is read
automatically as a fallback when the environment variables aren't already set.

Usage:
  python upload_to_supabase.py                # load both countries
  python upload_to_supabase.py --country uganda
  python upload_to_supabase.py --no-quality   # skip the data-quality refresh

Exit codes:
  0  everything loaded cleanly
  3  everything loaded, but the run raised warnings someone needs to read
     (see EXIT_WARNINGS). The wrapper scripts treat this as success.
  1  the load itself failed

Dependencies:  pip install supabase
"""

import argparse
import csv
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import query_corrections


def _get_supabase_factory():
    try:
        from supabase import create_client
    except ImportError:
        sys.exit("Missing dependency: pip install supabase")
    return create_client


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
COUNTRY_FOLDERS = {"burkina": "BF", "uganda": "UG"}
DUPLICATE_BARCODE_LOG = DATA_DIR / "duplicate_barcode_log.csv"
BATCH = 500
ENV_FILE = BASE_DIR / "supabase.env"

# Exit code meaning "everything uploaded, but something needs a human". The
# wrapper scripts treat it as success and email the warnings, rather than
# reporting a failed run that uploaded nothing. 0 and 1 are already spoken
# for and 2 is argparse's usage error.
EXIT_WARNINGS = 3


def load_env_file(path):
    """Parse `export KEY="value"` lines from a shell-style env file and set
    any of them not already present in os.environ. Lets supabase.env work
    without the user having to `source` it first (e.g. on Windows)."""
    if not path.exists():
        return
    pattern = re.compile(r'^\s*export\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$')
    for line in path.read_text(encoding="utf-8").splitlines():
        m = pattern.match(line)
        if not m:
            continue
        key, value = m.group(1), m.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)

# --------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------

def _clean(v):
    if v is None:
        return None
    v = v.strip()
    return v if v != "" else None


def to_int(v):
    v = _clean(v)
    if v is None:
        return None
    try:
        return int(float(v))
    except ValueError:
        return None


def pad_mrc(v):
    """MRC codes are always 3 chars, zero-padded (e.g. "5" -> "005")."""
    v = _clean(v)
    if v is not None and v.isdigit() and len(v) < 3:
        return v.zfill(3)
    return v          # None, already 3+, or non-numeric -> leave untouched


def int_or_zero(v):
    """NA -> 0 (matches the Shiny recodes for vx_card / vx_doses_received)."""
    r = to_int(v)
    return 0 if r is None else r


def to_num(v):
    v = _clean(v)
    if v is None:
        return None
    try:
        return float(v)
    except ValueError:
        return None


def to_date(v):
    v = _clean(v)
    if v is None:
        return None
    # Accept YYYY-MM-DD or full ISO datetime; keep only the date part.
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(v[: len(fmt) + 6], fmt).date().isoformat()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(v).date().isoformat()
    except ValueError:
        return None


def to_ts(v):
    v = _clean(v)
    if v is None:
        return None
    try:
        return datetime.fromisoformat(v).isoformat()
    except ValueError:
        return None


def week_start(iso_date):
    """Sunday-start week floor, matching lubridate floor_date(x, 'week')."""
    if iso_date is None:
        return None
    d = date.fromisoformat(iso_date)
    return (d - timedelta(days=(d.weekday() + 1) % 7)).isoformat()


def recode_sex(gender):
    g = to_int(gender)
    if g == 1:
        return 1   # male
    if g == 2:
        return 0   # female
    return None


def read_rows(path):
    """Yield dict rows from a CSV, or nothing if the file is empty/missing."""
    if not path.exists() or path.stat().st_size == 0:
        return
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            return
        for row in reader:
            # DictReader may return a trailing None key for ragged rows; drop it.
            row.pop(None, None)
            if any((v or "").strip() for v in row.values()):
                yield row


# --------------------------------------------------------------------------
# Row builders (typed columns + full raw jsonb)
# --------------------------------------------------------------------------

def build_enrollee(row, country):
    row = dict(row)
    row["mrc"] = pad_mrc(row.get("mrc"))   # fixes typed column AND raw copy
    startdate = to_date(row.get("startdate"))
    return {
        "uniqueid": _clean(row.get("uniqueid")),
        "country": country,
        "subjid": _clean(row.get("subjid")),
        "barcode": _clean(row.get("barcode")),
        "mrc": row["mrc"],
        "district": _clean(row.get("district")),
        "subcounty": _clean(row.get("subcounty")),
        "parish": _clean(row.get("parish")),
        "village": _clean(row.get("village")),
        "startdate": startdate,
        "enrollment_week": week_start(startdate),
        "dob": to_date(row.get("dob")),
        "agemonths_calculated": to_int(row.get("agemonths_calculated")),
        "age_eligible": to_int(row.get("age_eligible")),
        "mal_test_eligible": to_int(row.get("mal_test_eligible")),
        "consent_eligible": to_int(row.get("consent_eligible")),
        "gender": to_int(row.get("gender")),
        "sex": recode_sex(row.get("gender")),
        "diagnostic": to_int(row.get("diagnostic")),
        "result": to_int(row.get("result")),
        "vx_card": int_or_zero(row.get("vx_card")),
        "need_vac_cov": to_int(row.get("need_vac_cov")),
        "vx_any": to_int(row.get("vx_any")),
        "vx_doses_received": int_or_zero(row.get("vx_doses_received")),
        "vx_dose1_date": to_date(row.get("vx_dose1_date")),
        "vx_dose2_date": to_date(row.get("vx_dose2_date")),
        "vx_dose3_date": to_date(row.get("vx_dose3_date")),
        "vx_dose4_date": to_date(row.get("vx_dose4_date")),
        "lastmod": to_ts(row.get("lastmod")),
        "raw": {k: v for k, v in row.items() if k},
    }


def build_vaccination_status(row, country):
    return {
        "barcode": _clean(row.get("barcode")),
        "country": country,
        "startdate": to_date(row.get("startdate")),
        "vx_card": to_int(row.get("vx_card")),
        "vx_doses_received": to_int(row.get("vx_doses_received")),
        "vx_dose1_date": to_date(row.get("vx_dose1_date")),
        "vx_dose2_date": to_date(row.get("vx_dose2_date")),
        "vx_dose3_date": to_date(row.get("vx_dose3_date")),
        "vx_dose4_date": to_date(row.get("vx_dose4_date")),
        "vx_doses_miss": to_int(row.get("vx_doses_miss")),
        "vx_dose_off_sched": to_int(row.get("vx_dose_off_sched")),
        "lastmod": to_ts(row.get("lastmod")),
        "raw": {k: v for k, v in row.items() if k},
    }


def _lab(v):
    """The lab's R export writes missing values as a literal "NA"."""
    v = _clean(v)
    return None if v is None or v.upper() == "NA" else v


# The two labs send the same results under different column names. Each
# layout maps blood_smear's columns to the lab file's; the layout is told
# apart by its density column (see lab_layout()).
#   BF: UCSF's formatted export -- `_final` columns are the adjudicated
#       result, BSdich the dichotomous one.
#   UG: the Uganda lab's export -- unsuffixed columns are the final result
#       (the _r1/_r2/_r3 reads and resolution_method stay in `raw`); no
#       BSdich, so positivity comes from density. readingcomments is a
#       numeric code where 0 means no comment.
LAB_COLUMNS = {
    "BF": {
        "mrc": "mrc",
        "parasitedensity": "parasitedensity_final",
        "gametocytes": "gametocytes_dich_final",
        "slidequality": "slidequality_final",
        "readingcomments": "readingcomments_final",
        "mic_positive": "BSdich",
    },
    "UG": {
        "mrc": "site",
        "parasitedensity": "parasitedensity",
        "gametocytes": "gametocytes",
        "slidequality": "slidequality",
        "readingcomments": "readingcomments",
        "mic_positive": None,
    },
}
# Comment values that mean "no comment".
LAB_NO_COMMENT = {"BF": set(), "UG": {"0"}}


def lab_layout(columns):
    """Which LAB_COLUMNS layout a lab file's header follows, or None."""
    columns = set(columns)
    for layout, cols in LAB_COLUMNS.items():
        if cols["parasitedensity"] in columns and cols["mrc"] in columns:
            return layout
    return None


def lab_row_id(row):
    """Stable id for one lab row, for duplicate reporting. Lab rows carry no
    uniqueid, and the file name changes with every delivery, so this uses
    what identifies the reading itself -- re-sending the same conflict in a
    later file is then recognised as already reported."""
    density_col = LAB_COLUMNS[lab_layout(row) or "BF"]["parasitedensity"]
    return (f"lab:{_clean(row.get('barcode')) or '?'}:"
            f"{_lab(row.get(density_col)) or 'NA'}")


def build_blood_smear(row, country):
    """One row of a lab's formatted smear file (AVERT_<CC>_smear_formatted_
    <date>.csv), read through its LAB_COLUMNS layout."""
    layout = lab_layout(row) or "BF"
    cols = LAB_COLUMNS[layout]
    density = to_num(_lab(row.get(cols["parasitedensity"])))
    positive = to_int(_lab(row.get(cols["mic_positive"]))) if cols["mic_positive"] else None
    if positive not in (0, 1):
        positive = None if density is None else (1 if density > 0 else 0)
    comment = _lab(row.get(cols["readingcomments"]))
    if comment in LAB_NO_COMMENT[layout]:
        comment = None
    raw = {k: v for k, v in row.items() if k}
    raw["lab_row_id"] = lab_row_id(row)
    return {
        "barcode": _clean(row.get("barcode")),
        "country": country,
        "mrc": pad_mrc(_lab(row.get(cols["mrc"]))),
        "collectiondate": to_date(_lab(row.get("collectiondate"))),
        "parasitedensity": density,
        "slidequality": to_int(_lab(row.get(cols["slidequality"]))),
        "gametocytes": to_int(_lab(row.get(cols["gametocytes"]))),
        "readingcomments": comment,
        "mic_positive": positive,
        "raw": raw,
    }


AUDIT_FIELDS = [
    "table", "uniqueid", "barcode", "fieldname",
    "old_value", "new_value", "startdate",
    "old_lastmod", "new_lastmod", "old_sourcefile", "new_sourcefile",
    "audit_recorded_at",
]


# Carried only by rows the central corrections write, and only once the
# dashboard's migration has added the columns -- see audit_has_correction_columns().
AUDIT_CORRECTION_FIELDS = [
    "correction_reason", "correction_source_document", "correction_verified_by",
]


def build_audit(row, country, with_correction_fields=False):
    rec = {"country": country}
    for f in AUDIT_FIELDS:
        rec[f] = _clean(row.get(f))
    if with_correction_fields:
        for f in AUDIT_CORRECTION_FIELDS:
            rec[f] = _clean(row.get(f))
    return rec


def audit_has_correction_columns(client):
    """Whether the audittrail table has the correction_* columns yet. They are
    added by an avert_dashboard migration; until it is pushed, sending them
    would fail the whole upsert, so they are left off."""
    try:
        client.table("audittrail").select("correction_reason").limit(1).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------
# Subject-ID corrections
# --------------------------------------------------------------------------
#
# A device derives its subject-ID counter from MAX() over its own table, so
# losing the database -- uninstalling the app does this -- restarts it and
# reissues ids already given out. The devices keep sending the original value
# forever, so the correction is applied here, on the way to Supabase, and the
# merged CSVs stay a faithful record of what was actually collected.
#
# Applying it during the merge instead would fight itself: the next run would
# read the corrected CSV as the existing version, see the original coming back
# from the zip, write an audit row and adopt the original again -- undoing and
# redoing the fix on every run.

CORRECTIONS_FILE = BASE_DIR / "corrections" / "subjid_corrections.csv"


def load_subjid_corrections():
    """{uniqueid: correction} from the committed corrections file."""
    if not CORRECTIONS_FILE.exists():
        return {}
    with open(CORRECTIONS_FILE, newline="", encoding="utf-8-sig") as f:
        corrections = {c["uniqueid"]: c for c in csv.DictReader(f)
                       if c.get("uniqueid")}
    if corrections:
        print(f"  {len(corrections)} subject-id correction(s) loaded")
    return corrections


def apply_subjid_corrections(rows, corrections, country):
    """Rewrite corrected subject ids, returning the rows, an audit entry each,
    and any warnings raised.

    A correction only fires when the record still holds the value it was
    written against. That guard is what makes the file safe to keep applying:
    if the underlying data ever changes, the correction is reported rather than
    silently overwriting something it was not meant to touch.

    Every warning here means the same thing -- someone needs to look at this --
    so they are returned as well as printed, and the caller turns them into the
    run's exit code. Nothing here stops the upload.
    """
    applied, mismatched, warnings = [], [], []
    for row in rows:
        correction = corrections.get(row.get("uniqueid", ""))
        if not correction or correction.get("country") != country:
            continue

        current = (row.get("subjid") or "").strip()
        if current != correction["old_subjid"]:
            mismatched.append((correction, current))
            continue

        row["subjid"] = correction["new_subjid"]
        applied.append({
            "table": "enrollee",
            "uniqueid": correction["uniqueid"],
            "barcode": row.get("barcode", ""),
            "fieldname": "subjid",
            "old_value": correction["old_subjid"],
            "new_value": correction["new_subjid"],
            "startdate": row.get("startdate", ""),
            "old_lastmod": row.get("lastmod", ""),
            # Fixed, not "now": new_lastmod is part of the audittrail's key, so
            # a moving value would insert a fresh row on every upload.
            "new_lastmod": correction["corrected_at"],
            "old_sourcefile": "",
            "new_sourcefile": "corrections/subjid_corrections.csv",
            "audit_recorded_at": correction["corrected_at"],
            "correction_reason": correction.get("reason", ""),
            "correction_verified_by": correction.get("corrected_by", ""),
        })

    for correction, current in mismatched:
        warnings.append(f"correction for {correction['uniqueid']} expected subjid "
                        f"{correction['old_subjid']} but found "
                        f"{current or '(none)'} — NOT applied")

    expected = {c["uniqueid"] for c in corrections.values()
                if c.get("country") == country}
    unseen = expected - {a["uniqueid"] for a in applied} - {
        c["uniqueid"] for c, _ in mismatched}
    if unseen:
        warnings.append(f"{len(unseen)} correction(s) refer to records not in "
                        f"this data: {', '.join(sorted(unseen))}")

    # Two children under one subject id is a data problem, not a pipeline
    # problem. This used to stop the upload, which meant one device reissuing an
    # id could hold back every country's data until someone was at their desk to
    # run make_corrections.py. The records are distinct (own barcode, own
    # uniqueid) and nothing downstream keys on subjid, so they go up as
    # collected and the collision is raised by the duplicate_subjid
    # data-quality check -- and by this run's warning email.
    counts = {}
    for row in rows:
        subjid = (row.get("subjid") or "").strip()
        if subjid:
            counts[subjid] = counts.get(subjid, 0) + 1
    still_duplicated = sorted(s for s, n in counts.items() if n > 1)
    if still_duplicated:
        warnings.append(
            f"{country}: {len(still_duplicated)} subject id(s) still shared "
            f"after corrections: {', '.join(still_duplicated[:10])}"
            f"{' ...' if len(still_duplicated) > 10 else ''} — uploaded as "
            f"collected and flagged in Data Quality. Run make_corrections.py "
            f"to resolve.")

    for warning in warnings:
        print(f"  ! {warning}")

    if applied:
        print(f"  {len(applied)} subject-id correction(s) applied")
    return rows, applied, warnings


# --------------------------------------------------------------------------
# Upsert driver
# --------------------------------------------------------------------------

def _row_timestamp(row):
    """Best-available "when was this last touched" for tie-breaking
    duplicates. Different tables carry it under different names."""
    return (row.get("lastmod") or row.get("new_lastmod")
            or row.get("audit_recorded_at") or "")


def _row_id(row):
    """Best-available human-readable identifier for a row in a warning
    message. enrollee/audit rows carry uniqueid at the top level; the
    vaccination_status/blood_smear builders don't surface it there, only
    inside `raw` (the untouched source row)."""
    raw = row.get("raw") or {}
    return (row.get("uniqueid") or raw.get("uniqueid") or raw.get("lab_row_id")
            or row.get("barcode") or "?")


def load_known_duplicates():
    """{(source_table, dropped_uniqueid)} already reported in a previous
    run. A collision that hasn't been fixed at the source (nobody re-scanned
    the barcode, or removed one of the two interviews) fires again on every
    run since both rows are still sitting in the CSV -- without this, that's
    a "WITH WARNINGS" email every single scheduled run, forever, for
    something already seen. Keyed on the dropped row's own uniqueid, which
    never changes, so it stays recognized regardless of which row currently
    "wins" the group."""
    if not DUPLICATE_BARCODE_LOG.exists():
        return set()
    with open(DUPLICATE_BARCODE_LOG, newline="", encoding="utf-8-sig") as f:
        return {(r["source_table"], r["dropped_uniqueid"])
                for r in csv.DictReader(f) if r.get("dropped_uniqueid")}


def record_new_duplicates(known, dup_issues):
    """Append every dropped uniqueid from this run not already in `known`,
    so the next run recognizes it and stops warning/emailing about it."""
    new_rows = [
        {"source_table": table, "barcode": issue["barcode"],
         "dropped_uniqueid": d["uniqueid"], "kept_uniqueid": issue.get("kept_uniqueid", ""),
         "first_detected": datetime.now().isoformat(timespec="seconds")}
        for table, issues in dup_issues.items()
        for issue in issues
        for d in issue.get("dropped", [])
        if (table, d["uniqueid"]) not in known
    ]
    if not new_rows:
        return
    exists = DUPLICATE_BARCODE_LOG.exists()
    with open(DUPLICATE_BARCODE_LOG, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "source_table", "barcode", "dropped_uniqueid", "kept_uniqueid", "first_detected"])
        if not exists:
            writer.writeheader()
        writer.writerows(new_rows)


def dedupe_on_conflict(rows, on_conflict, table, known_duplicates=frozenset()):
    """A row sharing its on_conflict key with another in the same batch
    crashes the whole upsert (Postgres: "ON CONFLICT DO UPDATE command
    cannot affect row a second time") -- this happens when a natural key
    (subjid-style counter, or here a scanned barcode) gets entered twice
    for two real, distinct interviews. Rather than lose the entire batch,
    keep the most recently modified row per key and report the rest as a
    warning, same as an unresolved subjid collision: uploaded as far as
    it safely can be, flagged for a person to look at instead of blocking
    every other record in the run.

    Also returns `issues`: when the on_conflict key is `barcode` itself
    (vaccination_status, blood_smear), the dropped row never reaches
    Supabase at all -- unlike enrollee, where duplicate_subjid survives
    because subjid isn't what enrollee upserts on. refresh_quality_issues()
    can only scan what's actually in the table, so it can never see this
    collision after the fact; this is the only point where both versions
    are still visible, so the caller reports it to Supabase directly via
    sync_duplicate_barcode_issues() instead. That report happens every run
    regardless of `known_duplicates` -- the dashboard should keep
    re-affirming "still open" until it's actually fixed; only the
    print/warning below (which drives run_full_pipeline.ps1's email) is
    suppressed for something already known.
    """
    keys = on_conflict.split(",")
    groups = {}
    for row in rows:
        groups.setdefault(tuple(row.get(k) for k in keys), []).append(row)

    deduped, warnings, issues = [], [], []
    for key, group in groups.items():
        if len(group) == 1:
            deduped.append(group[0])
            continue
        group.sort(key=_row_timestamp)
        kept = group[-1]
        deduped.append(kept)
        dropped_ids = [_row_id(r) for r in group[:-1]]
        # Lab rows carry no timestamp, so "most recent" is just the later row.
        kept_how = ("most recently modified" if _row_timestamp(kept)
                    else "later row in the file")
        kept_how_fr = ("le plus recemment modifie" if _row_timestamp(kept)
                       else "la derniere ligne du fichier")
        message = (
            f"{table}: {len(group)} rows share {on_conflict}={key} -- kept "
            f"the {kept_how} ({_row_id(kept)}), dropped from "
            f"this upload: {', '.join(dropped_ids)}. Uploaded as collected; "
            f"needs review."
        )
        if on_conflict == "barcode":
            barcode = key[0]
            dropped = ", ".join(dropped_ids)
            issues.append({
                "country": kept.get("country"),
                "barcode": barcode,
                "description": (
                    f"Barcode {barcode} was submitted {len(group)} times for "
                    f"{table.replace('_', ' ')}; kept the {kept_how} "
                    f"({_row_id(kept)}), dropped {dropped} from "
                    f"this upload."
                ),
                "description_fr": (
                    f"Le code-barres {barcode} a ete soumis {len(group)} fois "
                    f"pour {table.replace('_', ' ')} ; conserve {kept_how_fr} "
                    f"({_row_id(kept)}), ecarte {dropped} "
                    f"de cet import."
                ),
                "kept_uniqueid": _row_id(kept),
                # Full rows, not just ids, so the dropped record itself is
                # recoverable from the dashboard rather than only described
                # in text -- see sync_duplicate_barcode_issues().
                "dropped": [
                    {
                        "uniqueid": _row_id(r),
                        "raw": r.get("raw", {}),
                        "lastmod": r.get("lastmod"),
                    }
                    for r in group[:-1]
                ],
            })
            if all((table, uid) in known_duplicates for uid in dropped_ids):
                # Deliberately not prefixed "! " -- that prefix is what
                # run_full_pipeline.ps1 scans for to build the warning
                # email, and this one has already been emailed about once.
                print(f"  (already known, not re-flagging: {table} barcode {barcode})")
            else:
                warnings.append(message)
        else:
            warnings.append(message)
    return deduped, warnings, issues


def upsert(client, table, rows, on_conflict, known_duplicates=frozenset()):
    rows = [r for r in rows if r.get(on_conflict.split(",")[0])]
    rows, warnings, issues = dedupe_on_conflict(rows, on_conflict, table, known_duplicates)
    for w in warnings:
        print(f"  ! {w}")
    if not rows:
        return 0, warnings, issues
    total = 0
    for i in range(0, len(rows), BATCH):
        chunk = rows[i : i + BATCH]
        client.table(table).upsert(chunk, on_conflict=on_conflict).execute()
        total += len(chunk)
    return total, warnings, issues


def sync_duplicate_barcode_issues(client, table, issues):
    """Open/reopen the duplicate-barcode-in-<table> issue for everything
    currently detected, and resolve any previously reported one that isn't
    firing this run (the underlying data was corrected). Calls the
    `sync_duplicate_barcode_issues` SQL function -- tracked in
    avert_dashboard's supabase/migrations/ (that repo's own Supabase CLI
    setup is the sole source of truth for the schema; this repo doesn't
    keep a copy) -- because these issues can't be derived from the live
    table by refresh_quality_issues() -- see dedupe_on_conflict()'s
    docstring for why. Also records every dropped row into
    duplicate_records there, so it stays inspectable from the dashboard.
    Always called, even with an empty list, so a fixed duplicate gets
    resolved.
    """
    check_code = f"duplicate_barcode_{table}"
    client.rpc("sync_duplicate_barcode_issues",
               {"p_check_code": check_code, "p_table": table, "p_issues": issues}).execute()
    if issues:
        print(f"  {len(issues)} duplicate-barcode issue(s) reported for {table}")


def apply_query_corrections(rows, folder, country, query):
    """Restores, then field corrections (see query_corrections.py). Returns the
    rows, their audit entries and any warnings."""
    restores, field_corrections = query
    wipe_events = query_corrections.load_wipe_events(DATA_DIR / folder / "audittrail.csv")
    unlisted = query_corrections.unlisted_wipe_warnings(rows, wipe_events, restores)
    rows, audits, warnings, restored = query_corrections.apply_record_restores(
        rows, restores, wipe_events, country)
    warnings = unlisted + warnings
    if restored:
        print(f"  {len(restored)} wiped record(s) restored from the audit trail")
    rows, more, w, counts = query_corrections.apply_field_corrections(
        rows, field_corrections, country)
    audits += more
    warnings += w
    if counts["applied"]:
        print(f"  {counts['applied']} field correction(s) applied")
    if counts["already"]:
        print(f"  {counts['already']} field correction(s) already fixed at source")
    for warning in warnings:
        print(f"  ! {warning}")
    return rows, audits, warnings


def load_country(client, folder, country, corrections, query, dup_issues,
                 known_duplicates, audit_extras=False):
    """Upsert one country's CSVs, returning any warnings the load raised.
    Duplicate-barcode issues (see dedupe_on_conflict()) are appended into
    the caller's `dup_issues` dict, keyed by table, so main() can report
    them once across every country after the whole run."""
    d = DATA_DIR / folder
    if not d.exists():
        print(f"  ! {folder}: data folder not found, skipping")
        return [f"{folder}: data folder not found, skipping"]

    rows, corrected, warnings = apply_subjid_corrections(
        list(read_rows(d / "enrollee.csv")), corrections, country)
    rows, query_audits, w = apply_query_corrections(rows, folder, country, query)
    warnings += w
    enrollees = [build_enrollee(r, country) for r in rows]
    n_e, w, _ = upsert(client, "enrollee", enrollees, "uniqueid")
    warnings += w

    covers = [build_vaccination_status(r, country) for r in read_rows(d / "vaccination_status.csv")]
    n_v, w, issues = upsert(client, "vaccination_status", covers, "barcode", known_duplicates)
    warnings += w
    dup_issues["vaccination_status"] += issues

    # Corrections are recorded in the audit trail alongside the field changes
    # the devices themselves sent, so the history of a record is in one place.
    audits = [build_audit(r, country, audit_extras) for r in read_rows(d / "audittrail.csv")]
    audits += [build_audit(a, country, audit_extras) for a in corrected + query_audits]
    n_a, w, _ = upsert(client, "audittrail", audits, "uniqueid,fieldname,new_lastmod")
    warnings += w

    print(f"  {country}: enrollee={n_e}  vaccination_status={n_v}  audittrail={n_a}")
    return warnings


# --------------------------------------------------------------------------
# Lab microscopy (blood smear) results
# --------------------------------------------------------------------------
#
# These don't come from the field devices: the lab reads the slides and the
# UCSF team sends a cleaned, formatted CSV per country, which is dropped into
# data/lab_data/ as AVERT_<CC>_smear_formatted_<YYYY-MM-DD>.csv. Each file is
# cumulative, so only the newest per country is loaded.

LAB_DIR = DATA_DIR / "lab_data"
# One line per lab file: the date up to which the lab says every sample has
# been read. Readings after it are selective (positives first), so the
# dashboard limits microscopy figures to enrollees up to this date.
LAB_DELIVERIES = LAB_DIR / "lab_deliveries.csv"
LAB_FILE_RE = re.compile(r"^AVERT_(BF|UG)_smear_formatted_(\d{4}-\d{2}-\d{2})\.csv$")
# Expected study barcode shape, e.g. R21B-008-XJCM (BF) / R21U-069-ZGHC (UG).
LAB_BARCODE_RE = {c: re.compile(rf"^R21{c[0]}-\d{{3}}-[A-Z0-9]{{4}}$") for c in ("BF", "UG")}


def latest_lab_files(lab_dir=LAB_DIR):
    """{country: newest lab file} from lab_dir."""
    latest = {}
    if not lab_dir.exists():
        return latest
    for path in lab_dir.iterdir():
        m = LAB_FILE_RE.match(path.name)
        if not m:
            continue
        country, stamp = m.groups()
        if country not in latest or stamp > latest[country][0]:
            latest[country] = (stamp, path)
    return {c: p for c, (_, p) in latest.items()}


def collapse_identical(rows):
    """Drop rows repeated verbatim (the same reading entered twice). Rows that
    share a barcode but differ are left for dedupe_on_conflict() to report."""
    seen, out = set(), []
    for row in rows:
        key = tuple(sorted(row.items()))
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out, len(rows) - len(out)


def prepare_lab_smears(path, country, enrollee_barcodes=None):
    """Build blood_smear rows from one lab file. Returns (rows, summary)."""
    source = list(read_rows(path))
    if source and lab_layout(source[0]) is None:
        raise ValueError(
            f"{path.name}: unrecognised lab file layout (columns: "
            f"{', '.join(k for k in source[0] if k)}); add it to LAB_COLUMNS")
    rows, n_identical = collapse_identical(source)
    built = [build_blood_smear(r, country) for r in rows]
    counts = {}
    for b in built:
        counts[b["barcode"]] = counts.get(b["barcode"], 0) + 1
    summary = {
        "read": len(source),
        "identical_collapsed": n_identical,
        "conflicting_barcodes": sorted(k for k, n in counts.items() if k and n > 1),
        "positive": sum(1 for b in built if b["mic_positive"] == 1),
        "negative": sum(1 for b in built if b["mic_positive"] == 0),
        "no_result": sum(1 for b in built if b["mic_positive"] is None),
        "latest_collection": max((b["collectiondate"] for b in built if b["collectiondate"]),
                                 default=None),
    }
    if enrollee_barcodes is not None:
        summary["no_enrollee"] = sorted(k for k in counts if k and k not in enrollee_barcodes)
    # Malformed barcodes (stray spaces, missing hyphens, ...) are not fixed
    # here: they are reported so the lab file itself gets corrected.
    summary["malformed"] = sorted(k or "(blank)" for k in counts
                                  if not (k and LAB_BARCODE_RE[country].match(k)))
    return built, summary


def _local_enrollee_barcodes(country):
    folder = next((f for f, c in COUNTRY_FOLDERS.items() if c == country), None)
    path = DATA_DIR / folder / "enrollee.csv" if folder else None
    if path is None or not path.exists():
        return None
    return {b for r in read_rows(path) if (b := _clean(r.get("barcode")))}


def load_lab_deliveries(path=LAB_DELIVERIES):
    """{file_name: complete_through ISO date} from lab_deliveries.csv."""
    return {r["file_name"].strip(): to_date(r.get("complete_through"))
            for r in read_rows(path) if _clean(r.get("file_name"))}


def load_lab_smears(client, countries, dup_issues, known_duplicates):
    """Upsert the newest lab smear file for each of `countries`."""
    warnings = []
    files = latest_lab_files()
    deliveries = load_lab_deliveries()
    for country in countries:
        path = files.get(country)
        if path is None:
            continue
        rows, s = prepare_lab_smears(path, country, _local_enrollee_barcodes(country))
        print(f"  {country} lab smears: {path.name} -- {s['read']} rows read, "
              f"{s['identical_collapsed']} exact duplicate(s) collapsed, "
              f"{s['positive']} positive / {s['negative']} negative / "
              f"{s['no_result']} no result, latest collection date {s['latest_collection']}")
        if s.get("no_enrollee"):
            print(f"  {len(s['no_enrollee'])} smear barcode(s) with no matching enrollee "
                  f"(flagged in Data Quality as smear_no_enrollee)")
        if s["malformed"]:
            w = (f"{path.name}: {len(s['malformed'])} malformed barcode(s), fix them in "
                 f"the CSV and re-run: " + ", ".join(repr(b) for b in s["malformed"]))
            print(f"  ! {w}")
            warnings.append(w)
        n_b, w, issues = upsert(client, "blood_smear", rows, "barcode", known_duplicates)
        warnings += w
        dup_issues["blood_smear"] += issues
        print(f"  {country}: blood_smear={n_b}")

        # Each lab file is a full replacement for its country, so drop rows
        # from earlier deliveries that are no longer in it (e.g. barcodes
        # the lab has since corrected).
        keep = {r["barcode"] for r in rows}
        stale, start = [], 0
        while keep:
            page = (client.table("blood_smear").select("barcode")
                    .eq("country", country).range(start, start + 999).execute().data)
            stale += [p["barcode"] for p in page if p["barcode"] not in keep]
            if len(page) < 1000:
                break
            start += 1000
        for i in range(0, len(stale), 100):
            client.table("blood_smear").delete().eq("country", country) \
                .in_("barcode", stale[i:i + 100]).execute()
        if stale:
            print(f"  {country}: removed {len(stale)} blood_smear row(s) not in {path.name}")

        through = deliveries.get(path.name)
        if through is None:
            w = (f"{path.name} has no complete_through date in "
                 f"{LAB_DELIVERIES.name}; the dashboard will keep using the "
                 f"previous delivery's date")
            print(f"  ! {w}")
            warnings.append(w)
        else:
            client.table("lab_deliveries").upsert({
                "file_name": path.name, "country": country,
                "complete_through": through, "n_rows": n_b,
            }, on_conflict="file_name").execute()
            print(f"  {country}: microscopy complete through {through}")
    return warnings


# Daily completeness report: per enrollment day, how many enrolled children
# have a smear result. Written next to the lab files (the loader ignores the
# name) and used to suggest a complete-through date for the lab to confirm.
# A day counts as "full" with at least COMPLETE_MIN_ENROLLED enrolled; the
# suggestion is the latest full day whose last COMPLETE_WINDOW full days are
# all at least COMPLETE_MIN_PCT read. It can't tell an unread slide from one
# that will never come, so it is only a suggestion.
COMPLETE_MIN_ENROLLED = 5
COMPLETE_WINDOW = 7
COMPLETE_MIN_PCT = 90.0


def _fetch_all(client, table, cols, country):
    out, start = [], 0
    while True:
        page = (client.table(table).select(cols).eq("country", country)
                .range(start, start + 999).execute().data)
        out += page
        if len(page) < 1000:
            return out
        start += 1000


def daily_completeness(enrollees, smears):
    """[{enrollment_date, enrolled, smear_read, ...}] for enrolled children
    (age, malaria-test and consent eligible, as on the dashboard)."""
    pos = {s["barcode"]: s.get("mic_positive") for s in smears}
    days = {}
    for e in enrollees:
        if not (e.get("age_eligible") == 1 and e.get("mal_test_eligible") == 1
                and e.get("consent_eligible") == 1) or not e.get("startdate"):
            continue
        d = days.setdefault(e["startdate"][:10], [0, 0, 0])
        d[0] += 1
        if e.get("barcode") in pos:
            d[1] += 1
            d[2] += pos[e["barcode"]] == 1
    rows, cum_e, cum_r = [], 0, 0
    for day in sorted(days):
        n, r, p = days[day]
        cum_e += n
        cum_r += r
        rows.append({
            "enrollment_date": day, "enrolled": n, "smear_read": r, "not_read": n - r,
            "pct_read": round(100 * r / n, 1), "micro_positive": p,
            "pct_positive_of_read": round(100 * p / r, 1) if r else "",
            "cum_enrolled": cum_e, "cum_read": cum_r,
            "cum_pct_read": round(100 * cum_r / cum_e, 1),
        })
    return rows


def suggest_complete_through(rows):
    full = [r for r in rows if r["enrolled"] >= COMPLETE_MIN_ENROLLED]
    best = None
    for i in range(COMPLETE_WINDOW - 1, len(full)):
        if all(r["pct_read"] >= COMPLETE_MIN_PCT for r in full[i - COMPLETE_WINDOW + 1:i + 1]):
            best = full[i]["enrollment_date"]
    return best


def report_smear_completeness(client, countries):
    """Write <CC>_smear_daily_completeness.csv for each country with smears
    and compare the suggested complete-through date with the one in use."""
    warnings = []
    cutoffs = {}
    for d in client.table("lab_deliveries").select("country,complete_through").execute().data:
        if d["complete_through"] > cutoffs.get(d["country"], ""):
            cutoffs[d["country"]] = d["complete_through"]
    for country in countries:
        smears = _fetch_all(client, "blood_smear", "barcode,mic_positive", country)
        if not smears:
            continue
        enrollees = _fetch_all(client, "enrollee", "barcode,startdate,age_eligible,"
                               "mal_test_eligible,consent_eligible", country)
        rows = daily_completeness(enrollees, smears)
        out = LAB_DIR / f"{country}_smear_daily_completeness.csv"
        with open(out, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        suggested, current = suggest_complete_through(rows), cutoffs.get(country)
        print(f"  {country}: daily smear completeness written to {out.name}; "
              f"suggested complete-through {suggested or 'none'}, in use {current or 'none'}")
        if current and suggested and suggested < current:
            msg = (f"{country} microscopy cutoff {current} is later than the data supports "
                 f"({suggested}: the last date with {COMPLETE_WINDOW} days in a row at least "
                 f"{COMPLETE_MIN_PCT:.0f}% read). See {out.name}")
            print(f"  ! {msg}")
            warnings.append(msg)
        elif current and suggested and suggested > current:
            print(f"  {country}: readings look complete past the cutoff, up to {suggested}. "
                  f"Confirm with the lab before moving it.")
    return warnings


STATEMENT_TIMEOUT = "57014"  # Postgres: canceling statement due to statement timeout


def refresh_quality_issues(client, attempts=2):
    """Run the database's data-quality refresh. Returns (n_firing, None), or
    (None, warning) if it timed out every time. It is slowest right after an
    upload and can pass the API's statement timeout; a second try usually
    finishes, and a refresh that still doesn't must not fail a run whose data
    has all been loaded. Any other error is raised."""
    for attempt in range(1, attempts + 1):
        try:
            return client.rpc("refresh_quality_issues").execute().data, None
        except Exception as exc:  # noqa: BLE001 -- postgrest APIError
            if getattr(exc, "code", None) != STATEMENT_TIMEOUT:
                raise
            if attempt < attempts:
                print(f"  data-quality refresh timed out (attempt {attempt}); retrying")
    return None, (f"data-quality refresh timed out {attempts} times; the data is "
                  f"uploaded but Data Quality issues were not refreshed this run")


def main():
    ap = argparse.ArgumentParser(description="Upsert AVERT CSVs into Supabase.")
    ap.add_argument("--country", choices=list(COUNTRY_FOLDERS), help="load one country only")
    ap.add_argument("--no-quality", action="store_true", help="skip data-quality refresh")
    args = ap.parse_args()

    load_env_file(ENV_FILE)

    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        sys.exit("Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY environment variables.")

    client = _get_supabase_factory()(url, key)

    folders = {args.country: COUNTRY_FOLDERS[args.country]} if args.country else COUNTRY_FOLDERS
    print("Uploading to Supabase...")
    corrections = load_subjid_corrections()
    restores = query_corrections.load_restores()
    field_corrections, problems = query_corrections.load_field_corrections()
    if restores:
        print(f"  {len(restores)} record restore(s) loaded")
    if field_corrections:
        print(f"  {len(field_corrections)} field correction(s) loaded")
    # A malformed batch is still applied as far as it safely can be -- each
    # row is guarded by its old value -- but somebody needs to fix the file.
    for problem in problems:
        print(f"  ! corrections: {problem}")
    audit_extras = audit_has_correction_columns(client)
    known_duplicates = load_known_duplicates()
    warnings = [f"corrections: {p}" for p in problems]
    dup_issues = {"vaccination_status": [], "blood_smear": []}
    for folder, country in folders.items():
        warnings.extend(load_country(client, folder, country, corrections,
                                     (restores, field_corrections), dup_issues,
                                     known_duplicates, audit_extras))

    selected = list(folders.values())
    warnings.extend(load_lab_smears(client, selected, dup_issues, known_duplicates))
    warnings.extend(report_smear_completeness(client, selected))

    # Log any duplicate seen for the first time this run so it stops being
    # warned/emailed about from the next run on -- safe regardless of
    # --country, since this only ever appends, never resolves.
    record_new_duplicates(known_duplicates, dup_issues)

    if not args.no_quality:
        print("Refreshing data-quality issues...")
        n_firing, w = refresh_quality_issues(client)
        if w:
            print(f"  ! {w}")
            warnings.append(w)
        else:
            print(f"  currently firing issues: {n_firing}")

        # Only safe to resolve stale duplicate-barcode issues when every
        # country was just loaded -- a --country-scoped run's issue list
        # only reflects that one country, and would wrongly resolve the
        # other country's still-open ones.
        if not args.country:
            for table, issues in dup_issues.items():
                sync_duplicate_barcode_issues(client, table, issues)

    # Record this run so the dashboard can show a "last data pull" time.
    # (updated_at columns default only on INSERT and don't advance on re-upsert,
    # so they can't serve as a run timestamp.) A logging failure must not fail
    # an otherwise-successful load.
    try:
        n_enrollee = (
            client.table("enrollee").select("uniqueid", count="exact").limit(1).execute().count
        )
        client.table("pipeline_runs").insert(
            {"n_enrollee": n_enrollee, "note": "upload_to_supabase"}
        ).execute()
        print(f"  recorded pipeline run (enrollee rows: {n_enrollee}).")
    except Exception as exc:  # noqa: BLE001
        print(f"  warning: could not record pipeline_runs entry: {exc}")

    # Everything is uploaded by this point either way. The distinct exit code
    # is how the wrapper scripts tell "fine" from "fine, but come and look" --
    # a run that needs attention still counts as a run that worked.
    if warnings:
        print(f"Done ({len(warnings)} warning(s)).")
        sys.exit(EXIT_WARNINGS)

    print("Done.")


if __name__ == "__main__":
    main()
