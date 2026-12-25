#!/usr/bin/env python3
"""
Experimental per-patient launcher for legacy MovieParadigm patients.

This is intentionally SEPARATE from the stable running/setup_and_run.py.

What is different
-----------------
If the selected patient folder has no existing behavioral CSV
(*clip*refined*.csv or *TTL_table.csv), this launcher can create a behavioral
CSV directly from a MovieParadigm memory-test MAT file containing:

    TRIAL_ID
    trial_struct

The generated CSV is then passed into the SAME data_io.ttl_table_parser and the
same downstream pipeline used for normal patients.

Important scientific guardrails
-------------------------------
- This route does NOT use the PI TTL-parser ZIP and does NOT use a .nev file.
- It is experimental until validated against a known-good patient (P570).
- Valid recognition responses are 1=NO/forgotten and 2=YES/remembered,
  validated against P570's known-good TTL-derived table.
- A SMALL number of 0/-1 responses may be treated as genuine no-response
  timeouts only when their reaction times are at least 9.5 seconds. Those
  trials are dropped rather than labeled remembered/forgotten.
- If more than 5% of trials have invalid response codes, or any invalid-coded
  trial has an ordinary (<9.5 s) reaction time, conversion stops. This rejects
  the abnormal response-storage patterns observed in P551/P553/P561.
- It preserves frameOn/frameOff and clipStartTime/clipEndTime from the memtest.
- The standard pipeline still filters to movieID == 1, exactly as before.
- Missing movie-alignment JSON can still be entered manually, using the same
  strict single-segment manual-metadata path as the stable launcher.

Recommended first use
---------------------
Run P570 with --convert-only, then compare the generated memtest-derived table
against P570's known-good existing New Script Output/570/data/trial_table.csv.
Only use this route for new legacy patients after that validation passes.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.io import loadmat

import tkinter as tk
from tkinter import filedialog


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from .config import PIPELINE_ANALYSIS_CONFIG
    from .folder_discovery import (
        build_patient_dict,
        confirm_run,
        discover_patient_folder,
        print_run_summary,
        run_preprocessing_if_needed,
        validate_patient_folder,
    )
    from .pipeline_executor import (
        analysis_dict_to_config,
        patient_dict_to_config,
        plan_patient_pipeline,
        run_pipeline,
    )
    from data_io.ttl_table_parser import build_trial_table
except ImportError:  # pragma: no cover
    from config import PIPELINE_ANALYSIS_CONFIG
    from folder_discovery import (
        build_patient_dict,
        confirm_run,
        discover_patient_folder,
        print_run_summary,
        run_preprocessing_if_needed,
        validate_patient_folder,
    )
    from pipeline_executor import (
        analysis_dict_to_config,
        patient_dict_to_config,
        plan_patient_pipeline,
        run_pipeline,
    )
    from data_io.ttl_table_parser import build_trial_table


DEFAULT_MANUAL_FPS = 29.97
DEFAULT_MOVIE_24_END_S = 2479.392
MEMTEST_TIMEOUT_MIN_S = 9.5
MEMTEST_MAX_INVALID_FRACTION = 0.05
MEMTEST_REQUIRED_FIELDS = (
    "resp_answer",
    "resp_time",
    "trigger_trial_start_getsecs",
    "trigger_trial_end_getsecs",
    "clip_start_time",
    "clip_end_time",
)


# -----------------------------------------------------------------------------
# Generic prompts / pickers
# -----------------------------------------------------------------------------

def _choose_patient_folders() -> list[Path]:
    root = tk.Tk()
    root.withdraw()
    folders: list[Path] = []
    try:
        while True:
            folder = filedialog.askdirectory(
                title="Select a patient folder (Cancel when finished)"
            )
            if not folder:
                break
            path = Path(folder)
            if path not in folders:
                folders.append(path)
    finally:
        root.destroy()
    return folders


def _choose_output_root(patient_folders: list[Path]) -> Path:
    root = tk.Tk()
    root.withdraw()
    try:
        initial_dir = (
            patient_folders[0].resolve().parent if patient_folders else Path.cwd()
        )
        folder = filedialog.askdirectory(
            title=(
                "Select shared patient OUTPUT folder "
                "(existing patients can already be here)"
            ),
            initialdir=str(initial_dir),
        )
    finally:
        root.destroy()

    if not folder:
        raise RuntimeError("No output folder selected.")

    output_root = Path(folder)
    output_root.mkdir(parents=True, exist_ok=True)
    return output_root


def _choose_memtest_file(patient_folder: Path) -> Path:
    root = tk.Tk()
    root.withdraw()
    try:
        filename = filedialog.askopenfilename(
            title=(
                f"Select PRE-SLEEP memory-test MAT for {patient_folder.name}"
            ),
            initialdir=str(patient_folder),
            filetypes=[("MATLAB MAT files", "*.mat"), ("All files", "*")],
        )
    finally:
        root.destroy()

    if not filename:
        raise RuntimeError("No memtest MAT selected.")
    return Path(filename)


def _infer_patient_id_from_folder(folder: Path) -> str | None:
    match = re.match(r"^P?(\d+)", folder.name, flags=re.IGNORECASE)
    return match.group(1) if match else None


def _prompt_float(label: str, *, default: float | None = None) -> float:
    while True:
        prompt = f"{label}: " if default is None else f"{label} [{default}]: "
        raw = input(prompt).strip()
        if raw == "" and default is not None:
            return float(default)
        try:
            value = float(raw)
        except ValueError:
            print("  Please enter a number.")
            continue
        if not math.isfinite(value):
            print("  Value must be finite.")
            continue
        return value


def _prompt_manual_patient_id(folder: Path) -> int:
    inferred = _infer_patient_id_from_folder(folder)
    while True:
        if inferred is not None:
            raw = input(f"Patient ID [{inferred}]: ").strip() or inferred
        else:
            raw = input("Patient ID: ").strip()
        match = re.fullmatch(r"P?(\d+)", raw, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
        print("  Enter the numeric patient ID, for example 562 or P562.")


# -----------------------------------------------------------------------------
# Manual movie-alignment JSON (same concept as stable launcher)
# -----------------------------------------------------------------------------

def _existing_jsons(folder: Path) -> list[Path]:
    return sorted(path for path in folder.glob("*.json") if path.is_file())


def _create_manual_metadata_json(patient_folder: Path) -> Path:
    print()
    print("=" * 72)
    print("NO JSON FOUND - MANUAL LEGACY MOVIE METADATA")
    print("=" * 72)
    print(f"Patient folder : {patient_folder}")
    print()
    print(
        "Single-segment mode only. Enter values from the authoritative source "
        "(for example the Fried Lab Movie sheet)."
    )
    print()

    patient_id = _prompt_manual_patient_id(patient_folder)
    movie_start_s = _prompt_float(
        "Movie start relative to neural recording start (seconds)"
    )
    drift_rate = _prompt_float("Drift rate")
    segment_start_s = _prompt_float(
        "Movie segment start (video seconds)", default=0.0
    )
    print(
        "For a standard full Movie 24 viewing, press Enter to use "
        f"{DEFAULT_MOVIE_24_END_S} s."
    )
    print(
        "If this patient watched only part of the movie or had multiple "
        "segments, enter the actual value instead; do not use the default."
    )
    segment_end_s = _prompt_float(
        "Movie segment end (video seconds)",
        default=DEFAULT_MOVIE_24_END_S,
    )

    if segment_end_s <= segment_start_s:
        raise ValueError("Movie segment end must be greater than movie segment start.")
    if abs(segment_start_s) > 1e-12:
        raise ValueError(
            "Manual metadata mode supports only a segment starting at video time 0. "
            "No JSON was written."
        )

    fps = _prompt_float("Video FPS", default=DEFAULT_MANUAL_FPS)
    if fps <= 0:
        raise ValueError("FPS must be greater than zero.")

    output_path = patient_folder / f"{patient_id}_manual_movie_start_time.json"
    metadata = {
        "pID": patient_id,
        "rec_t0_unix": 0.0,
        "start_unix": [movie_start_s],
        "gsheet_start": [movie_start_s],
        "start_rel_rec": [movie_start_s],
        "gsheet_drift_rate": [drift_rate],
        "vid_segment": [[segment_start_s, segment_end_s]],
        "fps": fps,
        "time_units": "seconds",
        "drift_correction_multiplier": [1.0 + drift_rate],
        "manual_metadata": True,
        "manual_timing_coordinate_system": (
            "relative_seconds_from_neural_recording_start"
        ),
        "manual_movie_start_relative_to_recording_s": movie_start_s,
        "json_created": datetime.now().astimezone().isoformat(timespec="seconds"),
        "note": (
            "Legacy/manual metadata generated by setup_and_run_memtest.py. "
            "rec_t0_unix=0 and start_unix is relative so their difference "
            "equals the supplied movie start relative to neural recording start."
        ),
    }

    print()
    print("-" * 72)
    print("MANUAL MOVIE METADATA SUMMARY")
    print("-" * 72)
    print(f"Patient ID       : {patient_id}")
    print(f"Movie start      : {movie_start_s:.9g} s after recording start")
    print(f"Drift rate       : {drift_rate:.9g}")
    print(f"Movie segment    : {segment_start_s:.9g} -> {segment_end_s:.9g} s")
    print(f"FPS              : {fps:.9g}")
    print(f"JSON             : {output_path}")
    print("-" * 72)

    answer = input("Write this JSON and continue? [Y/n]: ").strip().lower()
    if answer not in ("", "y", "yes"):
        raise RuntimeError("Manual metadata entry cancelled by user.")

    output_path.write_text(json.dumps(metadata, indent=4) + "\n", encoding="utf-8")
    print(f"Manual metadata written: {output_path}")
    return output_path


def _ensure_patient_json(patient_folder: Path) -> Path:
    existing = _existing_jsons(patient_folder)
    if len(existing) == 1:
        return existing[0]
    if len(existing) > 1:
        raise RuntimeError(
            "Expected exactly one JSON in patient folder, but found:\n"
            + "\n".join(f"  {path.name}" for path in existing)
        )

    print(f"\nNo JSON metadata found for:\n{patient_folder}")
    answer = input("Enter legacy/manual movie timing now? [Y/n]: ").strip().lower()
    if answer not in ("", "y", "yes"):
        raise RuntimeError("No JSON metadata available. Patient skipped.")
    return _create_manual_metadata_json(patient_folder)


# -----------------------------------------------------------------------------
# Memtest MAT -> refined behavioral CSV
# -----------------------------------------------------------------------------

def _existing_behavioral_tables(folder: Path) -> list[Path]:
    refined = sorted(folder.glob("*clip*refined*.csv"))
    if refined:
        return refined
    return sorted(folder.glob("*TTL_table.csv"))


def _extract_struct_field(trial_struct: Any, field: str, n_trials: int) -> np.ndarray:
    """Support both 1xN arrays of MATLAB structs and scalar structs of vectors."""
    if isinstance(trial_struct, np.ndarray):
        flat = list(trial_struct.flat)
        if len(flat) == n_trials and all(hasattr(x, field) for x in flat):
            return np.asarray([getattr(x, field) for x in flat]).reshape(-1)
        if trial_struct.size == 1:
            trial_struct = flat[0]

    if hasattr(trial_struct, field):
        values = np.asarray(getattr(trial_struct, field)).reshape(-1)
        if len(values) == n_trials:
            return values

    raise ValueError(
        f"Could not extract trial_struct.{field} for {n_trials} trials."
    )


def memtest_to_behavioral_dataframe(memtest_path: Path) -> pd.DataFrame:
    """
    Convert the recognition information used by parse_TTLs.m into a CSV-ready
    table without DAQ/Unix TTL fields.

    These are the fields the PI parser itself copies from TRIAL_ID/trial_struct:
      trialNumberMat, movieID, clipID, frameOn, frameOff, response,
      reactionTimePTB, trialStartTimePTB, trialEndTimePTB,
      clipStartTime, clipEndTime.
    """
    mat = loadmat(memtest_path, squeeze_me=True, struct_as_record=False)

    missing_top = [key for key in ("TRIAL_ID", "trial_struct") if key not in mat]
    if missing_top:
        raise ValueError(
            f"Memtest is missing required variable(s): {', '.join(missing_top)}"
        )

    trial_id = np.asarray(mat["TRIAL_ID"])
    if trial_id.ndim != 2 or trial_id.shape[1] < 5:
        raise ValueError(
            f"TRIAL_ID must be a 2D array with at least 5 columns; got {trial_id.shape}."
        )

    n_trials = int(trial_id.shape[0])
    trial_struct = mat["trial_struct"]

    fields = {
        field: _extract_struct_field(trial_struct, field, n_trials)
        for field in MEMTEST_REQUIRED_FIELDS
    }

    response_numeric = pd.to_numeric(
        pd.Series(fields["resp_answer"]), errors="coerce"
    )
    reaction_time_numeric = pd.to_numeric(
        pd.Series(fields["resp_time"]), errors="coerce"
    )

    if not response_numeric.notna().all():
        raise ValueError(
            "Memtest contains missing/non-numeric resp_answer values. "
            "Conversion stopped."
        )
    if not reaction_time_numeric.notna().all():
        raise ValueError(
            "Memtest contains missing/non-numeric resp_time values. "
            "Conversion stopped."
        )

    response_values = sorted(
        int(x) for x in response_numeric.dropna().unique().tolist()
    )

    # P570 validation established 1=NO/forgotten and 2=YES/remembered.
    # Some otherwise-normal files can contain a few 0/-1 trials when the
    # participant simply timed out. We accept those ONLY when:
    #   1) invalid-coded trials are <=5% of all trials, and
    #   2) every invalid-coded trial has RT >=9.5 s.
    # This admits P557's three ~10 s no-response trials while rejecting the
    # widespread ordinary-RT 0/-1 patterns seen in P551/P553/P561.
    valid_response_mask = response_numeric.isin([1, 2])
    invalid_response_mask = ~valid_response_mask
    n_invalid = int(invalid_response_mask.sum())
    invalid_fraction = n_invalid / n_trials if n_trials else 0.0

    if n_invalid:
        invalid_codes = sorted(
            int(x)
            for x in response_numeric[invalid_response_mask].unique().tolist()
        )
        invalid_rts = reaction_time_numeric[invalid_response_mask]

        too_many_invalid = invalid_fraction > MEMTEST_MAX_INVALID_FRACTION
        ordinary_rt_invalid = bool(
            (invalid_rts < MEMTEST_TIMEOUT_MIN_S).any()
        )

        if too_many_invalid or ordinary_rt_invalid:
            reasons = []
            if too_many_invalid:
                reasons.append(
                    f"{n_invalid}/{n_trials} trials "
                    f"({100.0 * invalid_fraction:.1f}%) have response codes "
                    f"outside 1/2; maximum allowed is "
                    f"{100.0 * MEMTEST_MAX_INVALID_FRACTION:.1f}%"
                )
            if ordinary_rt_invalid:
                reasons.append(
                    "at least one invalid-coded trial has reaction time "
                    f"< {MEMTEST_TIMEOUT_MIN_S:.1f} s, so the invalid code "
                    "cannot safely be treated as a timeout"
                )

            raise ValueError(
                "Memtest response coding failed safety validation. "
                f"Observed response values: {response_values}. "
                f"Invalid codes: {invalid_codes}. "
                + " ".join(reasons)
                + ". This resembles an abnormal response-storage pattern, "
                  "not a small number of genuine no-response trials."
            )

        print()
        print(
            f"Memtest contains {n_invalid} timeout/no-response trial(s) "
            f"({100.0 * invalid_fraction:.1f}%); all have RT >= "
            f"{MEMTEST_TIMEOUT_MIN_S:.1f} s."
        )
        print(
            "These trials will be DROPPED rather than assigned "
            "remembered/forgotten labels."
        )

    keep = valid_response_mask.to_numpy()
    n_kept = int(keep.sum())

    data: dict[str, Any] = {
        "experimentPhase": ["recog_task"] * n_kept,
        "trialNumber": trial_id[keep, 0],
        "trialNumberMat": trial_id[keep, 0],
        "movieID": trial_id[keep, 1],
        "clipID": trial_id[keep, 2],
        "response": response_numeric[valid_response_mask].astype(int).to_numpy(),
        "reactionTimePTB": reaction_time_numeric[valid_response_mask].to_numpy(),
        "trialStartTimePTB": np.asarray(
            fields["trigger_trial_start_getsecs"]
        )[keep],
        "trialEndTimePTB": np.asarray(
            fields["trigger_trial_end_getsecs"]
        )[keep],
        "frameOn": trial_id[keep, 3],
        "frameOff": trial_id[keep, 4],
        "clipStartTime": np.asarray(fields["clip_start_time"])[keep],
        "clipEndTime": np.asarray(fields["clip_end_time"])[keep],
        "derivedFromMemtest": [True] * n_kept,
        "sourceMemtest": [memtest_path.name] * n_kept,
    }

    # Preserve extra TRIAL_ID columns for provenance without assigning meaning.
    for idx in range(5, trial_id.shape[1]):
        data[f"TRIAL_ID_col{idx + 1}"] = trial_id[keep, idx]

    df = pd.DataFrame(data)
    df.attrs["source_trial_count"] = n_trials
    df.attrs["dropped_timeout_count"] = n_invalid

    numeric_required = [
        "trialNumber",
        "movieID",
        "clipID",
        "response",
        "frameOn",
        "frameOff",
        "clipStartTime",
        "clipEndTime",
    ]
    for col in numeric_required:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    if df[numeric_required].isna().any().any():
        bad = [col for col in numeric_required if df[col].isna().any()]
        raise ValueError(
            "Memtest conversion produced missing required values in: "
            + ", ".join(bad)
        )

    if (df["frameOff"] <= df["frameOn"]).any():
        raise ValueError("At least one trial has frameOff <= frameOn.")

    return df


def _print_memtest_summary(df: pd.DataFrame, memtest_path: Path) -> None:
    print()
    print("-" * 72)
    print("MEMTEST CONVERSION SUMMARY")
    print("-" * 72)
    print(f"Source MAT        : {memtest_path}")
    source_count = int(df.attrs.get("source_trial_count", len(df)))
    dropped_count = int(df.attrs.get("dropped_timeout_count", 0))
    print(f"Source trials     : {source_count}")
    print(f"Usable trials     : {len(df)}")
    print(f"Dropped timeouts  : {dropped_count}")
    print("Trials by movieID :")
    for movie_id, count in df["movieID"].value_counts().sort_index().items():
        print(f"  movieID {int(movie_id)}: {int(count)}")
    print("Responses          :")
    for response, count in df["response"].value_counts().sort_index().items():
        label = "NO" if int(response) == 1 else "YES" if int(response) == 2 else "?"
        print(f"  {int(response)} ({label}): {int(count)}")
    movie1 = df[pd.to_numeric(df["movieID"], errors="coerce") == 1]
    print(f"movieID 1 trials  : {len(movie1)}  <-- standard pipeline keeps these")
    print("-" * 72)


def _create_memtest_behavioral_csv(
    patient_folder: Path,
    memtest_path: Path | None = None,
) -> Path:
    if memtest_path is None:
        memtest_path = _choose_memtest_file(patient_folder)

    df = memtest_to_behavioral_dataframe(memtest_path)
    _print_memtest_summary(df, memtest_path)

    patient_id = _infer_patient_id_from_folder(patient_folder) or "patient"
    output_path = patient_folder / f"{patient_id}_memtest_clip_refined.csv"

    answer = input(
        f"Write memtest-derived behavioral CSV to\n  {output_path}\nand continue? [Y/n]: "
    ).strip().lower()
    if answer not in ("", "y", "yes"):
        raise RuntimeError("Memtest conversion cancelled by user.")

    df.to_csv(output_path, index=False)
    print(f"Memtest-derived behavioral CSV written: {output_path}")
    return output_path


def _ensure_behavioral_table(
    patient_folder: Path,
    *,
    memtest_path: Path | None = None,
) -> Path:
    existing = _existing_behavioral_tables(patient_folder)
    if len(existing) == 1:
        print(f"Using existing behavioral table: {existing[0].name}")
        return existing[0]
    if len(existing) > 1:
        raise RuntimeError(
            "Multiple behavioral tables found. Resolve them before running:\n"
            + "\n".join(f"  {p.name}" for p in existing)
        )

    print(f"\nNo TTL/refined behavioral CSV found for:\n{patient_folder}")
    answer = input(
        "Create an EXPERIMENTAL behavioral CSV from a PRE-SLEEP memtest MAT? [Y/n]: "
    ).strip().lower()
    if answer not in ("", "y", "yes"):
        raise RuntimeError("No behavioral table available. Patient skipped.")

    return _create_memtest_behavioral_csv(patient_folder, memtest_path=memtest_path)


# -----------------------------------------------------------------------------
# Validation against a known-good standardized trial_table.csv
# -----------------------------------------------------------------------------

def _read_drift_rate_from_json(patient_folder: Path) -> float:
    jsons = _existing_jsons(patient_folder)
    if len(jsons) != 1:
        raise RuntimeError(
            "Validation requires exactly one patient JSON so the same drift rate "
            "can be applied as in the normal pipeline."
        )
    meta = json.loads(jsons[0].read_text(encoding="utf-8"))
    value = meta.get("gsheet_drift_rate")
    if isinstance(value, (list, tuple)):
        if not value:
            raise ValueError("gsheet_drift_rate is empty.")
        value = value[0]
    return float(value)


def _normalized_numeric(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce")


def validate_memtest_against_trial_table(
    patient_folder: Path,
    behavioral_csv: Path,
    reference_trial_table: Path,
) -> bool:
    """
    Pass the memtest-derived CSV through the SAME build_trial_table() function
    as the real pipeline, then compare core downstream fields with a known-good
    standardized trial_table.csv.
    """
    drift = _read_drift_rate_from_json(patient_folder)
    temp_out = patient_folder / "_memtest_validation_trial_table.csv"

    derived, _ = build_trial_table(
        ttl_csv=behavioral_csv,
        output_csv=temp_out,
        drift_rate_slope=drift,
    )
    reference = pd.read_csv(reference_trial_table)

    key_cols = ["movieID", "clipID", "frameOn", "frameOff", "response", "isAccurate"]
    timing_cols = ["clipStartTime", "clipEndTime", "clipStartTimeMs", "clipEndTimeMs"]

    missing_ref = [c for c in key_cols + timing_cols if c not in reference.columns]
    missing_new = [c for c in key_cols + timing_cols if c not in derived.columns]
    if missing_ref or missing_new:
        raise ValueError(
            f"Validation columns missing. reference={missing_ref}, derived={missing_new}"
        )

    # Sort by stable trial identity before comparison.
    sort_cols = [c for c in ("movieID", "clipID", "frameOn", "frameOff") if c in derived.columns]
    new = derived.sort_values(sort_cols).reset_index(drop=True)
    ref = reference.sort_values(sort_cols).reset_index(drop=True)

    print()
    print("=" * 72)
    print("MEMTEST ROUTE VALIDATION")
    print("=" * 72)
    print(f"Reference          : {reference_trial_table}")
    print(f"Memtest-derived    : {behavioral_csv}")
    print(f"Derived rows       : {len(new)}")
    print(f"Reference rows     : {len(ref)}")

    passed = len(new) == len(ref)
    if len(new) != len(ref):
        print("ROW COUNT          : FAIL")
    else:
        print("ROW COUNT          : PASS")

    for col in key_cols:
        if len(new) != len(ref):
            ok = False
        else:
            a = _normalized_numeric(new[col])
            b = _normalized_numeric(ref[col])
            ok = a.equals(b)
        print(f"{col:<18}: {'PASS' if ok else 'FAIL'}")
        passed = passed and ok

    for col in timing_cols:
        if len(new) != len(ref):
            ok = False
            max_diff = float("nan")
        else:
            a = _normalized_numeric(new[col]).to_numpy(dtype=float)
            b = _normalized_numeric(ref[col]).to_numpy(dtype=float)
            diff = np.abs(a - b)
            max_diff = float(np.nanmax(diff)) if len(diff) else 0.0
            # Seconds columns should be effectively identical; ms columns exact.
            tol = 1e-9 if col in {"clipStartTime", "clipEndTime"} else 0.0
            ok = bool(np.all(np.isfinite(diff)) and np.all(diff <= tol))
        print(
            f"{col:<18}: {'PASS' if ok else 'FAIL'}"
            f"   max |difference| = {max_diff:.12g}"
        )
        passed = passed and ok

    print("-" * 72)
    print("VALIDATION RESULT  : " + ("PASS" if passed else "FAIL"))
    print("=" * 72)

    # Keep the validation table for inspection rather than silently deleting it.
    print(f"Validation table   : {temp_out}")
    return passed


# -----------------------------------------------------------------------------
# Normal pipeline plumbing
# -----------------------------------------------------------------------------

def _analysis_override_from_args(
    raster_window_ms: tuple[int, int] | None,
) -> dict[str, Any] | None:
    if raster_window_ms is None:
        return None
    start_ms, end_ms = raster_window_ms
    if start_ms >= end_ms:
        raise ValueError("raster window must be an increasing interval")
    return {"raster_window_ms": [start_ms, end_ms]}


def _movie_bin_size_s_from_config(cfg: Any) -> int:
    if hasattr(cfg, "movie_bin_size_s"):
        return int(getattr(cfg, "movie_bin_size_s"))
    return int(getattr(PIPELINE_ANALYSIS_CONFIG, "movie_bin_size_s", 10))


def _print_tree(plan: dict[str, Any]) -> None:
    print()
    print("=" * 72)
    print("Planned Output")
    print("=" * 72)
    print(f"patient_root: {plan['patient_root']}")
    for heading, key in (
        ("Folders", "folders"),
        ("Canonical files", "canonical_files"),
        ("Raster CSVs", "raster_csvs"),
        ("Regional raster CSVs", "raster_region_csvs"),
        ("Swarm outputs", "swarm_files"),
        ("Dashboards", "dashboards"),
    ):
        print(f"\n{heading}")
        for item in plan[key]:
            print(f"  {item}")
    print(f"\nmovie_bin_size_s: {plan['bin_size_s']}")
    print("=" * 72)


def _run_one_patient(
    patient_folder: Path,
    output_root: Path,
    analysis_cfg: Any,
    raw_analysis_override: dict[str, Any] | None,
    dry_run: bool,
    convert_only: bool,
    memtest_path: Path | None,
    validate_against: Path | None,
) -> bool:
    try:
        print()
        print("=" * 80)
        print(f"Processing {patient_folder.name} [EXPERIMENTAL MEMTEST ROUTE]")
        print("=" * 80)

        behavioral_csv = _ensure_behavioral_table(
            patient_folder,
            memtest_path=memtest_path,
        )

        if validate_against is not None:
            ok = validate_memtest_against_trial_table(
                patient_folder,
                behavioral_csv,
                validate_against,
            )
            if not ok:
                print("Validation failed. Pipeline will NOT continue.")
                return False
            if convert_only:
                return True

        if convert_only:
            print("--convert-only requested. Stopping before patient pipeline.")
            return True

        _ensure_patient_json(patient_folder)

        contents = discover_patient_folder(patient_folder)
        report = validate_patient_folder(contents)
        print_run_summary(contents, report)

        if not confirm_run(report):
            print(f"Skipping {patient_folder.name}.")
            return False

        run_preprocessing_if_needed(contents)
        contents = discover_patient_folder(patient_folder)
        raw_patient = build_patient_dict(contents)

        movie_bin_size_s = _movie_bin_size_s_from_config(analysis_cfg)
        raster_window = getattr(analysis_cfg, "raster_window_ms", (-3000, 5000))
        print(f"Raster window      : {raster_window[0]} to {raster_window[1]} ms")

        if dry_run:
            patient_cfg = patient_dict_to_config(raw_patient)
            plan = plan_patient_pipeline(
                patient_cfg,
                analysis_cfg,
                output_root,
                bin_size_s=movie_bin_size_s,
            )
            _print_tree(plan)
            return True

        run_pipeline(
            [raw_patient],
            raw_analysis_override,
            output_root,
            bin_size_s=movie_bin_size_s,
        )

        print(f"\nSUCCESS: {patient_folder.name}")
        return True

    except Exception as exc:
        print()
        print("=" * 80)
        print(f"FAILED: {patient_folder.name}")
        print(exc)
        print("=" * 80)
        return False


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "EXPERIMENTAL legacy launcher: derive behavior from a memtest MAT, "
            "then optionally run the standard patient pipeline."
        )
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Display planned patient outputs without running the pipeline.",
    )
    parser.add_argument(
        "--convert-only",
        action="store_true",
        help="Create/locate behavioral CSV and stop before the patient pipeline.",
    )
    parser.add_argument(
        "--memtest",
        type=Path,
        default=None,
        help="Optional memtest MAT path; otherwise a file picker is shown.",
    )
    parser.add_argument(
        "--validate-against",
        type=Path,
        default=None,
        metavar="TRIAL_TABLE_CSV",
        help=(
            "Known-good standardized trial_table.csv. The memtest-derived route "
            "is passed through the same parser and compared field-by-field."
        ),
    )
    parser.add_argument(
        "--raster-window-ms",
        nargs=2,
        type=int,
        metavar=("START_MS", "END_MS"),
        default=None,
    )
    args = parser.parse_args()

    patient_folders = _choose_patient_folders()
    if not patient_folders:
        print("No patient folders selected.")
        return 1

    if (args.memtest is not None or args.validate_against is not None) and len(patient_folders) != 1:
        raise RuntimeError(
            "--memtest and --validate-against are single-patient options. "
            "Select exactly one patient folder."
        )

    if args.convert_only:
        # Output root is irrelevant in conversion-only mode.
        output_root = Path.cwd()
    else:
        output_root = _choose_output_root(patient_folders)

    raw_analysis_override = _analysis_override_from_args(args.raster_window_ms)
    analysis_cfg = analysis_dict_to_config(raw_analysis_override)

    print()
    print("=" * 80)
    print("EXPERIMENTAL MEMTEST LAUNCHER")
    print("=" * 80)
    print(f"Selected folders   : {len(patient_folders)}")
    print(f"Convert only       : {args.convert_only}")
    if not args.convert_only:
        print(f"Output root        : {output_root}")
    if args.validate_against is not None:
        print(f"Validate against   : {args.validate_against}")
    print("=" * 80)

    n_success = 0
    n_failed = 0
    for patient_folder in patient_folders:
        ok = _run_one_patient(
            patient_folder=patient_folder,
            output_root=output_root,
            analysis_cfg=analysis_cfg,
            raw_analysis_override=raw_analysis_override,
            dry_run=args.dry_run,
            convert_only=args.convert_only,
            memtest_path=args.memtest,
            validate_against=args.validate_against,
        )
        n_success += int(ok)
        n_failed += int(not ok)

    print()
    print("=" * 80)
    print("Experimental Launcher Summary")
    print("=" * 80)
    print(f"Successful               : {n_success}")
    print(f"Failed / skipped         : {n_failed}")
    print("=" * 80)

    return 0 if n_failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
