#!/usr/bin/env python3
"""
Unified per-patient MovieParadigm launcher.

This replaces the separate normal, memtest, and piecewise launchers.

Automatic behavior
------------------
1. Behavioral source
   - Prefer an existing *clip*refined*.csv.
   - Otherwise use an existing *TTL_table.csv.
   - Otherwise offer to derive a refined behavioral CSV from a PRE-SLEEP
     memtest MAT containing TRIAL_ID + trial_struct.

2. Movie-alignment metadata
   - Use an existing JSON when present.
   - Otherwise ask how many viewed movie segments exist (1, 2, 3, ...), then
     collect each segment's video start/end, recording-relative start, and
     drift rate and write a manual JSON.

3. Scientific route
   - Ordinary single-segment patients whose analyzed clips are fully covered
     use the EXISTING STANDARD PIPELINE unchanged.
   - Multi-segment patients, resumed viewing, nonzero-start viewing, or partial
     viewing with tested clips outside the viewed interval use GENERALIZED
     SEGMENTED ALIGNMENT.
   - Segmented alignment supports any number of non-overlapping viewed
     segments and preserves unviewed gaps. Memory-test clips outside viewed
     intervals or crossing a viewing boundary are EXCLUDED and reported.

4. Memtest response safeguards (validated against P570 and P557)
   - 1 = NO / forgotten
   - 2 = YES / remembered
   - <=5% invalid 0/-1 responses may be dropped only when every such response
     has RT >=9.5 s, consistent with timeout/no-response.
   - Otherwise conversion stops. This rejects the abnormal response-storage
     patterns observed in P551/P553/P561.

Cross-patient aggregation is intentionally NOT run here.
After patient QC, run refresh_cohort.py separately.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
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

from preprocessing.convert_matlab_to_csv import convert_folder
from data_io.ttl_table_parser import build_trial_table
from analysis.trial_alignment_align2 import (
    align_session_folder as align_session_folder_align2,
)
from analysis.binning import bin_align1_folder
from analysis.statistics import analyze_align1_folder, load_clip_table
from data_io.localization import infer_neuron_localization, load_localization_map
from plotting.rasters import plot_align1_folder
from plotting.swarm import generate_population_swarm_plot
from plotting.summary_figures import generate_summary_figures


DEFAULT_FPS = 29.97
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


# =============================================================================
# Generic UI helpers
# =============================================================================

def _choose_patient_folders() -> list[Path]:
    try:
        root = tk.Tk()
        root.withdraw()
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(
            "tkinter is not available, so interactive folder selection cannot run."
        ) from exc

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
            patient_folders[0].resolve().parent
            if patient_folders
            else Path.cwd()
        )
        folder = filedialog.askdirectory(
            title=(
                "Select shared patient OUTPUT folder "
                "(e.g. New Script Output)"
            ),
            initialdir=str(initial_dir),
        )
    finally:
        root.destroy()

    if not folder:
        raise RuntimeError("No output folder selected.")

    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    return out


def _choose_memtest_file(patient_folder: Path) -> Path:
    root = tk.Tk()
    root.withdraw()
    try:
        filename = filedialog.askopenfilename(
            title=f"Select PRE-SLEEP memory-test MAT for {patient_folder.name}",
            initialdir=str(patient_folder),
            filetypes=[("MATLAB MAT files", "*.mat"), ("All files", "*")],
        )
    finally:
        root.destroy()

    if not filename:
        raise RuntimeError("No memtest MAT selected.")
    return Path(filename)


def _choose_localization_file(patient_folder: Path) -> Path:
    root = tk.Tk()
    root.withdraw()
    try:
        filename = filedialog.askopenfilename(
            title=f"Select localization workbook for {patient_folder.name}",
            initialdir=str(patient_folder),
            filetypes=[("Excel workbooks", "*.xlsx"), ("All files", "*")],
        )
    finally:
        root.destroy()

    if not filename:
        raise RuntimeError("No localization workbook selected.")
    return Path(filename)


def _prompt_float(label: str, default: float | None = None) -> float:
    while True:
        raw = input(
            f"{label}: " if default is None else f"{label} [{default}]: "
        ).strip()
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


def _prompt_int(label: str, default: int | None = None, minimum: int = 1) -> int:
    while True:
        raw = input(
            f"{label}: " if default is None else f"{label} [{default}]: "
        ).strip()
        if raw == "" and default is not None:
            return int(default)
        try:
            value = int(raw)
        except ValueError:
            print("  Please enter an integer.")
            continue
        if value < minimum:
            print(f"  Value must be at least {minimum}.")
            continue
        return value


def _infer_patient_id(folder: Path) -> str | None:
    match = re.match(r"^P?(\d+)", folder.name, flags=re.IGNORECASE)
    return match.group(1) if match else None


def _prompt_patient_id(folder: Path) -> int:
    inferred = _infer_patient_id(folder)
    while True:
        raw = (
            input(f"Patient ID [{inferred}]: ").strip() or inferred
            if inferred
            else input("Patient ID: ").strip()
        )
        if raw is None:
            continue
        match = re.fullmatch(r"P?(\d+)", str(raw), flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
        print("  Enter a numeric patient ID, e.g. 557 or P557.")


# =============================================================================
# Localization
# =============================================================================

def _ensure_localization(patient_folder: Path) -> Path:
    matches = sorted(patient_folder.glob("sub-*_localizations.xlsx"))

    if len(matches) == 1:
        return matches[0]

    if len(matches) > 1:
        raise RuntimeError(
            "Multiple localization workbooks found in patient folder:\n"
            + "\n".join(f"  {p.name}" for p in matches)
        )

    print("\nNo localization workbook found inside the patient folder.")
    print("Select the patient's central sub-###_localizations.xlsx workbook.")
    source = _choose_localization_file(patient_folder)

    if not re.fullmatch(
        r"sub-\d+_localizations\.xlsx",
        source.name,
        flags=re.IGNORECASE,
    ):
        print(
            f"WARNING: selected localization filename is {source.name!r}, "
            "not the usual sub-###_localizations.xlsx pattern."
        )

    destination = patient_folder / source.name
    if source.resolve() != destination.resolve():
        shutil.copy2(source, destination)
        print(f"Copied localization into patient folder:\n  {destination}")

    return destination


# =============================================================================
# Behavioral source: existing CSV or memtest MAT
# =============================================================================

def _existing_behavioral_tables(folder: Path) -> list[Path]:
    refined = sorted(folder.glob("*clip*refined*.csv"))
    if refined:
        return refined
    return sorted(folder.glob("*TTL_table.csv"))


def _extract_struct_field(
    trial_struct: Any,
    field: str,
    n_trials: int,
) -> np.ndarray:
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

    # Also support squeeze_me outputs that become a scalar mat_struct.
    arr = np.asarray(trial_struct).reshape(-1)
    if len(arr) == n_trials and all(hasattr(x, field) for x in arr):
        return np.asarray([getattr(x, field) for x in arr]).reshape(-1)

    raise ValueError(
        f"Could not extract trial_struct.{field} for {n_trials} trials."
    )


def memtest_to_behavioral_dataframe(memtest_path: Path) -> pd.DataFrame:
    mat = loadmat(memtest_path, squeeze_me=True, struct_as_record=False)

    missing = [x for x in ("TRIAL_ID", "trial_struct") if x not in mat]
    if missing:
        raise ValueError(
            "Memtest missing required variable(s): " + ", ".join(missing)
        )

    trial_id = np.asarray(mat["TRIAL_ID"])
    if trial_id.ndim != 2 or trial_id.shape[1] < 5:
        raise ValueError(
            f"TRIAL_ID must be 2D with >=5 columns; got {trial_id.shape}."
        )

    n_trials = int(trial_id.shape[0])
    fields = {
        field: _extract_struct_field(mat["trial_struct"], field, n_trials)
        for field in MEMTEST_REQUIRED_FIELDS
    }

    response = pd.to_numeric(
        pd.Series(fields["resp_answer"]),
        errors="coerce",
    )
    rt = pd.to_numeric(
        pd.Series(fields["resp_time"]),
        errors="coerce",
    )

    if not response.notna().all():
        raise ValueError(
            "Memtest contains missing/non-numeric resp_answer values."
        )
    if not rt.notna().all():
        raise ValueError(
            "Memtest contains missing/non-numeric resp_time values."
        )

    valid = response.isin([1, 2])
    invalid = ~valid
    n_invalid = int(invalid.sum())
    invalid_fraction = n_invalid / n_trials if n_trials else 0.0

    if n_invalid:
        invalid_rts = rt[invalid]
        invalid_codes = sorted(
            int(x) for x in response[invalid].unique().tolist()
        )

        too_many = (
            invalid_fraction > MEMTEST_MAX_INVALID_FRACTION
        )
        ordinary_rt = bool(
            (invalid_rts < MEMTEST_TIMEOUT_MIN_S).any()
        )

        if too_many or ordinary_rt:
            reasons = []
            if too_many:
                reasons.append(
                    f"{n_invalid}/{n_trials} trials "
                    f"({100.0 * invalid_fraction:.1f}%) have response codes "
                    f"outside 1/2; maximum allowed is "
                    f"{100.0 * MEMTEST_MAX_INVALID_FRACTION:.1f}%"
                )
            if ordinary_rt:
                reasons.append(
                    "at least one invalid-coded trial has reaction time "
                    f"< {MEMTEST_TIMEOUT_MIN_S:.1f} s"
                )

            raise ValueError(
                "Memtest response coding failed safety validation. "
                f"Observed response values: "
                f"{sorted(int(x) for x in response.unique().tolist())}. "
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

    keep = valid.to_numpy()
    n_keep = int(keep.sum())

    data: dict[str, Any] = {
        "experimentPhase": ["recog_task"] * n_keep,
        "trialNumber": trial_id[keep, 0],
        "trialNumberMat": trial_id[keep, 0],
        "movieID": trial_id[keep, 1],
        "clipID": trial_id[keep, 2],
        "response": response[valid].astype(int).to_numpy(),
        "reactionTimePTB": rt[valid].to_numpy(),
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
        "derivedFromMemtest": [True] * n_keep,
        "sourceMemtest": [memtest_path.name] * n_keep,
    }

    for idx in range(5, trial_id.shape[1]):
        data[f"TRIAL_ID_col{idx + 1}"] = trial_id[keep, idx]

    df = pd.DataFrame(data)
    df.attrs["source_trial_count"] = n_trials
    df.attrs["dropped_timeout_count"] = n_invalid

    required_numeric = [
        "trialNumber",
        "movieID",
        "clipID",
        "response",
        "frameOn",
        "frameOff",
        "clipStartTime",
        "clipEndTime",
    ]
    for col in required_numeric:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    bad = [c for c in required_numeric if df[c].isna().any()]
    if bad:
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
    print(
        f"Source trials     : "
        f"{int(df.attrs.get('source_trial_count', len(df)))}"
    )
    print(f"Usable trials     : {len(df)}")
    print(
        f"Dropped timeouts  : "
        f"{int(df.attrs.get('dropped_timeout_count', 0))}"
    )
    print("Trials by movieID :")
    for movie_id, count in df["movieID"].value_counts().sort_index().items():
        print(f"  movieID {int(movie_id)}: {int(count)}")
    print("Responses          :")
    for response_value, count in df["response"].value_counts().sort_index().items():
        label = (
            "NO / forgotten"
            if int(response_value) == 1
            else "YES / remembered"
        )
        print(f"  {int(response_value)} ({label}): {int(count)}")
    movie1 = df[pd.to_numeric(df["movieID"], errors="coerce") == 1]
    print(f"movieID 1 trials  : {len(movie1)}")
    print("-" * 72)


def _create_memtest_behavioral_csv(
    patient_folder: Path,
    memtest_path: Path | None,
) -> Path:
    memtest = memtest_path or _choose_memtest_file(patient_folder)
    df = memtest_to_behavioral_dataframe(memtest)
    _print_memtest_summary(df, memtest)

    pid = _infer_patient_id(patient_folder) or "patient"
    output_path = patient_folder / f"{pid}_memtest_clip_refined.csv"

    answer = input(
        f"Write memtest-derived behavioral CSV to\n"
        f"  {output_path}\n"
        "and continue? [Y/n]: "
    ).strip().lower()

    if answer not in ("", "y", "yes"):
        raise RuntimeError("Memtest conversion cancelled.")

    df.to_csv(output_path, index=False)
    print(f"Behavioral CSV written:\n  {output_path}")
    return output_path


def _ensure_behavioral_table(
    patient_folder: Path,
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
        "Create behavioral CSV from a PRE-SLEEP memtest MAT? [Y/n]: "
    ).strip().lower()

    if answer not in ("", "y", "yes"):
        raise RuntimeError("No behavioral table available. Patient skipped.")

    return _create_memtest_behavioral_csv(
        patient_folder,
        memtest_path,
    )


# =============================================================================
# JSON / arbitrary-N segment metadata
# =============================================================================

def _existing_jsons(folder: Path) -> list[Path]:
    return sorted(
        p for p in folder.glob("*.json")
        if p.is_file()
    )


def _as_float_list(value: Any, name: str) -> list[float]:
    if isinstance(value, (list, tuple)):
        values = list(value)
    else:
        values = [value]

    try:
        out = [float(x) for x in values]
    except Exception as exc:
        raise ValueError(f"Invalid {name}: {value!r}") from exc

    if not all(math.isfinite(x) for x in out):
        raise ValueError(f"Invalid {name}: values must be finite.")

    return out


def _validate_segments(segments: list[dict[str, float]]) -> None:
    if not segments:
        raise ValueError("At least one movie-viewing segment is required.")

    previous_video_end: float | None = None
    previous_neural_end: float | None = None

    for i, seg in enumerate(segments, start=1):
        a = float(seg["video_start"])
        b = float(seg["video_end"])
        recording_start = float(seg["recording_start"])
        drift = float(seg["drift"])
        factor = 1.0 + drift

        if b <= a:
            raise ValueError(
                f"Segment {i}: video end must be greater than video start."
            )
        if factor <= 0:
            raise ValueError(
                f"Segment {i}: invalid drift factor {factor}."
            )

        corrected_video_start = a * factor
        corrected_video_end = b * factor

        # start_rel_rec is already the recording-relative start of THIS segment.
        neural_start = recording_start
        neural_end = recording_start + (b - a) * factor

        seg["corrected_video_start"] = corrected_video_start
        seg["corrected_video_end"] = corrected_video_end
        seg["neural_start"] = neural_start
        seg["neural_end"] = neural_end

        if previous_video_end is not None and a < previous_video_end:
            raise ValueError(
                "Movie-viewing segments overlap or are out of video-time order."
            )

        if (
            previous_neural_end is not None
            and neural_start < previous_neural_end
        ):
            raise ValueError(
                "Derived neural recording windows overlap or are out of order. "
                "Check segment starts, video ranges, and drift values."
            )

        previous_video_end = b
        previous_neural_end = neural_end


def _segments_from_metadata(
    meta: dict[str, Any],
) -> tuple[int, float, list[dict[str, float]]] | None:
    """
    Return parsed segment metadata, or None for old JSONs that have no
    vid_segment at all. JSONs that DO declare segments are validated strictly.
    """
    vid = meta.get("vid_segment")
    if vid is None:
        return None

    if not isinstance(vid, (list, tuple)) or len(vid) == 0:
        raise ValueError("vid_segment exists but is empty/invalid.")

    n = len(vid)
    pid = int(meta["pID"])
    fps = float(meta.get("fps", DEFAULT_FPS))

    drifts = _as_float_list(
        meta.get("gsheet_drift_rate"),
        "gsheet_drift_rate",
    )
    if len(drifts) != n:
        raise ValueError(
            f"JSON has {n} vid_segment entries but {len(drifts)} drift rates."
        )

    if "start_rel_rec" in meta:
        starts = _as_float_list(
            meta["start_rel_rec"],
            "start_rel_rec",
        )
    elif "gsheet_start" in meta:
        starts = _as_float_list(
            meta["gsheet_start"],
            "gsheet_start",
        )
    else:
        absolute_starts = _as_float_list(
            meta.get("start_unix"),
            "start_unix",
        )
        rec_t0 = float(meta.get("rec_t0_unix", 0.0))
        starts = [x - rec_t0 for x in absolute_starts]

    if len(starts) != n:
        raise ValueError(
            f"JSON has {n} vid_segment entries but {len(starts)} "
            "recording-relative segment starts."
        )

    segments: list[dict[str, float]] = []
    for i in range(n):
        pair = vid[i]
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            raise ValueError(f"Invalid vid_segment[{i}]: {pair!r}")

        segments.append(
            {
                "video_start": float(pair[0]),
                "video_end": float(pair[1]),
                "recording_start": float(starts[i]),
                "drift": float(drifts[i]),
            }
        )

    _validate_segments(segments)
    return pid, fps, segments


def _print_segment_summary(
    patient_id: int,
    fps: float,
    segments: list[dict[str, float]],
) -> None:
    print()
    print("=" * 78)
    print("MOVIE ALIGNMENT SEGMENTS")
    print("=" * 78)
    print(f"Patient  : {patient_id}")
    print(f"Segments : {len(segments)}")
    print(f"FPS      : {fps}")
    print()

    for i, seg in enumerate(segments, start=1):
        print(f"Segment {i}")
        print(
            f"  video range       : "
            f"{seg['video_start']:.6f} -> {seg['video_end']:.6f} s"
        )
        print(
            f"  recording start   : "
            f"{seg['recording_start']:.9g} s relative to rec t0"
        )
        print(f"  drift             : {seg['drift']:.9g}")
        print(f"  multiplier        : {1.0 + seg['drift']:.9g}")
        print(
            f"  corrected movie   : "
            f"{seg['corrected_video_start']:.6f} -> "
            f"{seg['corrected_video_end']:.6f} s"
        )
        print(
            f"  neural window     : "
            f"{seg['neural_start']:.6f} -> "
            f"{seg['neural_end']:.6f} s"
        )
        print()

        if i > 1:
            prev = segments[i - 2]
            print(
                f"  gap after previous viewed segment: "
                f"{seg['video_start'] - prev['video_end']:.6f} video s"
            )
            print(
                f"  neural gap after previous segment: "
                f"{seg['neural_start'] - prev['neural_end']:.6f} s"
            )
            print()

    print("=" * 78)


def _create_manual_metadata_json(patient_folder: Path) -> Path:
    print()
    print("=" * 78)
    print("NO JSON FOUND - MANUAL MOVIE ALIGNMENT")
    print("=" * 78)
    print(
        "Enter values from the authoritative Movie sheet. "
        "This supports 1, 2, 3, or more viewed segments."
    )
    print()

    patient_id = _prompt_patient_id(patient_folder)
    n_segments = _prompt_int(
        "How many viewed movie segments?",
        default=1,
        minimum=1,
    )

    segments: list[dict[str, float]] = []

    for i in range(1, n_segments + 1):
        print()
        print(f"--- Segment {i} of {n_segments} ---")

        if i == 1:
            video_start = _prompt_float(
                "Video segment start (s)",
                default=0.0,
            )
        else:
            video_start = _prompt_float(
                "Video segment start (s)"
            )

        if n_segments == 1 and abs(video_start) < 1e-12:
            print(
                "For a standard complete Movie 24 viewing, press Enter "
                f"to use {DEFAULT_MOVIE_24_END_S} s."
            )
            video_end = _prompt_float(
                "Video segment end (s)",
                default=DEFAULT_MOVIE_24_END_S,
            )
        else:
            video_end = _prompt_float(
                "Video segment end (s)"
            )

        recording_start = _prompt_float(
            "Segment start relative to neural recording t0 (s)"
        )
        drift = _prompt_float("Drift rate")

        segments.append(
            {
                "video_start": video_start,
                "video_end": video_end,
                "recording_start": recording_start,
                "drift": drift,
            }
        )

    fps = _prompt_float("Video FPS", default=DEFAULT_FPS)
    if fps <= 0:
        raise ValueError("FPS must be greater than zero.")

    _validate_segments(segments)
    _print_segment_summary(patient_id, fps, segments)

    answer = input(
        "Write this manual JSON and continue? [Y/n]: "
    ).strip().lower()

    if answer not in ("", "y", "yes"):
        raise RuntimeError("Manual metadata entry cancelled.")

    output_path = (
        patient_folder
        / f"{patient_id}_manual_movie_start_time.json"
    )

    metadata = {
        "pID": patient_id,
        "rec_t0_unix": 0.0,
        "start_unix": [
            s["recording_start"] for s in segments
        ],
        "gsheet_start": [
            s["recording_start"] for s in segments
        ],
        "start_rel_rec": [
            s["recording_start"] for s in segments
        ],
        "gsheet_drift_rate": [
            s["drift"] for s in segments
        ],
        "drift_correction_multiplier": [
            1.0 + s["drift"] for s in segments
        ],
        "vid_segment": [
            [s["video_start"], s["video_end"]]
            for s in segments
        ],
        "fps": fps,
        "time_units": "seconds",
        "manual_metadata": True,
        "manual_timing_coordinate_system":
            "relative_seconds_from_neural_recording_start",
        "piecewise_mapping": (
            "start_rel_rec[i] is recording-relative start of viewed segment i; "
            "movieAlignedTime = (rawNeuralTime-start_rel_rec[i]) + "
            "vid_segment[i][0]*(1+drift[i])"
        ),
        "json_created": (
            datetime.now()
            .astimezone()
            .isoformat(timespec="seconds")
        ),
        "note": (
            "Manual metadata generated by unified setup_and_run.py. "
            "Supports arbitrary numbers of viewed movie segments."
        ),
    }

    output_path.write_text(
        json.dumps(metadata, indent=4) + "\n",
        encoding="utf-8",
    )

    print(f"Manual metadata written:\n  {output_path}")
    return output_path


def _ensure_patient_json(patient_folder: Path) -> Path:
    existing = _existing_jsons(patient_folder)

    if len(existing) == 1:
        print(f"Using existing metadata JSON: {existing[0].name}")
        return existing[0]

    if len(existing) > 1:
        raise RuntimeError(
            "Expected exactly one JSON in patient folder, but found:\n"
            + "\n".join(f"  {p.name}" for p in existing)
        )

    print(f"\nNo JSON metadata found for:\n{patient_folder}")
    answer = input(
        "Enter legacy/manual movie timing now? [Y/n]: "
    ).strip().lower()

    if answer not in ("", "y", "yes"):
        raise RuntimeError(
            "No JSON metadata available. Patient skipped."
        )

    return _create_manual_metadata_json(patient_folder)


# =============================================================================
# Memtest validation against known-good trial table
# =============================================================================

def _normalized_numeric(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce")


def validate_memtest_against_trial_table(
    patient_folder: Path,
    behavioral_csv: Path,
    reference_trial_table: Path,
) -> bool:
    jsons = _existing_jsons(patient_folder)
    if len(jsons) != 1:
        raise RuntimeError(
            "Validation requires exactly one patient JSON."
        )

    meta = json.loads(jsons[0].read_text(encoding="utf-8"))
    parsed = _segments_from_metadata(meta)

    if parsed is None:
        value = meta.get("gsheet_drift_rate")
        if isinstance(value, (list, tuple)):
            value = value[0]
        drift = float(value)
    else:
        _, _, segments = parsed
        if len(segments) != 1:
            raise ValueError(
                "--validate-against is intended for a known-good "
                "single-segment reference patient."
            )
        drift = float(segments[0]["drift"])

    temp_out = patient_folder / "_memtest_validation_trial_table.csv"

    derived, _ = build_trial_table(
        ttl_csv=behavioral_csv,
        output_csv=temp_out,
        drift_rate_slope=drift,
    )
    reference = pd.read_csv(reference_trial_table)

    key_cols = [
        "movieID",
        "clipID",
        "frameOn",
        "frameOff",
        "response",
        "isAccurate",
    ]
    timing_cols = [
        "clipStartTime",
        "clipEndTime",
        "clipStartTimeMs",
        "clipEndTimeMs",
    ]

    missing_ref = [
        c for c in key_cols + timing_cols
        if c not in reference.columns
    ]
    missing_new = [
        c for c in key_cols + timing_cols
        if c not in derived.columns
    ]
    if missing_ref or missing_new:
        raise ValueError(
            f"Validation columns missing. "
            f"reference={missing_ref}, derived={missing_new}"
        )

    sort_cols = [
        c for c in ("movieID", "clipID", "frameOn", "frameOff")
        if c in derived.columns
    ]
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
    print(
        "ROW COUNT          : "
        + ("PASS" if passed else "FAIL")
    )

    for col in key_cols:
        if len(new) != len(ref):
            ok = False
        else:
            ok = _normalized_numeric(new[col]).equals(
                _normalized_numeric(ref[col])
            )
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
            max_diff = (
                float(np.nanmax(diff))
                if len(diff)
                else 0.0
            )
            tol = (
                1e-9
                if col in {"clipStartTime", "clipEndTime"}
                else 0.0
            )
            ok = bool(
                np.all(np.isfinite(diff))
                and np.all(diff <= tol)
            )

        print(
            f"{col:<18}: {'PASS' if ok else 'FAIL'}"
            f"   max |difference| = {max_diff:.12g}"
        )
        passed = passed and ok

    print("-" * 72)
    print(
        "VALIDATION RESULT  : "
        + ("PASS" if passed else "FAIL")
    )
    print(f"Validation table   : {temp_out}")
    print("=" * 72)

    return passed


# =============================================================================
# Route selection
# =============================================================================

def _classify_trial_coverage(
    trial_df: pd.DataFrame,
    segments: list[dict[str, float]],
) -> tuple[pd.Series, pd.Series]:
    """
    Return:
      segment_index: Int64, NA when a trial is not fully inside one segment.
      exclusion_reason: string for NA rows.
    """
    raw_start = pd.to_numeric(
        trial_df["clipStartTime"],
        errors="coerce",
    )
    raw_end = pd.to_numeric(
        trial_df["clipEndTime"],
        errors="coerce",
    )

    segment_index = pd.Series(
        pd.NA,
        index=trial_df.index,
        dtype="Int64",
    )
    reason = pd.Series(
        "",
        index=trial_df.index,
        dtype="object",
    )

    for i, seg in enumerate(segments, start=1):
        fully_inside = (
            (raw_start >= seg["video_start"])
            & (raw_end <= seg["video_end"])
        )
        segment_index.loc[
            fully_inside & segment_index.isna()
        ] = i

    outside = segment_index.isna()

    for idx in trial_df.index[outside]:
        start = float(raw_start.loc[idx])
        end = float(raw_end.loc[idx])

        overlaps_any = any(
            (end > seg["video_start"])
            and (start < seg["video_end"])
            for seg in segments
        )

        reason.loc[idx] = (
            "CROSSES_VIEWING_BOUNDARY"
            if overlaps_any
            else "OUTSIDE_VIEWED_SEGMENTS"
        )

    return segment_index, reason


def _route_check_trial_table(
    behavioral_csv: Path,
    patient_folder: Path,
) -> pd.DataFrame:
    temp = patient_folder / "_route_check_trial_table.csv"
    try:
        base, _ = build_trial_table(
            ttl_csv=behavioral_csv,
            output_csv=temp,
            drift_rate_slope=0.0,
        )
        return base
    finally:
        try:
            temp.unlink()
        except OSError:
            pass


def _choose_scientific_route(
    behavioral_csv: Path,
    patient_folder: Path,
    parsed_segments: tuple[int, float, list[dict[str, float]]] | None,
) -> tuple[str, str]:
    if parsed_segments is None:
        return (
            "standard",
            "JSON has no explicit vid_segment; preserve existing standard behavior.",
        )

    _, _, segments = parsed_segments

    if len(segments) > 1:
        return (
            "segmented",
            f"JSON declares {len(segments)} viewed movie segments.",
        )

    if abs(segments[0]["video_start"]) > 1e-12:
        return (
            "segmented",
            "Single viewed segment starts after video time 0.",
        )

    base = _route_check_trial_table(
        behavioral_csv,
        patient_folder,
    )

    if base.empty:
        raise ValueError(
            "Behavioral parser produced no Movie-24 trials."
        )

    segment_index, _ = _classify_trial_coverage(
        base,
        segments,
    )

    n_outside = int(segment_index.isna().sum())
    if n_outside:
        return (
            "segmented",
            f"{n_outside} analyzed memory trial(s) are outside/cross "
            "the declared viewed interval and must be excluded.",
        )

    return (
        "standard",
        "One segment starting at video time 0 covers every analyzed trial.",
    )


# =============================================================================
# Standard pipeline route
# =============================================================================

def _analysis_override_from_args(
    raster_window_ms: tuple[int, int] | None,
) -> dict[str, Any] | None:
    if raster_window_ms is None:
        return None
    start_ms, end_ms = raster_window_ms
    if start_ms >= end_ms:
        raise ValueError(
            "raster window must be an increasing interval"
        )
    return {
        "raster_window_ms": [
            start_ms,
            end_ms,
        ]
    }


def _movie_bin_size_s_from_config(cfg: Any) -> int:
    if hasattr(cfg, "movie_bin_size_s"):
        return int(getattr(cfg, "movie_bin_size_s"))
    return int(
        getattr(
            PIPELINE_ANALYSIS_CONFIG,
            "movie_bin_size_s",
            10,
        )
    )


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


def _run_standard_route(
    patient_folder: Path,
    output_root: Path,
    analysis_cfg: Any,
    raw_analysis_override: dict[str, Any] | None,
    dry_run: bool,
) -> bool:
    contents = discover_patient_folder(patient_folder)
    report = validate_patient_folder(contents)
    print_run_summary(contents, report)

    if not confirm_run(report):
        print(f"Skipping {patient_folder.name}.")
        return False

    run_preprocessing_if_needed(contents)
    contents = discover_patient_folder(patient_folder)
    raw_patient = build_patient_dict(contents)

    movie_bin_size_s = _movie_bin_size_s_from_config(
        analysis_cfg
    )
    raster_window = getattr(
        analysis_cfg,
        "raster_window_ms",
        (-3000, 5000),
    )
    print(
        f"Raster window      : "
        f"{raster_window[0]} to {raster_window[1]} ms"
    )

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
    return True


# =============================================================================
# Generalized segmented route
# =============================================================================

def _ensure_neuron_csvs(
    patient_folder: Path,
    dry_run: bool = False,
) -> list[Path]:
    existing = sorted(
        patient_folder.glob("times_manual*_unit_*.csv")
    )
    if existing:
        print(
            f"Found {len(existing)} preprocessed neuron CSVs; "
            "skipping preprocessing."
        )
        return existing

    mats = sorted(
        patient_folder.glob("times_manual*.mat")
    )
    if not mats:
        raise FileNotFoundError(
            "No times_manual*.mat files and no preprocessed "
            "neuron CSVs found."
        )

    if dry_run:
        print(
            f"Dry run: found {len(mats)} times_manual MAT files; "
            "preprocessing would run."
        )
        return []

    print(f"\nFound {len(mats)} times_manual MAT files.")
    print("Running normal preprocessing...")
    convert_folder(patient_folder)

    csvs = sorted(
        patient_folder.glob("times_manual*_unit_*.csv")
    )
    if not csvs:
        raise RuntimeError(
            "Preprocessing completed but produced no neuron CSVs."
        )

    print(
        f"Preprocessing complete: {len(csvs)} neuron CSVs."
    )
    return csvs


def _build_segmented_trial_table(
    behavioral_csv: Path,
    output_csv: Path,
    segments: list[dict[str, float]],
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Use the normal behavioral parser at zero drift, then:
      - keep only trials fully inside a viewed segment,
      - exclude/report unviewed or boundary-crossing trials,
      - apply each segment's own drift correction.
    """
    temp = output_csv.with_name(
        "_trial_table_before_segmented_drift.csv"
    )

    base, _ = build_trial_table(
        ttl_csv=behavioral_csv,
        output_csv=temp,
        drift_rate_slope=0.0,
    )

    try:
        temp.unlink()
    except OSError:
        pass

    if base.empty:
        raise ValueError(
            "Behavioral parser produced no Movie-24 trials."
        )

    segment_index, exclusion_reason = _classify_trial_coverage(
        base,
        segments,
    )

    excluded = base.loc[
        segment_index.isna()
    ].copy()

    if not excluded.empty:
        excluded["exclusionReason"] = exclusion_reason.loc[
            excluded.index
        ].to_numpy()

    keep_mask = segment_index.notna()
    out = base.loc[keep_mask].copy()

    if out.empty:
        raise ValueError(
            "All Movie-24 memory trials fall outside the viewed segments."
        )

    out["alignmentSegment"] = (
        segment_index.loc[keep_mask]
        .astype(int)
        .to_numpy()
    )

    raw_start = pd.to_numeric(
        out["clipStartTime"],
        errors="coerce",
    )
    raw_end = pd.to_numeric(
        out["clipEndTime"],
        errors="coerce",
    )

    for i, seg in enumerate(segments, start=1):
        mask = out["alignmentSegment"] == i
        factor = 1.0 + seg["drift"]

        out.loc[mask, "clipStartTime"] = (
            raw_start.loc[mask] * factor
        )
        out.loc[mask, "clipEndTime"] = (
            raw_end.loc[mask] * factor
        )

    out["clipStartTimeMs"] = (
        pd.to_numeric(out["clipStartTime"]) * 1000.0
    ).round().astype(int)

    out["clipEndTimeMs"] = (
        pd.to_numeric(out["clipEndTime"]) * 1000.0
    ).round().astype(int)

    out["clipDurationMs"] = (
        out["clipEndTimeMs"]
        - out["clipStartTimeMs"]
    )
    out["clipDurationSec"] = (
        out["clipEndTime"]
        - out["clipStartTime"]
    )
    out["clipTimeRangeMs"] = (
        out["clipStartTimeMs"].astype(str)
        + "-"
        + out["clipEndTimeMs"].astype(str)
    )
    out["clipWindowId"] = (
        out["movieID"].astype(str)
        + "-"
        + out["clipTimeRangeMs"]
    )

    output_csv.parent.mkdir(
        parents=True,
        exist_ok=True,
    )
    out.to_csv(output_csv, index=False)

    print()
    print("=" * 78)
    print("SEGMENTED TRIAL TABLE QC")
    print("=" * 78)
    print(
        f"Movie-24 trials before viewing-coverage filter : {len(base)}"
    )
    print(
        f"Trials kept inside viewed segments             : {len(out)}"
    )
    print(
        f"Trials excluded as unviewed/boundary-crossing : {len(excluded)}"
    )

    for i in range(1, len(segments) + 1):
        d = out[out["alignmentSegment"] == i]
        n_rem = int(
            (pd.to_numeric(d["isAccurate"]) == 1).sum()
        )
        n_forg = int(
            (pd.to_numeric(d["isAccurate"]) == 0).sum()
        )
        print(
            f"Segment {i}: {len(d)} trials "
            f"({n_rem} remembered, {n_forg} forgotten)"
        )

    if not excluded.empty:
        print("Excluded trial reasons:")
        for reason, count in (
            excluded["exclusionReason"]
            .value_counts()
            .items()
        ):
            print(f"  {reason}: {int(count)}")

    print(f"Saved trial table: {output_csv}")
    print("=" * 78)

    return out, excluded


def _align_one_neuron_segmented(
    spike_csv: Path,
    output_path: Path,
    segments: list[dict[str, float]],
) -> Path:
    df = pd.read_csv(spike_csv)

    required = {"units", "s"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(
            f"{spike_csv.name} missing required columns: "
            f"{sorted(missing)}"
        )

    units = pd.to_numeric(
        df["units"],
        errors="raise",
    ).astype(int)

    raw = pd.to_numeric(
        df["s"],
        errors="coerce",
    )
    valid = raw.notna()

    source = pd.DataFrame(
        {
            "units": units[valid].to_numpy(),
            "spikeTimeRawS": raw[valid].to_numpy(dtype=float),
        }
    )

    pieces: list[pd.DataFrame] = []

    for i, seg in enumerate(segments, start=1):
        mask = (
            (source["spikeTimeRawS"] >= seg["neural_start"])
            & (source["spikeTimeRawS"] <= seg["neural_end"])
        )

        part = source.loc[mask].copy()
        if part.empty:
            continue

        # start_rel_rec is the recording-relative start of THIS viewed segment.
        # Place elapsed neural time back on the global corrected movie axis.
        part["movieAlignedTimeS"] = (
            part["spikeTimeRawS"]
            - seg["recording_start"]
            + seg["video_start"] * (1.0 + seg["drift"])
        )
        part["movieAlignedTimeMs"] = (
            part["movieAlignedTimeS"] * 1000.0
        )
        part["alignmentSegment"] = i
        pieces.append(part)

    if pieces:
        aligned = pd.concat(
            pieces,
            ignore_index=True,
        )
        aligned = aligned.sort_values(
            ["movieAlignedTimeS", "spikeTimeRawS"]
        ).reset_index(drop=True)
    else:
        aligned = pd.DataFrame(
            columns=[
                "units",
                "spikeTimeRawS",
                "movieAlignedTimeS",
                "movieAlignedTimeMs",
                "alignmentSegment",
            ]
        )

    output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )
    aligned.to_csv(
        output_path,
        index=False,
        float_format="%.4f",
    )
    return output_path


def _align_all_neurons_segmented(
    patient_folder: Path,
    align1_dir: Path,
    segments: list[dict[str, float]],
) -> list[Path]:
    inputs = sorted(
        patient_folder.glob("times_manual*_unit_*.csv")
    )
    if not inputs:
        raise FileNotFoundError(
            "No preprocessed neuron CSVs available for Align1."
        )

    outputs: list[Path] = []
    for spike_csv in inputs:
        out = align1_dir / f"align1_{spike_csv.name}"
        outputs.append(
            _align_one_neuron_segmented(
                spike_csv,
                out,
                segments,
            )
        )

    total_by_segment = {
        i: 0 for i in range(1, len(segments) + 1)
    }
    nonempty_by_segment = {
        i: 0 for i in range(1, len(segments) + 1)
    }

    for path in outputs:
        d = pd.read_csv(path)
        if "alignmentSegment" not in d.columns or d.empty:
            continue

        values = pd.to_numeric(
            d["alignmentSegment"],
            errors="coerce",
        )

        for i in range(1, len(segments) + 1):
            n = int((values == i).sum())
            total_by_segment[i] += n
            nonempty_by_segment[i] += int(n > 0)

    print()
    print("=" * 78)
    print("SEGMENTED ALIGN1 QC")
    print("=" * 78)
    print(f"Neuron files: {len(outputs)}")

    for i in range(1, len(segments) + 1):
        print(
            f"Segment {i}: {total_by_segment[i]} spikes across "
            f"{nonempty_by_segment[i]}/{len(outputs)} neuron files"
        )

        if total_by_segment[i] == 0:
            raise ValueError(
                f"No neural spikes were found in segment {i}'s "
                "derived neural window. Check timing metadata."
            )

    print("=" * 78)
    return outputs


def _write_localization_trace(
    align1_dir: Path,
    localization_file: Path,
    output_path: Path,
) -> Path | None:
    loc_df = load_localization_map(localization_file)
    align1_files = sorted(
        align1_dir.glob("align1_*.csv")
    )
    if not align1_files:
        return None

    rows = []
    for path in align1_files:
        neuron_name = (
            path.name
            .removeprefix("align1_")
            .removesuffix(".csv")
        )
        try:
            (
                electrode_code,
                full_location,
                region_abbr,
            ) = infer_neuron_localization(
                neuron_name,
                loc_df,
            )
        except Exception:
            (
                electrode_code,
                full_location,
                region_abbr,
            ) = (
                "UNKNOWN",
                "Unknown",
                "UNKNOWN",
            )

        rows.append(
            {
                "neuron_name": neuron_name,
                "electrode_code": electrode_code,
                "full_location": full_location,
                "region_abbr": region_abbr,
            }
        )

    output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )
    pd.DataFrame(rows).to_csv(
        output_path,
        index=False,
    )
    return output_path


def _artifact(
    path: Path,
    artifact_type: str,
) -> dict[str, str]:
    return {
        "name": path.name,
        "path": str(path),
        "artifact_type": artifact_type,
    }


def _derive_output_tag(json_path: Path) -> str:
    stem = json_path.stem
    base = (
        stem.split("_movie")[0]
        if "_movie" in stem
        else stem
    )
    return re.sub(r"^\d+_", "", base)


def _run_segmented_pipeline(
    patient_folder: Path,
    output_root: Path,
    patient_id: int,
    json_path: Path,
    localization_file: Path,
    behavioral_csv: Path,
    segments: list[dict[str, float]],
    analysis_cfg: Any,
) -> Path:
    patient_root = output_root / str(patient_id)

    if patient_root.exists():
        answer = input(
            f"\nOutput folder already exists:\n"
            f"  {patient_root}\n"
            "Delete it and rebuild this patient from scratch? [y/N]: "
        ).strip().lower()

        if answer not in ("y", "yes"):
            raise RuntimeError(
                "Existing patient output was not deleted. Run cancelled."
            )

        shutil.rmtree(patient_root)

    data_dir = patient_root / "data"
    align1_dir = patient_root / "align1"
    align2_dir = patient_root / "align2"
    binning_dir = patient_root / "binning"
    stats_dir = patient_root / "statistics"
    rasters_dir = patient_root / "plots" / "rasters"
    swarm_dir = patient_root / "plots" / "swarm"
    dashboards_dir = patient_root / "plots" / "dashboards"

    for directory in (
        data_dir,
        align1_dir,
        align2_dir,
        binning_dir,
        stats_dir,
        rasters_dir,
        swarm_dir,
        dashboards_dir,
    ):
        directory.mkdir(
            parents=True,
            exist_ok=True,
        )

    artifacts: list[dict[str, str]] = []

    trial_table_path = data_dir / "trial_table.csv"
    trial_df, excluded_df = _build_segmented_trial_table(
        behavioral_csv,
        trial_table_path,
        segments,
    )
    artifacts.append(
        _artifact(
            trial_table_path,
            "trial_table",
        )
    )

    excluded_path: Path | None = None
    if not excluded_df.empty:
        excluded_path = (
            data_dir / "excluded_unviewed_trials.csv"
        )
        excluded_df.to_csv(
            excluded_path,
            index=False,
        )
        artifacts.append(
            _artifact(
                excluded_path,
                "excluded_unviewed_trials",
            )
        )
        print(
            f"Excluded-trial audit written:\n  {excluded_path}"
        )

    align1_files = _align_all_neurons_segmented(
        patient_folder,
        align1_dir,
        segments,
    )
    artifacts.extend(
        _artifact(path, "align1_csv")
        for path in align1_files
    )

    align2_files = align_session_folder_align2(
        align1_input_dir=align1_dir,
        trial_table=trial_df,
        align2_output_dir=align2_dir,
    )
    artifacts.extend(
        _artifact(Path(path), "align2_csv")
        for path in align2_files
    )

    bin_size_s = _movie_bin_size_s_from_config(
        analysis_cfg
    )
    binned_files = bin_align1_folder(
        align1_dir=align1_dir,
        output_dir=binning_dir,
        bin_size_s=bin_size_s,
    )
    artifacts.extend(
        _artifact(Path(path), "binned_csv")
        for path in binned_files
    )

    clips_df = load_clip_table(
        trial_table_path
    )

    stats_csv = (
        stats_dir / "neuron_summary.csv"
    )

    output_tag = _derive_output_tag(json_path)

    summary = analyze_align1_folder(
        align1_dir=align1_dir,
        clips_df=clips_df,
        patient_id=str(patient_id),
        output_csv=stats_csv,
        output_tag=output_tag,
        min_rate_hz=analysis_cfg.min_rate_hz,
        pre_window_ms=analysis_cfg.pre_window_ms,
        post_window_ms=analysis_cfg.post_window_ms,
        alpha=analysis_cfg.alpha,
        significance_method="p_value",
    )
    artifacts.append(
        _artifact(
            stats_csv,
            "neuron_summary_csv",
        )
    )

    if summary.empty:
        raise ValueError(
            "neuron_summary.csv is empty. Stop and inspect alignment QC."
        )

    raster_pngs = plot_align1_folder(
        align1_dir=align1_dir,
        clips_table=trial_table_path,
        output_dir=rasters_dir,
        patient_id=str(patient_id),
        localization_file=str(localization_file),
        summary_csv=stats_csv,
        output_tag=output_tag,
        window_start_ms=analysis_cfg.raster_window_ms[0],
        window_end_ms=analysis_cfg.raster_window_ms[1],
        split_by_accuracy=True,
        show_clip_end_marker=True,
        smooth_type=analysis_cfg.smoothing,
        min_rate_hz=analysis_cfg.min_rate_hz,
    )
    artifacts.extend(
        _artifact(Path(path), "raster_png")
        for path in raster_pngs
    )

    trace = _write_localization_trace(
        align1_dir,
        localization_file,
        patient_root / "localization_trace.csv",
    )
    if trace is not None:
        artifacts.append(
            _artifact(
                trace,
                "localization_trace",
            )
        )

    generate_population_swarm_plot(
        summary_csv=stats_csv,
        output_dir=swarm_dir,
        localization_file=str(localization_file),
    )
    artifacts.append(
        _artifact(
            swarm_dir,
            "swarm_output_dir",
        )
    )

    (
        run_summary_df,
        dashboard_pngs,
    ) = generate_summary_figures(
        output_root=swarm_dir,
        summary_csv=stats_csv,
    )

    if not run_summary_df.empty:
        run_summary_csv = (
            dashboards_dir / "Run_Summary.csv"
        )
        run_summary_df.to_csv(
            run_summary_csv,
            index=False,
        )
        artifacts.append(
            _artifact(
                run_summary_csv,
                "run_summary_csv",
            )
        )

    artifacts.extend(
        _artifact(Path(path), "dashboard_png")
        for path in dashboard_pngs
    )

    qc = {
        "patient_id": patient_id,
        "route": "segmented",
        "mapping": (
            "movieAlignedTime = "
            "(rawNeuralTime-start_rel_rec[i]) + "
            "vid_segment[i][0]*(1+drift[i])"
        ),
        "segments": segments,
        "n_trials_before_viewing_coverage_filter":
            int(len(trial_df) + len(excluded_df)),
        "n_trials_analyzed": int(len(trial_df)),
        "n_trials_excluded_unviewed":
            int(len(excluded_df)),
        "n_neurons_in_summary": int(len(summary)),
        "behavioral_source": str(behavioral_csv),
        "metadata_source": str(json_path),
        "localization_source": str(localization_file),
    }

    qc_path = (
        patient_root / "segmented_alignment_qc.json"
    )
    qc_path.write_text(
        json.dumps(qc, indent=4) + "\n",
        encoding="utf-8",
    )
    artifacts.append(
        _artifact(
            qc_path,
            "segmented_alignment_qc",
        )
    )

    manifest = (
        patient_root / "pipeline_artifacts.json"
    )
    manifest.write_text(
        json.dumps(artifacts, indent=2) + "\n",
        encoding="utf-8",
    )

    print()
    print("=" * 78)
    print("SEGMENTED PATIENT RUN COMPLETE")
    print("=" * 78)
    print(f"Patient output      : {patient_root}")
    print(f"Trials analyzed     : {len(trial_df)}")
    print(f"Trials excluded     : {len(excluded_df)}")
    print(f"Neurons in summary  : {len(summary)}")
    print(f"Trial table         : {trial_table_path}")
    print(f"Neuron summary      : {stats_csv}")
    print(f"Segmented QC        : {qc_path}")
    if excluded_path is not None:
        print(f"Excluded trials     : {excluded_path}")
    print("=" * 78)

    return patient_root


def _print_segmented_dry_run(
    patient_folder: Path,
    output_root: Path,
    patient_id: int,
    behavioral_csv: Path,
    localization_file: Path,
    segments: list[dict[str, float]],
) -> None:
    print()
    print("=" * 78)
    print("SEGMENTED DRY RUN")
    print("=" * 78)
    print(f"Patient folder      : {patient_folder}")
    print(f"Output folder       : {output_root / str(patient_id)}")
    print(f"Behavioral source   : {behavioral_csv}")
    print(f"Localization        : {localization_file}")
    print(f"Segments            : {len(segments)}")
    print("Pipeline route      : generalized segmented alignment")
    print("=" * 78)


# =============================================================================
# One-patient orchestration
# =============================================================================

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
        print(f"Processing {patient_folder.name}")
        print("=" * 80)

        localization_file = _ensure_localization(
            patient_folder
        )

        behavioral_csv = _ensure_behavioral_table(
            patient_folder,
            memtest_path=memtest_path,
        )

        json_path = _ensure_patient_json(
            patient_folder
        )

        meta = json.loads(
            json_path.read_text(encoding="utf-8")
        )
        parsed_segments = _segments_from_metadata(
            meta
        )

        if parsed_segments is not None:
            patient_id, fps, segments = parsed_segments
            _print_segment_summary(
                patient_id,
                fps,
                segments,
            )
        else:
            patient_id = int(meta["pID"])
            segments = []

        if validate_against is not None:
            ok = validate_memtest_against_trial_table(
                patient_folder,
                behavioral_csv,
                validate_against,
            )
            if not ok:
                print(
                    "Validation failed. Pipeline will NOT continue."
                )
                return False

        if convert_only:
            print(
                "--convert-only requested. "
                "Stopping before neural pipeline."
            )
            return True

        route, reason = _choose_scientific_route(
            behavioral_csv,
            patient_folder,
            parsed_segments,
        )

        print()
        print("=" * 78)
        print("AUTOMATIC PIPELINE ROUTE")
        print("=" * 78)
        print(f"Route  : {route.upper()}")
        print(f"Reason : {reason}")
        print("=" * 78)

        if route == "standard":
            ok = _run_standard_route(
                patient_folder=patient_folder,
                output_root=output_root,
                analysis_cfg=analysis_cfg,
                raw_analysis_override=raw_analysis_override,
                dry_run=dry_run,
            )
            if ok:
                print(f"\nSUCCESS: {patient_folder.name}")
            return ok

        # Segmented route
        assert parsed_segments is not None
        patient_id, _, segments = parsed_segments

        if dry_run:
            _ensure_neuron_csvs(
                patient_folder,
                dry_run=True,
            )
            _print_segmented_dry_run(
                patient_folder,
                output_root,
                patient_id,
                behavioral_csv,
                localization_file,
                segments,
            )
            return True

        print()
        print(
            "This patient requires generalized segmented alignment. "
            "Unviewed gaps will remain gaps."
        )
        answer = input(
            "Continue with segmented patient pipeline? [Y/n]: "
        ).strip().lower()

        if answer not in ("", "y", "yes"):
            print(f"Skipping {patient_folder.name}.")
            return False

        _ensure_neuron_csvs(
            patient_folder,
            dry_run=False,
        )

        _run_segmented_pipeline(
            patient_folder=patient_folder,
            output_root=output_root,
            patient_id=patient_id,
            json_path=json_path,
            localization_file=localization_file,
            behavioral_csv=behavioral_csv,
            segments=segments,
            analysis_cfg=analysis_cfg,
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


# =============================================================================
# Main
# =============================================================================

def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Unified per-patient MovieParadigm launcher: normal CSV/JSON route, "
            "memtest fallback, manual metadata, and arbitrary-N segmented alignment."
        )
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Display the selected route/planned outputs without running analysis.",
    )

    parser.add_argument(
        "--convert-only",
        action="store_true",
        help=(
            "Create/locate behavioral CSV and metadata, validate them, "
            "then stop before the neural pipeline."
        ),
    )

    parser.add_argument(
        "--memtest",
        type=Path,
        default=None,
        help=(
            "Optional PRE-SLEEP memtest MAT path. "
            "Otherwise a picker is shown only when behavior CSV is absent."
        ),
    )

    parser.add_argument(
        "--validate-against",
        type=Path,
        default=None,
        metavar="TRIAL_TABLE_CSV",
        help=(
            "Known-good single-segment trial_table.csv for validating "
            "a memtest-derived behavioral route."
        ),
    )

    parser.add_argument(
        "--raster-window-ms",
        nargs=2,
        type=int,
        metavar=("START_MS", "END_MS"),
        default=None,
        help=(
            "Optional raster window in milliseconds. "
            "Example: --raster-window-ms -5000 5000"
        ),
    )

    args = parser.parse_args()

    patient_folders = _choose_patient_folders()
    if not patient_folders:
        print("No patient folders selected.")
        return 1

    if (
        args.memtest is not None
        or args.validate_against is not None
    ) and len(patient_folders) != 1:
        raise RuntimeError(
            "--memtest and --validate-against are single-patient options. "
            "Select exactly one patient folder."
        )

    if args.convert_only:
        output_root = Path.cwd()
    else:
        output_root = _choose_output_root(
            patient_folders
        )

    raw_analysis_override = (
        _analysis_override_from_args(
            args.raster_window_ms
        )
    )
    analysis_cfg = analysis_dict_to_config(
        raw_analysis_override
    )

    raster_window = getattr(
        analysis_cfg,
        "raster_window_ms",
        (-3000, 5000),
    )

    print()
    print("=" * 80)
    print("UNIFIED PATIENT LAUNCHER")
    print("=" * 80)
    print(f"Selected folders   : {len(patient_folders)}")
    print(f"Convert only       : {args.convert_only}")
    print(f"Dry run            : {args.dry_run}")
    if not args.convert_only:
        print(f"Output root        : {output_root}")
    print(
        f"Raster window      : "
        f"{raster_window[0]} to {raster_window[1]} ms"
    )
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
    print("Pipeline Summary")
    print("=" * 80)
    print(f"Patient folders selected : {len(patient_folders)}")
    print(f"Successful               : {n_success}")
    print(f"Failed / skipped         : {n_failed}")
    if not args.convert_only:
        print(f"Outputs written to       : {output_root}")
    print("=" * 80)

    if n_failed == 0:
        print("ALL PATIENTS COMPLETED SUCCESSFULLY")
        return 0

    print("PIPELINE COMPLETED WITH ERRORS")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
