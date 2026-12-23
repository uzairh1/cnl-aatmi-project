"""Cross-patient aggregation using the source localization workbook BIPOLAR column only.

This is a READ-ONLY post-processing step with respect to the per-patient
pipeline. It does not rerun alignment, statistics, or rasters.

Key guarantees
--------------
1. Region assignment comes ONLY from the exact BIPOLAR column in each
   participant's localization workbook.
2. The electrode/contact name is used only to locate the correct workbook row;
   it is never used as the region label.
3. aparc+aseg/full-location text is not used to infer or repair regions.
4. A localization_qc.csv is written so every neuron-to-BIPOLAR assignment is
   auditable. Ambiguous/unmatched assignments stop the analysis.
5. Existing neuron_summary.csv files are reused; no patient pipeline rerun is
   required.
6. Participant-level one-sample Wilcoxon signed-rank tests versus 0 are
   calculated separately for PRE and POST neuron-level t-scores.
7. Each participant/window receives a directionally signed standardized
   Wilcoxon Z statistic, using W+ - W- to restore direction.

Outputs
-------
By default: <outputs_root>/cross_patient/
If --output-dir is supplied: <output_dir>/
    combined_neuron_summary.csv
    localization_qc.csv
    region_counts.csv
    participant_wilcoxon_pre_post.csv
    participant_wilcoxon_pre_post_wide.csv
    patient_color_key.csv
    neutral/
        poster_HPC_MTL_FC.png
        <scope>_post_pre_diff.png
    colored/
        poster_HPC_MTL_FC.png
        <scope>_post_pre_diff.png

Usage
-----
Convenient discovery of localization workbooks:
    python plotting/cross_patient.py \
        --outputs-root "New Script Output" \
        --localizations-root "C:/Users/Uzair/Desktop/CNL/patients"

If more than one localization workbook exists for a patient, use an explicit
mapping CSV instead. The CSV must contain columns:
    Patient ID,Localization File

    python plotting/cross_patient.py \
        --outputs-root "New Script Output" \
        --localization-map-csv "localization_files.csv"
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Iterable

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.lines import Line2D
from scipy.stats import rankdata, wilcoxon


METRICS = [
    ("Post-Stim T-Score", "POST"),
    ("Pre-Stim T-Score", "PRE"),
    ("T-Score Diff (Pre - Post)", "PRE - POST"),
]

WILCOXON_METRICS = [
    ("Pre-Stim T-Score", "PRE"),
    ("Post-Stim T-Score", "POST"),
]

MTL_REGIONS = {"AMY", "ERC", "PHC"}
POSTER_SCOPES = ["HPC", "MTL", "FC"]


# -----------------------------------------------------------------------------
# Patient/output discovery
# -----------------------------------------------------------------------------

def _patient_id_from_output_path(path: Path) -> str:
    """
    Normalize output folder names to P### internally.

    Examples:
        563              -> P563
        563_box          -> P563
        P563_exp10       -> P563
        P563_exp10_box   -> P563
    """

    patient_dir = path.parent.parent.name

    match = re.match(
        r"^P?(\d+)",
        patient_dir,
        flags=re.IGNORECASE,
    )

    if not match:
        raise ValueError(
            f"Could not determine patient ID from output folder: "
            f"{patient_dir}"
        )

    return f"P{match.group(1)}"


def _patient_id_from_localization_filename(path: Path) -> str | None:
    # Expected form: sub-574_localizations.xlsx
    m = re.search(r"sub[-_](\d+).*localizations", path.stem, flags=re.IGNORECASE)
    if m:
        return f"P{m.group(1)}"
    return None


def discover_summary_files(
    outputs_root: Path,
    exclude_substrings: Iterable[str],
) -> list[Path]:
    """
    Discover exactly one neuron_summary.csv per patient.

    Supports:
        563/
        563_box/
        P563_exp10/
        P563_exp10_box/

    Rules:
        - explicit exclusions such as P574 are always excluded
        - normal + Box -> normal
        - normal only  -> normal
        - Box only     -> Box
        - never include two outputs for one patient
    """

    excludes = [
        str(s).strip().lower()
        for s in exclude_substrings
        if str(s).strip()
    ]

    # Bare numeric folders and legacy P### folders are both allowed.
    all_candidates = sorted(
        outputs_root.glob(
            "*/statistics/neuron_summary.csv"
        )
    )

    grouped: dict[str, list[Path]] = {}

    for path in all_candidates:

        try:
            patient = _patient_id_from_output_path(
                path
            )
        except ValueError:
            # Ignore non-patient directories.
            continue

        path_lower = str(path).lower()
        patient_lower = patient.lower()

        excluded = False

        for token in excludes:

            # Normal path-based exclusion.
            if token in path_lower:
                excluded = True
                break

            # Patient-ID exclusion.
            #
            # This makes P574 exclude BOTH:
            #     574/
            #     574_box/
            #     P574_exp11/
            match = re.fullmatch(
                r"p?(\d+)",
                token,
                flags=re.IGNORECASE,
            )

            if match:

                normalized = (
                    f"p{match.group(1)}"
                )

                if normalized == patient_lower:
                    excluded = True
                    break

        if excluded:
            continue

        grouped.setdefault(
            patient,
            [],
        ).append(
            path
        )

    if not grouped:
        raise FileNotFoundError(
            "No patient statistics/neuron_summary.csv "
            f"files found under {outputs_root}"
        )

    selected: list[Path] = []

    print()
    print("Patient output selection")
    print("-" * 80)

    for patient in sorted(grouped):

        paths = grouped[patient]

        non_box = [
            path
            for path in paths
            if "_box"
            not in path.parent.parent.name.lower()
        ]

        box = [
            path
            for path in paths
            if "_box"
            in path.parent.parent.name.lower()
        ]

        if len(non_box) == 1:

            chosen = non_box[0]

            if box:
                reason = (
                    "NON-BOX preferred over "
                    f"{len(box)} Box output(s)"
                )
            else:
                reason = "NON-BOX only"

        elif len(non_box) > 1:

            raise ValueError(
                f"Multiple non-Box outputs found for "
                f"{patient}:\n"
                + "\n".join(
                    f"  {path}"
                    for path in non_box
                )
            )

        elif len(box) == 1:

            chosen = box[0]
            reason = "BOX only"

        elif len(box) > 1:

            raise ValueError(
                f"Multiple Box outputs found for "
                f"{patient}, with no non-Box "
                "output available:\n"
                + "\n".join(
                    f"  {path}"
                    for path in box
                )
            )

        else:

            raise ValueError(
                f"Could not select an output for "
                f"{patient}"
            )

        selected.append(
            chosen
        )

        print(
            f"{patient}: "
            f"{chosen.parent.parent.name} "
            f"[{reason}]"
        )

    print("-" * 80)
    print(
        f"Selected {len(selected)} patients."
    )
    print()

    return selected


def discover_localization_files(localizations_root: Path) -> dict[str, Path]:
    """Recursively discover one sub-###_localizations workbook per patient."""
    candidates = [
        p for p in localizations_root.rglob("*")
        if p.is_file()
        and p.suffix.lower() in {".xlsx", ".xls"}
        and "localizations" in p.stem.lower()
        and p.stem.lower().startswith("sub-")
    ]

    grouped: dict[str, list[Path]] = {}
    for path in candidates:
        patient = _patient_id_from_localization_filename(path)
        if patient:
            grouped.setdefault(patient, []).append(path)

    duplicates = {p: xs for p, xs in grouped.items() if len(xs) > 1}
    if duplicates:
        lines = [
            "Multiple localization workbooks were found for one or more patients.",
            "Use --localization-map-csv so the intended file is explicit.",
        ]
        for patient, paths in sorted(duplicates.items()):
            lines.append(f"  {patient}:")
            lines.extend(f"    {x}" for x in paths)
        raise ValueError("\n".join(lines))

    return {p: xs[0] for p, xs in grouped.items()}


def load_localization_map_csv(path: Path) -> dict[str, Path]:
    df = pd.read_csv(path)
    df.columns = [str(c).strip() for c in df.columns]
    required = {"Patient ID", "Localization File"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"{path} is missing columns: {sorted(missing)}")

    out: dict[str, Path] = {}
    for _, row in df.iterrows():
        patient = str(row["Patient ID"]).strip()
        if patient and not patient.upper().startswith("P"):
            patient = f"P{patient}"
        patient = patient.upper()
        loc_path = Path(str(row["Localization File"]).strip()).expanduser()
        if patient in out:
            raise ValueError(f"Duplicate localization mapping for {patient} in {path}")
        out[patient] = loc_path
    return out


# -----------------------------------------------------------------------------
# BIPOLAR-only localization
# -----------------------------------------------------------------------------

def _exact_column(df: pd.DataFrame, wanted: str) -> str:
    """Find a column by exact name after stripping whitespace/case."""
    matches = [c for c in df.columns if str(c).strip().upper() == wanted.upper()]
    if len(matches) != 1:
        raise ValueError(
            f"Expected exactly one column named {wanted!r}; found {matches or 'none'}. "
            f"Columns were: {list(df.columns)}"
        )
    return str(matches[0])


def _load_source_localization(path: Path) -> tuple[pd.DataFrame, str, str]:
    if not path.exists():
        raise FileNotFoundError(f"Localization workbook not found: {path}")

    df = pd.read_excel(path)
    df.columns = [str(c).strip() for c in df.columns]
    electrode_col = _exact_column(df, "electrode")
    bipolar_col = _exact_column(df, "BIPOLAR")

    # Match the behavior of the existing pipeline where possible: prefer
    # microelectrode rows if the workbook contains them.
    micro_mask = df[electrode_col].astype(str).str.contains("micro", case=False, na=False)
    if micro_mask.any():
        df = df[micro_mask].copy()

    return df, electrode_col, bipolar_col


def _contact_token_from_neuron_name(neuron_name: str) -> tuple[str | None, str | None]:
    """Return (contact_token, letter_prefix), e.g. ('RA2', 'RA')."""
    # Typical neuron: times_manual_GA1-RA2_unit_5
    m = re.search(r"-([A-Za-z]+\d+)", neuron_name)
    if m:
        token = m.group(1).upper()
        prefix_m = re.match(r"([A-Za-z]+)", token)
        return token, prefix_m.group(1).upper() if prefix_m else None

    # Fallback for names that may omit a contact number.
    m = re.search(r"-([A-Za-z]+)", neuron_name)
    if m:
        prefix = m.group(1).upper()
        return None, prefix
    return None, None




def _electrode_stem_from_neuron_name(neuron_name: str) -> str | None:
    """Extract the full electrode-shaft identity from a neuron name.

    Examples:
        times_manual_GA3-RSUB-PHG1_unit_1 -> RSUBPHG
        times_manual_GC3-LPHGp3_unit_1    -> LPHGP
        times_manual_GA2-RAH3_unit_1      -> RAH
        times_manual_GB1-LEC2_unit_1      -> LEC

    The stem is used only to locate the correct localization workbook row.
    The anatomical region still comes exclusively from that row's BIPOLAR
    column.
    """
    m = re.search(
        r"times_manual_[^-]+-(.+?)_unit_",
        neuron_name,
        flags=re.IGNORECASE,
    )
    if not m:
        return None

    stem = m.group(1).upper()
    stem = re.sub(r"\d+$", "", stem)
    stem = re.sub(r"[^A-Z]", "", stem)
    return stem or None


def _electrode_stem_from_localization(electrode_name: object) -> str:
    """Normalize a localization electrode label to its shaft identity.

    Examples:
        RSUBPHG_micro-1 -> RSUBPHG
        LPHGP_micro-1   -> LPHGP
        RAH_micro-1     -> RAH
    """
    text = str(electrode_name).upper()

    # Remove an optional recording-group prefix such as GA3_.
    text = re.sub(r"^G[A-Z]\d+[_-]+", "", text)

    # Remove microelectrode suffixes such as _micro-1 / micro1.
    text = re.sub(r"[_-]?MICRO.*$", "", text, flags=re.IGNORECASE)

    # Remove a terminal contact number when present, then punctuation.
    text = re.sub(r"\d+$", "", text)
    text = re.sub(r"[^A-Z]", "", text)
    return text


def _token_mask(series: pd.Series, token: str) -> pd.Series:
    """Match token as a delimited electrode/contact component."""
    s = series.astype(str).str.upper()
    # Treat underscore, hyphen, whitespace and string edges as boundaries.
    pattern = rf"(?:^|[_\-\s]){re.escape(token)}(?:[_\-\s]|$)"
    return s.str.contains(pattern, regex=True, na=False)


def _clean_bipolar_value(value: object) -> str:
    if pd.isna(value):
        return "UNKNOWN"
    text = str(value).strip().upper()
    if text in {"", "NAN", "NONE", "<NA>"}:
        return "UNKNOWN"
    return text


def _lookup_bipolar_for_neuron(
    neuron_name: str,
    loc_df: pd.DataFrame,
    electrode_col: str,
    bipolar_col: str,
) -> dict[str, object]:
    """Assign region using ONLY BIPOLAR; electrode is only the row key.

    Matching order:
    1. Exact contact token (e.g. RA2) if available.
    2. Full electrode-shaft identity (e.g. RSUB-PHG -> RSUBPHG).
    3. Electrode-letter prefix (e.g. RA) only when every candidate row has the
       same BIPOLAR value. This avoids silently taking the first ambiguous row.
    """
    contact, prefix = _contact_token_from_neuron_name(neuron_name)
    electrode_series = loc_df[electrode_col]

    if contact:
        exact = loc_df[_token_mask(electrode_series, contact)]
        if len(exact) == 1:
            row = exact.iloc[0]
            return {
                "Electrode Contact": contact,
                "BIPOLAR": _clean_bipolar_value(row[bipolar_col]),
                "Localization Match Status": "OK_EXACT_CONTACT",
                "Localization Match Count": 1,
                "Matched Electrode": str(row[electrode_col]),
            }
        if len(exact) > 1:
            values = sorted({_clean_bipolar_value(v) for v in exact[bipolar_col]})
            if len(values) == 1:
                return {
                    "Electrode Contact": contact,
                    "BIPOLAR": values[0],
                    "Localization Match Status": "OK_MULTIPLE_EXACT_SAME_BIPOLAR",
                    "Localization Match Count": len(exact),
                    "Matched Electrode": " | ".join(exact[electrode_col].astype(str).tolist()),
                }
            return {
                "Electrode Contact": contact,
                "BIPOLAR": "UNKNOWN",
                "Localization Match Status": "ERROR_EXACT_CONTACT_CONFLICT",
                "Localization Match Count": len(exact),
                "Matched Electrode": " | ".join(exact[electrode_col].astype(str).tolist()),
            }

    # Before falling back to a generic prefix, preserve compound electrode
    # identities such as RSUB-PHG.  This prevents PHG neurons from being
    # ambiguously matched to both LPHGP and RSUBPHG localization rows.
    electrode_stem = _electrode_stem_from_neuron_name(neuron_name)
    if electrode_stem:
        localization_stems = loc_df[electrode_col].map(
            _electrode_stem_from_localization
        )
        stem_matches = loc_df[localization_stems == electrode_stem]

        if len(stem_matches) == 1:
            row = stem_matches.iloc[0]
            return {
                "Electrode Contact": contact or electrode_stem,
                "BIPOLAR": _clean_bipolar_value(row[bipolar_col]),
                "Localization Match Status": "OK_ELECTRODE_STEM",
                "Localization Match Count": 1,
                "Matched Electrode": str(row[electrode_col]),
            }

        if len(stem_matches) > 1:
            values = sorted(
                {_clean_bipolar_value(v) for v in stem_matches[bipolar_col]}
            )
            if len(values) == 1:
                return {
                    "Electrode Contact": contact or electrode_stem,
                    "BIPOLAR": values[0],
                    "Localization Match Status": "OK_MULTIPLE_STEM_SAME_BIPOLAR",
                    "Localization Match Count": len(stem_matches),
                    "Matched Electrode": " | ".join(
                        stem_matches[electrode_col].astype(str).tolist()
                    ),
                }
            return {
                "Electrode Contact": contact or electrode_stem,
                "BIPOLAR": "UNKNOWN",
                "Localization Match Status": "ERROR_ELECTRODE_STEM_CONFLICT",
                "Localization Match Count": len(stem_matches),
                "Matched Electrode": " | ".join(
                    stem_matches[electrode_col].astype(str).tolist()
                ),
            }

    if prefix:
        prefix_matches = loc_df[_token_mask(electrode_series, prefix)]
        if prefix_matches.empty:
            # Some workbooks use e.g. GA2_RA1_micro1, so a simple contains on
            # the letter prefix can be a useful final candidate finder.
            prefix_matches = loc_df[
                electrode_series.astype(str).str.upper().str.contains(prefix, regex=False, na=False)
            ]
        if not prefix_matches.empty:
            values = sorted({_clean_bipolar_value(v) for v in prefix_matches[bipolar_col]})
            if len(values) == 1:
                return {
                    "Electrode Contact": contact or prefix,
                    "BIPOLAR": values[0],
                    "Localization Match Status": "OK_PREFIX_SAME_BIPOLAR",
                    "Localization Match Count": len(prefix_matches),
                    "Matched Electrode": " | ".join(prefix_matches[electrode_col].astype(str).tolist()),
                }
            return {
                "Electrode Contact": contact or prefix,
                "BIPOLAR": "UNKNOWN",
                "Localization Match Status": "ERROR_PREFIX_AMBIGUOUS_BIPOLAR",
                "Localization Match Count": len(prefix_matches),
                "Matched Electrode": " | ".join(prefix_matches[electrode_col].astype(str).tolist()),
            }

    return {
        "Electrode Contact": contact or prefix or "UNKNOWN",
        "BIPOLAR": "UNKNOWN",
        "Localization Match Status": "ERROR_NO_MATCH",
        "Localization Match Count": 0,
        "Matched Electrode": "",
    }


def build_combined_table(
    summary_paths: list[Path],
    localization_files: dict[str, Path],
) -> tuple[pd.DataFrame, pd.DataFrame]:
    frames: list[pd.DataFrame] = []
    qc_rows: list[dict[str, object]] = []
    patient_sources: dict[str, Path] = {}

    for summary_path in summary_paths:
        patient_id = _patient_id_from_output_path(summary_path)
        if patient_id in patient_sources:
            raise ValueError(
                "Duplicate patient outputs would double-count neurons:\n"
                f"  {patient_id}: {patient_sources[patient_id]}\n"
                f"  {patient_id}: {summary_path}"
            )
        patient_sources[patient_id] = summary_path

        if patient_id not in localization_files:
            raise FileNotFoundError(
                f"No source localization workbook found/mapped for {patient_id}."
            )
        loc_path = localization_files[patient_id]
        loc_df, electrode_col, bipolar_col = _load_source_localization(loc_path)

        df = pd.read_csv(summary_path)
        df.columns = [str(c).strip() for c in df.columns]
        required = {"Neuron Name", *(m[0] for m in METRICS)}
        missing = sorted(required - set(df.columns))
        if missing:
            raise ValueError(f"{summary_path} is missing columns: {missing}")

        assignments: list[dict[str, object]] = []
        for neuron_name in df["Neuron Name"].astype(str):
            lookup = _lookup_bipolar_for_neuron(
                neuron_name, loc_df, electrode_col, bipolar_col
            )
            lookup.update({
                "Patient ID": patient_id,
                "Neuron Name": neuron_name,
                "Localization File": str(loc_path),
                "Region Source Column": bipolar_col,
            })
            assignments.append(lookup)
            qc_rows.append(dict(lookup))

        assign_df = pd.DataFrame(assignments)
        merged = df.merge(
            assign_df[["Neuron Name", "Electrode Contact", "BIPOLAR"]],
            on="Neuron Name",
            how="left",
            validate="one_to_one",
        )
        merged.insert(0, "Patient ID", patient_id)
        merged.insert(1, "Patient Output Folder", summary_path.parent.parent.name)
        merged["Is MTL"] = merged["BIPOLAR"].isin(MTL_REGIONS)
        merged["Source Summary CSV"] = str(summary_path)
        merged["Source Localization File"] = str(loc_path)
        frames.append(merged)

    combined = pd.concat(frames, ignore_index=True)
    qc = pd.DataFrame(qc_rows)
    return combined, qc


# -----------------------------------------------------------------------------
# Region selection and counts
# -----------------------------------------------------------------------------

def _scope_df(df: pd.DataFrame, scope: str) -> pd.DataFrame:
    if scope.lower() == "global":
        return df.copy()
    scope_u = scope.upper()
    if scope_u == "MTL":
        return df[df["BIPOLAR"].isin(MTL_REGIONS)].copy()
    return df[df["BIPOLAR"] == scope_u].copy()


def write_region_counts(combined: pd.DataFrame, scopes: list[str], out_path: Path) -> None:
    rows = []
    for scope in scopes:
        d = _scope_df(combined, scope)
        rows.append({
            "Scope": scope,
            "Region Source": "exact BIPOLAR column",
            "Patients": int(d["Patient ID"].nunique()),
            "Neurons": int(len(d)),
            "Pre Significant": int(d["Pre-Stim Significant"].fillna(False).astype(bool).sum())
                if "Pre-Stim Significant" in d.columns else np.nan,
            "Post Significant": int(d["Post-Stim Significant"].fillna(False).astype(bool).sum())
                if "Post-Stim Significant" in d.columns else np.nan,
        })
    pd.DataFrame(rows).to_csv(out_path, index=False)


# -----------------------------------------------------------------------------
# Participant-level Wilcoxon signed-rank tests versus zero
# -----------------------------------------------------------------------------

def _wilcoxon_asymptotic(x: np.ndarray):
    """Run a two-sided Wilcoxon test using the normal/asymptotic approximation.

    SciPy historically called this method ``"approx"`` and newer versions also
    accept ``"asymptotic"``.  We try the newer spelling first and fall back to
    ``"approx"`` for compatibility with older pipeline environments.
    """
    kwargs = dict(
        zero_method="wilcox",
        correction=False,
        alternative="two-sided",
    )

    try:
        return wilcoxon(x, method="asymptotic", **kwargs)
    except (TypeError, ValueError):
        return wilcoxon(x, method="approx", **kwargs)


def _wilcoxon_summary(values: pd.Series) -> dict[str, object]:
    """Summarize neuron-level t-scores with a signed Wilcoxon Z statistic.

    Scientific question
    -------------------
    Within one participant and one analysis scope (for example HPC PRE), are
    that participant's neuron-level t-scores consistently shifted away from 0?

    The standard two-sided Wilcoxon result uses the smaller of W+ and W-, so
    SciPy's normal-approximation z-statistic is non-positive.  To obtain a
    participant-level *directional* Z, we restore the sign from W+ - W-:

        signed_z = sign(W+ - W-) * abs(z_scipy)

    Therefore:
        signed_z > 0  -> positive neuronal t-scores dominate the signed ranks
        signed_z < 0  -> negative neuronal t-scores dominate the signed ranks
        signed_z = 0  -> balanced/all-zero case

    This Z is a standardized evidence statistic, not an effect-size estimate.
    """
    x = pd.to_numeric(values, errors="coerce").to_numpy(dtype=float)
    x = x[np.isfinite(x)]
    n_total = int(len(x))

    empty = {
        "N Neurons": 0,
        "N Nonzero": 0,
        "N Zero": 0,
        "Mean T-Score": np.nan,
        "Median T-Score": np.nan,
        "W Plus": np.nan,
        "W Minus": np.nan,
        "Signed Rank Score (W+ - W-)": np.nan,
        "Rank-Biserial Effect": np.nan,
        "Wilcoxon W": np.nan,
        "SciPy Two-Sided Z": np.nan,
        "Signed Wilcoxon Z": np.nan,
        "Wilcoxon P": np.nan,
        "P < 0.05 (uncorrected)": False,
        "Direction": "NO_DATA",
        "Small-N Note": "NO_DATA",
    }

    if n_total == 0:
        return empty

    nonzero = x[x != 0]
    n_nonzero = int(len(nonzero))
    n_zero = n_total - n_nonzero
    mean_t = float(np.mean(x))
    median_t = float(np.median(x))

    if n_nonzero == 0:
        return {
            "N Neurons": n_total,
            "N Nonzero": 0,
            "N Zero": n_zero,
            "Mean T-Score": mean_t,
            "Median T-Score": median_t,
            "W Plus": 0.0,
            "W Minus": 0.0,
            "Signed Rank Score (W+ - W-)": 0.0,
            "Rank-Biserial Effect": 0.0,
            "Wilcoxon W": 0.0,
            "SciPy Two-Sided Z": 0.0,
            "Signed Wilcoxon Z": 0.0,
            "Wilcoxon P": 1.0,
            "P < 0.05 (uncorrected)": False,
            "Direction": "BALANCED_OR_ZERO",
            "Small-N Note": "ALL_ZERO",
        }

    # Wilcoxon signed ranks after zero differences are removed (zero_method='wilcox').
    ranks = rankdata(np.abs(nonzero), method="average")
    w_plus = float(ranks[nonzero > 0].sum())
    w_minus = float(ranks[nonzero < 0].sum())
    signed_rank = w_plus - w_minus
    denom = w_plus + w_minus
    rank_biserial = float(signed_rank / denom) if denom else 0.0

    result = _wilcoxon_asymptotic(x)
    p = float(result.pvalue)
    stat = float(result.statistic)

    raw_z = getattr(result, "zstatistic", None)
    if raw_z is None or not np.isfinite(raw_z):
        raise RuntimeError(
            "SciPy did not return a zstatistic for the asymptotic Wilcoxon test. "
            "Please use a SciPy version that exposes WilcoxonResult.zstatistic "
            "for method='asymptotic'/'approx'."
        )
    raw_z = float(raw_z)

    direction_sign = float(np.sign(signed_rank))
    signed_z = float(abs(raw_z) * direction_sign) if direction_sign else 0.0

    if signed_rank > 0:
        direction = "POSITIVE"
    elif signed_rank < 0:
        direction = "NEGATIVE"
    else:
        direction = "BALANCED"

    # This is only a warning.  We do not drop small-N participant/region cells.
    small_n_note = "LOW_POWER_N<6" if n_nonzero < 6 else ""

    return {
        "N Neurons": n_total,
        "N Nonzero": n_nonzero,
        "N Zero": n_zero,
        "Mean T-Score": mean_t,
        "Median T-Score": median_t,
        "W Plus": w_plus,
        "W Minus": w_minus,
        "Signed Rank Score (W+ - W-)": signed_rank,
        "Rank-Biserial Effect": rank_biserial,
        "Wilcoxon W": stat,
        "SciPy Two-Sided Z": raw_z,
        "Signed Wilcoxon Z": signed_z,
        "Wilcoxon P": p,
        "P < 0.05 (uncorrected)": bool(p < 0.05),
        "Direction": direction,
        "Small-N Note": small_n_note,
    }


def write_participant_wilcoxon(
    combined: pd.DataFrame,
    scopes: list[str],
    out_path: Path,
    wide_out_path: Path,
) -> None:
    """Write long- and wide-format participant-level PRE/POST Wilcoxon results."""
    patients = sorted(combined["Patient ID"].astype(str).unique())
    rows: list[dict[str, object]] = []

    for scope in scopes:
        scope_df = _scope_df(combined, scope)

        # Only write participant/scope combinations that actually contain neurons.
        for patient in patients:
            patient_df = scope_df[scope_df["Patient ID"].astype(str) == patient]
            if patient_df.empty:
                continue

            for metric_col, window in WILCOXON_METRICS:
                values = (
                    patient_df[metric_col]
                    if metric_col in patient_df.columns
                    else pd.Series(dtype=float)
                )
                summary = _wilcoxon_summary(values)
                rows.append({
                    "Patient ID": patient,
                    "Scope": scope,
                    "Window": window,
                    "Metric": metric_col,
                    **summary,
                })

    long_df = pd.DataFrame(rows)
    long_df.to_csv(out_path, index=False)

    # Wide file: one row per participant x scope, easier to inspect/plot later.
    wide_rows: list[dict[str, object]] = []
    for (patient, scope), group in long_df.groupby(["Patient ID", "Scope"], sort=True):
        row: dict[str, object] = {
            "Patient ID": patient,
            "Scope": scope,
        }

        for window in ("PRE", "POST"):
            g = group[group["Window"] == window]
            if g.empty:
                continue
            r = g.iloc[0]
            for col in [
                "N Neurons",
                "N Nonzero",
                "Mean T-Score",
                "Median T-Score",
                "Signed Wilcoxon Z",
                "Wilcoxon P",
                "Rank-Biserial Effect",
                "Direction",
                "Small-N Note",
            ]:
                row[f"{window} {col}"] = r[col]

        wide_rows.append(row)

    pd.DataFrame(wide_rows).to_csv(wide_out_path, index=False)


# -----------------------------------------------------------------------------
# Plotting
# -----------------------------------------------------------------------------

def _load_or_make_patient_colors(
    cross_root: Path,
    patients: list[str],
) -> dict[str, str]:
    """Maintain persistent patient colors across cohort refreshes.

    Existing patient assignments are never changed. New patients receive the
    next unused color. Historical assignments remain in patient_color_key.csv
    even if a patient is temporarily absent from the current cohort.
    """
    key_path = cross_root / "patient_color_key.csv"
    old_map: dict[str, str] = {}

    if key_path.exists():
        old = pd.read_csv(key_path)
        if {"Patient ID", "Color"}.issubset(old.columns):
            old_map = dict(
                zip(
                    old["Patient ID"].astype(str),
                    old["Color"].astype(str),
                )
            )

    colors = dict(old_map)
    new_patients = [p for p in sorted(patients) if p not in colors]

    # Use tab20 first, then tab20b/tab20c if the cohort grows beyond 20.
    palette: list[str] = []
    for cmap_name in ("tab20", "tab20b", "tab20c"):
        cmap = plt.get_cmap(cmap_name)
        for i in range(cmap.N):
            color = matplotlib.colors.to_hex(cmap(i))
            if color not in palette:
                palette.append(color)

    used_colors = set(colors.values())
    available_colors = [c for c in palette if c not in used_colors]

    for patient in new_patients:
        if not available_colors:
            raise ValueError(
                "No unused patient colors remain in the configured palettes. "
                "Extend _load_or_make_patient_colors before adding more patients."
            )
        color = available_colors.pop(0)
        colors[patient] = color
        print(f"New patient color: {patient} -> {color}")

    pd.DataFrame(
        [
            {"Patient ID": patient, "Color": colors[patient]}
            for patient in sorted(colors)
        ]
    ).to_csv(key_path, index=False)

    return {patient: colors[patient] for patient in patients}


def _finite_values(df: pd.DataFrame) -> np.ndarray:
    chunks = []
    for metric, _ in METRICS:
        vals = pd.to_numeric(df[metric], errors="coerce").to_numpy(dtype=float)
        vals = vals[np.isfinite(vals)]
        if len(vals):
            chunks.append(vals)
    return np.concatenate(chunks) if chunks else np.array([0.0])


def _ylims_for(df: pd.DataFrame) -> tuple[float, float]:
    vals = _finite_values(df)
    lo = float(np.min(vals))
    hi = float(np.max(vals))
    if lo == hi:
        lo -= 1.0
        hi += 1.0
    pad = max(0.25, 0.08 * (hi - lo))
    return lo - pad, hi + pad


def _legend_handles(patient_colors: dict[str, str], patients: list[str]) -> list[Line2D]:
    return [
        Line2D(
            [0], [0], marker="o", color="none",
            markerfacecolor=patient_colors[p], markeredgecolor="white",
            markersize=7, label=p,
        )
        for p in patients
    ]


def _draw_panel(
    fig: plt.Figure,
    spec,
    df: pd.DataFrame,
    metric: str,
    metric_short: str,
    *,
    colored: bool,
    patient_colors: dict[str, str],
    ylims: tuple[float, float],
    seed: int,
) -> None:
    sub = spec.subgridspec(1, 2, width_ratios=[4.0, 1.35], wspace=0.04)
    ax = fig.add_subplot(sub[0, 0])
    hist = fig.add_subplot(sub[0, 1], sharey=ax)

    clean = df.copy()
    clean[metric] = pd.to_numeric(clean[metric], errors="coerce")
    clean = clean[np.isfinite(clean[metric])]

    if clean.empty:
        ax.text(0.5, 0.5, "No data", ha="center", va="center", transform=ax.transAxes)
        hist.axis("off")
        ax.set_title(metric_short)
        ax.set_ylim(*ylims)
        return

    rng = np.random.default_rng(seed)
    jitter = rng.uniform(-0.26, 0.26, size=len(clean))
    y = clean[metric].to_numpy(float)

    colors = (
        [patient_colors[str(p)] for p in clean["Patient ID"]]
        if colored else ["#2c3e50"] * len(clean)
    )

    ax.scatter(
        jitter, y, s=18, c=colors, alpha=0.72,
        edgecolors="white", linewidths=0.25, zorder=2,
    )

    mean = float(clean[metric].mean())
    sem = float(clean[metric].sem()) if len(clean) > 1 else 0.0
    ax.errorbar(
        0, mean, yerr=sem, color="#d62728", capsize=5,
        elinewidth=2.1, capthick=2.1, marker="_", markersize=16, zorder=4,
    )

    hist.hist(y, bins=20, orientation="horizontal", color="0.55", alpha=0.70)

    for a in (ax, hist):
        a.axhline(0, color="0.55", linewidth=0.9, alpha=0.65, zorder=1)
        a.set_ylim(*ylims)
        a.grid(axis="y", alpha=0.12, linewidth=0.7)

    ax.set_xlim(-0.45, 0.45)
    ax.set_xticks([])
    ax.set_title(
        f"{metric_short}\nN={len(clean)} neurons, {clean['Patient ID'].nunique()} patients",
        fontsize=10,
    )
    ax.set_ylabel(metric, fontsize=9)
    hist.set_xlabel("Count", fontsize=8)
    hist.tick_params(axis="y", left=False, labelleft=False)
    hist.tick_params(axis="x", labelsize=7)
    ax.spines[["top", "right", "bottom"]].set_visible(False)
    hist.spines[["top", "right", "left"]].set_visible(False)


def make_scope_figure(
    combined: pd.DataFrame,
    scope: str,
    out_path: Path,
    *,
    colored: bool,
    patient_colors: dict[str, str],
    all_patients: list[str],
) -> None:
    df = _scope_df(combined, scope)
    if df.empty:
        return

    fig = plt.figure(figsize=(14.5, 5.2))
    outer = fig.add_gridspec(1, 3, wspace=0.32)
    ylims = _ylims_for(df)

    for j, (metric, short) in enumerate(METRICS):
        _draw_panel(
            fig, outer[0, j], df, metric, short,
            colored=colored, patient_colors=patient_colors,
            ylims=ylims, seed=1000 + j,
        )

    fig.suptitle(f"{scope} — cross-patient neuron t-scores (BIPOLAR only)", fontsize=14, y=1.01)

    if colored:
        # Show all cohort colors consistently, even when a patient contributes
        # no neurons to this particular region.
        handles = _legend_handles(patient_colors, all_patients)
        fig.legend(
            handles=handles, loc="lower center", bbox_to_anchor=(0.5, -0.055),
            ncol=min(6, max(1, len(handles))), frameon=False, fontsize=8,
        )
        fig.subplots_adjust(bottom=0.17)
    else:
        fig.subplots_adjust(bottom=0.12)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=300, bbox_inches="tight")
    plt.close(fig)


def make_poster_grid(
    combined: pd.DataFrame,
    out_path: Path,
    *,
    colored: bool,
    patient_colors: dict[str, str],
    all_patients: list[str],
) -> None:
    available = [_scope_df(combined, scope) for scope in POSTER_SCOPES]
    union = pd.concat([x for x in available if not x.empty], ignore_index=True)
    if union.empty:
        return

    fig = plt.figure(figsize=(14.5, 13.5))
    outer = fig.add_gridspec(3, 3, hspace=0.44, wspace=0.30)
    ylims = _ylims_for(union)

    for i, scope in enumerate(POSTER_SCOPES):
        df = _scope_df(combined, scope)
        for j, (metric, short) in enumerate(METRICS):
            _draw_panel(
                fig, outer[i, j], df, metric, short,
                colored=colored, patient_colors=patient_colors,
                ylims=ylims, seed=2000 + i * 10 + j,
            )
        fig.text(
            0.005, 0.825 - i * 0.305, scope, rotation=90,
            va="center", ha="left", fontsize=14, fontweight="bold",
        )

    fig.suptitle("Poster-style cross-patient t-score distributions (BIPOLAR only)", fontsize=16, y=0.995)

    if colored:
        handles = _legend_handles(patient_colors, all_patients)
        fig.legend(
            handles=handles, loc="lower center", bbox_to_anchor=(0.5, 0.005),
            ncol=min(6, max(1, len(handles))), frameon=False, fontsize=8,
        )
        fig.subplots_adjust(bottom=0.07, top=0.95)
    else:
        fig.subplots_adjust(bottom=0.04, top=0.95)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=300, bbox_inches="tight")
    plt.close(fig)


# -----------------------------------------------------------------------------
# Main generation
# -----------------------------------------------------------------------------

def generate_cross_patient_plots(
    outputs_root: str | Path,
    *,
    output_dir: str | Path | None = None,
    localizations_root: str | Path | None = None,
    localization_map_csv: str | Path | None = None,
    exclude_substrings: Iterable[str] = (),
    min_neurons: int = 1,
    min_patients: int = 1,
) -> Path:
    outputs_root = Path(outputs_root)
    cross_root = Path(output_dir) if output_dir is not None else outputs_root / "cross_patient"
    neutral_dir = cross_root / "neutral"
    colored_dir = cross_root / "colored"
    neutral_dir.mkdir(parents=True, exist_ok=True)
    colored_dir.mkdir(parents=True, exist_ok=True)

    summary_paths = discover_summary_files(outputs_root, exclude_substrings)

    if localization_map_csv:
        localization_files = load_localization_map_csv(Path(localization_map_csv))
    elif localizations_root:
        localization_files = discover_localization_files(Path(localizations_root))
    else:
        raise ValueError(
            "BIPOLAR-only analysis requires either --localizations-root or "
            "--localization-map-csv so the source localization workbooks can be read directly."
        )

    needed_patients = sorted({_patient_id_from_output_path(p) for p in summary_paths})
    missing_loc = [p for p in needed_patients if p not in localization_files]
    if missing_loc:
        raise FileNotFoundError(
            "Missing source localization workbook(s) for: " + ", ".join(missing_loc)
        )

    combined, qc = build_combined_table(summary_paths, localization_files)
    qc.to_csv(cross_root / "localization_qc.csv", index=False)

    error_mask = qc["Localization Match Status"].astype(str).str.startswith("ERROR")
    if error_mask.any():
        bad = qc[error_mask]
        counts = bad.groupby(["Patient ID", "Localization Match Status"]).size()
        raise ValueError(
            "BIPOLAR localization QC failed. No plots/statistics were generated.\n"
            f"Inspect: {cross_root / 'localization_qc.csv'}\n\n"
            + counts.to_string()
        )

    # This table is the authoritative source for every cross-patient plot/test.
    combined.to_csv(cross_root / "combined_neuron_summary.csv", index=False)

    patients = sorted(combined["Patient ID"].dropna().astype(str).unique())
    patient_colors = _load_or_make_patient_colors(cross_root, patients)

    atomic_regions = sorted(
        r for r in combined["BIPOLAR"].dropna().astype(str).unique()
        if r not in {"", "UNKNOWN", "NAN"}
    )
    scopes = ["global"] + atomic_regions
    if "MTL" not in scopes:
        scopes.append("MTL")

    write_region_counts(combined, scopes, cross_root / "region_counts.csv")
    write_participant_wilcoxon(
        combined,
        scopes,
        cross_root / "participant_wilcoxon_pre_post.csv",
        cross_root / "participant_wilcoxon_pre_post_wide.csv",
    )

    plot_scopes = []
    for scope in scopes:
        d = _scope_df(combined, scope)
        if len(d) >= min_neurons and d["Patient ID"].nunique() >= min_patients:
            plot_scopes.append(scope)

    make_poster_grid(
        combined,
        neutral_dir / "poster_HPC_MTL_FC.png",
        colored=False,
        patient_colors=patient_colors,
        all_patients=patients,
    )
    make_poster_grid(
        combined,
        colored_dir / "poster_HPC_MTL_FC.png",
        colored=True,
        patient_colors=patient_colors,
        all_patients=patients,
    )

    for scope in plot_scopes:
        safe = scope.replace("/", "-")
        make_scope_figure(
            combined, scope,
            neutral_dir / f"{safe}_post_pre_diff.png",
            colored=False,
            patient_colors=patient_colors,
            all_patients=patients,
        )
        make_scope_figure(
            combined, scope,
            colored_dir / f"{safe}_post_pre_diff.png",
            colored=True,
            patient_colors=patient_colors,
            all_patients=patients,
        )

    print(f"Cross-patient aggregation complete: {cross_root}")
    print(f"Patients: {len(patients)} | Neurons: {len(combined)}")
    print("Region source: exact BIPOLAR column from source localization workbooks")
    print(f"Wilcoxon output: {cross_root / 'participant_wilcoxon_pre_post.csv'}")
    print(f"Wilcoxon wide output: {cross_root / 'participant_wilcoxon_pre_post_wide.csv'}")
    print(f"Plotted scopes: {', '.join(plot_scopes)}")
    return cross_root



def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Aggregate existing patient neuron summaries using ONLY the source "
            "localization BIPOLAR column, and compute participant PRE/POST "
            "signed standardized Wilcoxon Z statistics versus zero."
        )
    )
    parser.add_argument(
        "--outputs-root",
        required=True,
        help="Folder containing patient output folders with statistics/neuron_summary.csv.",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help=(
            "Folder where cross-patient outputs will be written. "
            "Default: <outputs-root>/cross_patient."
        ),
    )

    loc_group = parser.add_mutually_exclusive_group(required=True)
    loc_group.add_argument(
        "--localizations-root",
        help="Root to recursively search for sub-*_localizations.xlsx workbooks.",
    )
    loc_group.add_argument(
        "--localization-map-csv",
        help="CSV with columns 'Patient ID' and 'Localization File'.",
    )

    parser.add_argument(
        "--exclude-substring",
        action="append",
        default=[],
        help=(
            "Ignore output paths containing this substring. Repeatable. "
            "No default path exclusion; _box is treated as provenance and is "
            "used when no non-Box output exists for that patient."
        ),
    )
    parser.add_argument("--min-neurons", type=int, default=1)
    parser.add_argument("--min-patients", type=int, default=1)
    args = parser.parse_args()

    generate_cross_patient_plots(
        args.outputs_root,
        output_dir=args.output_dir,
        localizations_root=args.localizations_root,
        localization_map_csv=args.localization_map_csv,
        exclude_substrings=args.exclude_substring,
        min_neurons=args.min_neurons,
        min_patients=args.min_patients,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())