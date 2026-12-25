#!/usr/bin/env python3
"""
EXPERIMENTAL memtest + piecewise movie-alignment launcher.

This launcher is intentionally separate from running/setup_and_run.py.

Use case
--------
Legacy MovieParadigm patients that have:
  * times_manual*.mat neural unit files
  * a localization workbook
  * a usable PRE-SLEEP memtest MAT
  * NO normal audio-alignment JSON / TTL_table
  * TWO separately aligned movie-viewing segments, each with its own:
        video start/end
        offset
        drift rate

The implementation generalizes the existing single-segment convention using
the semantics present in the audio JSON:

    segment_recording_start = start_rel_rec[i]
    segment_video_start     = vid_segment[i][0]
    corrected_video_time    = video_time * (1 + drift[i])

For a spike in segment i:

    movie_aligned_time =
        (raw_neural_time - segment_recording_start)
        + segment_video_start * (1 + drift[i])

The neural window for a segment is:

    segment_recording_start
        through
    segment_recording_start
        + (video_end - video_start) * (1 + drift[i])

This is important for resumed viewing: start_rel_rec is already the recording-
relative time at which that segment starts. The segment's video start must NOT
be added to start_rel_rec a second time.

Behavioral clip times are corrected with the drift belonging to the segment in
which the clip occurred.

This means an unviewed gap between movie segments remains a gap. The launcher
does NOT concatenate the two pieces or pretend the movie was viewed continuously.

Behavior route
--------------
If no existing refined/TTL behavioral CSV is present, the launcher can derive
recognition behavior directly from a PRE-SLEEP memtest MAT containing TRIAL_ID
and trial_struct.

Response safety rule (validated against P570)
---------------------------------------------
    1 = NO / forgotten
    2 = YES / remembered

A small number (<=5%) of 0/-1 responses may be dropped ONLY when every such
trial has response time >=9.5 s, consistent with a timeout/no-response.
Otherwise conversion stops. This accepts P557's few ~10 s timeouts while
rejecting the abnormal response-storage patterns seen in P551/P553/P561.

IMPORTANT
---------
This is experimental. Do NOT run refresh_cohort.py until the patient's
trial_table.csv, align1 output, and neuron_summary.csv have been inspected.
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
    from .pipeline_executor import analysis_dict_to_config
except ImportError:  # pragma: no cover
    from config import PIPELINE_ANALYSIS_CONFIG
    from pipeline_executor import analysis_dict_to_config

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
TIMEOUT_MIN_S = 9.5
MAX_INVALID_RESPONSE_FRACTION = 0.05

MEMTEST_REQUIRED_FIELDS = (
    "resp_answer",
    "resp_time",
    "trigger_trial_start_getsecs",
    "trigger_trial_end_getsecs",
    "clip_start_time",
    "clip_end_time",
)


# -----------------------------------------------------------------------------
# Pickers / prompts
# -----------------------------------------------------------------------------

def _choose_patient_folder() -> Path:
    root = tk.Tk()
    root.withdraw()
    try:
        folder = filedialog.askdirectory(
            title="Select TWO-SEGMENT legacy patient INPUT folder"
        )
    finally:
        root.destroy()
    if not folder:
        raise RuntimeError("No patient folder selected.")
    return Path(folder)


def _choose_output_root(patient_folder: Path) -> Path:
    root = tk.Tk()
    root.withdraw()
    try:
        folder = filedialog.askdirectory(
            title="Select shared patient OUTPUT folder (e.g. New Script Output)",
            initialdir=str(patient_folder.parent),
        )
    finally:
        root.destroy()
    if not folder:
        raise RuntimeError("No output folder selected.")
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    return out


def _choose_memtest(patient_folder: Path) -> Path:
    root = tk.Tk()
    root.withdraw()
    try:
        filename = filedialog.askopenfilename(
            title=f"Select PRE-SLEEP memtest MAT for {patient_folder.name}",
            initialdir=str(patient_folder),
            filetypes=[("MATLAB MAT files", "*.mat"), ("All files", "*")],
        )
    finally:
        root.destroy()
    if not filename:
        raise RuntimeError("No memtest MAT selected.")
    return Path(filename)


def _choose_localization(patient_folder: Path) -> Path:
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


def _infer_patient_id(folder: Path) -> str | None:
    m = re.match(r"^P?(\d+)", folder.name, flags=re.IGNORECASE)
    return m.group(1) if m else None


def _prompt_patient_id(folder: Path) -> int:
    inferred = _infer_patient_id(folder)
    while True:
        if inferred:
            raw = input(f"Patient ID [{inferred}]: ").strip() or inferred
        else:
            raw = input("Patient ID: ").strip()
        m = re.fullmatch(r"P?(\d+)", raw, flags=re.IGNORECASE)
        if m:
            return int(m.group(1))
        print("  Enter a numeric patient ID, e.g. 557 or P557.")


# -----------------------------------------------------------------------------
# Localization / neural inputs
# -----------------------------------------------------------------------------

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
    source = _choose_localization(patient_folder)

    if not re.fullmatch(r"sub-\d+_localizations\.xlsx", source.name, re.IGNORECASE):
        print(
            f"WARNING: selected localization filename is {source.name!r}, "
            "not the usual sub-###_localizations.xlsx pattern."
        )

    destination = patient_folder / source.name
    if source.resolve() != destination.resolve():
        shutil.copy2(source, destination)
        print(f"Copied localization into patient folder:\n  {destination}")
    return destination


def _ensure_neuron_csvs(patient_folder: Path) -> list[Path]:
    existing = sorted(patient_folder.glob("times_manual*_unit_*.csv"))
    if existing:
        print(f"Found {len(existing)} preprocessed neuron CSVs; skipping preprocessing.")
        return existing

    mats = sorted(patient_folder.glob("times_manual*.mat"))
    if not mats:
        raise FileNotFoundError(
            "No times_manual*.mat files and no preprocessed neuron CSVs found."
        )

    print(f"\nFound {len(mats)} times_manual MAT files.")
    print("Running normal preprocessing...")
    convert_folder(patient_folder)

    csvs = sorted(patient_folder.glob("times_manual*_unit_*.csv"))
    if not csvs:
        raise RuntimeError("Preprocessing completed but produced no neuron CSVs.")
    print(f"Preprocessing complete: {len(csvs)} neuron CSVs.")
    return csvs


# -----------------------------------------------------------------------------
# Memtest -> behavioral CSV
# -----------------------------------------------------------------------------

def _existing_behavioral_tables(folder: Path) -> list[Path]:
    refined = sorted(folder.glob("*clip*refined*.csv"))
    if refined:
        return refined
    return sorted(folder.glob("*TTL_table.csv"))


def _extract_struct_field(trial_struct: Any, field: str, n_trials: int) -> np.ndarray:
    arr = np.asarray(trial_struct).reshape(-1)

    if len(arr) == n_trials and all(hasattr(x, field) for x in arr):
        return np.asarray([getattr(x, field) for x in arr]).reshape(-1)

    if hasattr(trial_struct, field):
        values = np.asarray(getattr(trial_struct, field)).reshape(-1)
        if len(values) == n_trials:
            return values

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

    response = pd.to_numeric(pd.Series(fields["resp_answer"]), errors="coerce")
    rt = pd.to_numeric(pd.Series(fields["resp_time"]), errors="coerce")

    if not response.notna().all() or not rt.notna().all():
        raise ValueError("Memtest has missing/non-numeric response or response-time values.")

    valid = response.isin([1, 2])
    invalid = ~valid
    n_invalid = int(invalid.sum())
    invalid_fraction = n_invalid / n_trials if n_trials else 0.0

    if n_invalid:
        invalid_rts = rt[invalid]
        invalid_codes = sorted(
            int(x) for x in response[invalid].unique().tolist()
        )
        too_many = invalid_fraction > MAX_INVALID_RESPONSE_FRACTION
        ordinary_rt = bool((invalid_rts < TIMEOUT_MIN_S).any())

        if too_many or ordinary_rt:
            raise ValueError(
                "Memtest response coding failed safety validation. "
                f"Observed response values: "
                f"{sorted(int(x) for x in response.unique().tolist())}. "
                f"Invalid codes: {invalid_codes}. "
                f"Invalid trials: {n_invalid}/{n_trials} "
                f"({100*invalid_fraction:.1f}%). "
                "Invalid-coded trials may be dropped only when <=5% of trials "
                f"and every invalid trial has RT >= {TIMEOUT_MIN_S:.1f} s."
            )

        print(
            f"\nDropping {n_invalid} timeout/no-response trial(s); "
            f"all have RT >= {TIMEOUT_MIN_S:.1f} s."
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

    for col in (
        "trialNumber",
        "movieID",
        "clipID",
        "response",
        "frameOn",
        "frameOff",
        "clipStartTime",
        "clipEndTime",
    ):
        df[col] = pd.to_numeric(df[col], errors="coerce")

    if df.isna().any().any():
        required = [
            "trialNumber", "movieID", "clipID", "response",
            "frameOn", "frameOff", "clipStartTime", "clipEndTime",
        ]
        bad = [c for c in required if df[c].isna().any()]
        if bad:
            raise ValueError(
                "Memtest conversion produced missing required values in: "
                + ", ".join(bad)
            )

    print("\n" + "-" * 72)
    print("MEMTEST CONVERSION")
    print("-" * 72)
    print(f"Source trials     : {n_trials}")
    print(f"Usable responses  : {len(df)}")
    print(f"Dropped timeouts  : {n_invalid}")
    print("Usable movieID 1  : "
          f"{int((pd.to_numeric(df['movieID']) == 1).sum())}")
    print("Responses:")
    for value, count in df["response"].value_counts().sort_index().items():
        label = "forgotten/NO" if int(value) == 1 else "remembered/YES"
        print(f"  {int(value)} ({label}): {int(count)}")
    print("-" * 72)

    return df


def _ensure_behavioral_csv(
    patient_folder: Path,
    memtest_arg: Path | None,
) -> Path:
    existing = _existing_behavioral_tables(patient_folder)
    if len(existing) == 1:
        print(f"Using existing behavioral table: {existing[0].name}")
        return existing[0]
    if len(existing) > 1:
        raise RuntimeError(
            "Multiple behavioral tables found:\n"
            + "\n".join(f"  {p.name}" for p in existing)
        )

    memtest = memtest_arg or _choose_memtest(patient_folder)
    df = memtest_to_behavioral_dataframe(memtest)

    pid = _infer_patient_id(patient_folder) or "patient"
    out = patient_folder / f"{pid}_memtest_clip_refined.csv"

    answer = input(
        f"Write memtest-derived behavioral CSV?\n  {out}\n[Y/n]: "
    ).strip().lower()
    if answer not in ("", "y", "yes"):
        raise RuntimeError("Behavioral conversion cancelled.")

    df.to_csv(out, index=False)
    print(f"Behavioral CSV written:\n  {out}")
    return out


# -----------------------------------------------------------------------------
# Piecewise metadata
# -----------------------------------------------------------------------------

def _as_float_list(value: Any, name: str) -> list[float]:
    if isinstance(value, (list, tuple)):
        vals = list(value)
    else:
        vals = [value]
    try:
        out = [float(x) for x in vals]
    except Exception as exc:
        raise ValueError(f"Invalid {name}: {value!r}") from exc
    if not all(math.isfinite(x) for x in out):
        raise ValueError(f"Invalid {name}: values must be finite.")
    return out


def _validate_segments(segments: list[dict[str, float]]) -> None:
    if len(segments) != 2:
        raise ValueError(
            f"This dedicated launcher requires exactly TWO segments; got {len(segments)}."
        )

    previous_video_end = None
    previous_neural_end = None

    for i, seg in enumerate(segments, start=1):
        a = seg["video_start"]
        b = seg["video_end"]
        offset = seg["offset"]
        drift = seg["drift"]
        factor = 1.0 + drift

        if b <= a:
            raise ValueError(f"Segment {i}: video end must be > video start.")
        if factor <= 0:
            raise ValueError(f"Segment {i}: invalid drift factor {factor}.")

        corrected_start = a * factor
        corrected_end = b * factor

        # start_rel_rec / gsheet_start is the recording-relative time at which
        # THIS viewed segment begins. Do not add the segment's video start to
        # it again.
        neural_start = offset
        neural_end = offset + (b - a) * factor

        seg["corrected_video_start"] = corrected_start
        seg["corrected_video_end"] = corrected_end
        seg["neural_start"] = neural_start
        seg["neural_end"] = neural_end

        if previous_video_end is not None and a < previous_video_end:
            raise ValueError("Video segments overlap or are out of order.")
        if previous_neural_end is not None and neural_start < previous_neural_end:
            raise ValueError(
                "Derived neural recording windows overlap or are out of order. "
                "Check the offsets, drifts, and movie segments."
            )

        previous_video_end = b
        previous_neural_end = neural_end


def _segments_from_metadata(meta: dict[str, Any]) -> tuple[int, float, list[dict[str, float]]]:
    pid = int(meta["pID"])
    fps = float(meta.get("fps", DEFAULT_FPS))

    vid = meta.get("vid_segment")
    if not isinstance(vid, (list, tuple)) or len(vid) != 2:
        raise ValueError("Piecewise JSON must contain exactly two vid_segment entries.")

    drifts = _as_float_list(meta.get("gsheet_drift_rate"), "gsheet_drift_rate")
    if len(drifts) != 2:
        raise ValueError("Piecewise JSON must contain exactly two drift rates.")

    # Prefer explicitly relative offsets. For a normal absolute-time JSON,
    # fall back to start_unix - rec_t0_unix.
    if "start_rel_rec" in meta:
        offsets = _as_float_list(meta["start_rel_rec"], "start_rel_rec")
    elif "gsheet_start" in meta:
        offsets = _as_float_list(meta["gsheet_start"], "gsheet_start")
    else:
        starts = _as_float_list(meta.get("start_unix"), "start_unix")
        rec_t0 = float(meta.get("rec_t0_unix", 0.0))
        offsets = [x - rec_t0 for x in starts]

    if len(offsets) != 2:
        raise ValueError("Piecewise JSON must contain exactly two offsets.")

    segments = []
    for i in range(2):
        pair = vid[i]
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            raise ValueError(f"Invalid vid_segment[{i}]: {pair!r}")
        segments.append(
            {
                "video_start": float(pair[0]),
                "video_end": float(pair[1]),
                "offset": float(offsets[i]),
                "drift": float(drifts[i]),
            }
        )

    _validate_segments(segments)
    return pid, fps, segments


def _print_piecewise_summary(
    patient_id: int,
    fps: float,
    segments: list[dict[str, float]],
) -> None:
    print()
    print("=" * 78)
    print("PIECEWISE MOVIE ALIGNMENT")
    print("=" * 78)
    print(f"Patient : {patient_id}")
    print(f"FPS     : {fps}")
    print()
    for i, seg in enumerate(segments, start=1):
        print(f"Segment {i}")
        print(
            f"  video range       : {seg['video_start']:.6f} -> "
            f"{seg['video_end']:.6f} s"
        )
        print(f"  recording start   : {seg['offset']:.9g} s relative to rec t0")
        print(f"  drift             : {seg['drift']:.9g}")
        print(f"  multiplier        : {1.0 + seg['drift']:.9g}")
        print(
            f"  corrected movie   : {seg['corrected_video_start']:.6f} -> "
            f"{seg['corrected_video_end']:.6f} s"
        )
        print(
            f"  neural window     : {seg['neural_start']:.6f} -> "
            f"{seg['neural_end']:.6f} s"
        )
        print()

    video_gap = segments[1]["video_start"] - segments[0]["video_end"]
    neural_gap = segments[1]["neural_start"] - segments[0]["neural_end"]
    print(f"Unviewed video gap : {video_gap:.6f} s")
    print(f"Neural-time gap    : {neural_gap:.6f} s")
    print("=" * 78)


def _create_piecewise_metadata(patient_folder: Path) -> Path:
    print()
    print("=" * 78)
    print("NO JSON FOUND - TWO-SEGMENT MANUAL ALIGNMENT")
    print("=" * 78)
    print(
        "Enter the TWO rows of movie timing exactly as reported by the "
        "authoritative Movie sheet."
    )
    print(
        "For each segment: video start/end, offset, and drift rate."
    )
    print()

    pid = _prompt_patient_id(patient_folder)
    segments: list[dict[str, float]] = []

    for i in (1, 2):
        print(f"\n--- Segment {i} ---")
        if i == 1:
            video_start = _prompt_float("Video segment start (s)", 0.0)
        else:
            video_start = _prompt_float("Video segment start (s)")
        video_end = _prompt_float("Video segment end (s)")
        offset = _prompt_float("Segment start relative to neural recording t0 (s)")
        drift = _prompt_float("Drift rate")
        segments.append(
            {
                "video_start": video_start,
                "video_end": video_end,
                "offset": offset,
                "drift": drift,
            }
        )

    fps = _prompt_float("Video FPS", DEFAULT_FPS)
    _validate_segments(segments)
    _print_piecewise_summary(pid, fps, segments)

    answer = input("Write this piecewise JSON and continue? [Y/n]: ").strip().lower()
    if answer not in ("", "y", "yes"):
        raise RuntimeError("Piecewise metadata entry cancelled.")

    out = patient_folder / f"{pid}_manual_piecewise_movie_start_time.json"
    meta = {
        "pID": pid,
        "rec_t0_unix": 0.0,
        "start_unix": [s["offset"] for s in segments],
        "gsheet_start": [s["offset"] for s in segments],
        "start_rel_rec": [s["offset"] for s in segments],
        "gsheet_drift_rate": [s["drift"] for s in segments],
        "drift_correction_multiplier": [1.0 + s["drift"] for s in segments],
        "vid_segment": [
            [s["video_start"], s["video_end"]] for s in segments
        ],
        "fps": fps,
        "time_units": "seconds",
        "manual_metadata": True,
        "manual_piecewise_metadata": True,
        "piecewise_mapping": (
            "start_rel_rec[i] is recording-relative start of viewed segment i; "
            "movieAlignedTime = (rawNeuralTime-start_rel_rec[i]) + "
            "vid_segment[i][0]*(1+drift[i])"
        ),
        "json_created": datetime.now().astimezone().isoformat(timespec="seconds"),
        "note": (
            "Experimental two-segment manual metadata. start_rel_rec values "
            "are the recording-relative START TIMES of their corresponding "
            "viewed segments."
        ),
    }
    out.write_text(json.dumps(meta, indent=4) + "\n", encoding="utf-8")
    print(f"Piecewise metadata written:\n  {out}")
    return out


def _ensure_piecewise_metadata(
    patient_folder: Path,
) -> tuple[Path, int, float, list[dict[str, float]]]:
    jsons = sorted(patient_folder.glob("*.json"))
    if len(jsons) > 1:
        raise RuntimeError(
            "Expected zero or one JSON, found:\n"
            + "\n".join(f"  {p.name}" for p in jsons)
        )

    if not jsons:
        json_path = _create_piecewise_metadata(patient_folder)
    else:
        json_path = jsons[0]
        print(f"Using existing metadata JSON: {json_path.name}")

    meta = json.loads(json_path.read_text(encoding="utf-8"))
    pid, fps, segments = _segments_from_metadata(meta)
    _print_piecewise_summary(pid, fps, segments)
    return json_path, pid, fps, segments


# -----------------------------------------------------------------------------
# Piecewise behavioral timing
# -----------------------------------------------------------------------------

def _build_piecewise_trial_table(
    behavioral_csv: Path,
    output_csv: Path,
    segments: list[dict[str, float]],
) -> pd.DataFrame:
    """
    First use the normal parser with zero drift so filtering, response->accuracy,
    frame timing, trial ordering, and plotting fields remain identical to the
    standard pipeline. Then apply the appropriate segment-specific drift.
    """
    temp = output_csv.with_name("_trial_table_before_piecewise_drift.csv")

    base, _ = build_trial_table(
        ttl_csv=behavioral_csv,
        output_csv=temp,
        drift_rate_slope=0.0,
    )

    if base.empty:
        raise ValueError("Behavioral parser produced no Movie-24 trials.")

    raw_start = pd.to_numeric(base["clipStartTime"], errors="coerce")
    raw_end = pd.to_numeric(base["clipEndTime"], errors="coerce")

    segment_index = pd.Series(pd.NA, index=base.index, dtype="Int64")

    for i, seg in enumerate(segments, start=1):
        mask = (
            (raw_start >= seg["video_start"])
            & (raw_end <= seg["video_end"])
        )
        segment_index.loc[mask] = i

    bad = segment_index.isna()
    if bad.any():
        cols = [
            c for c in ("trialNumber", "clipID", "frameOn", "frameOff",
                        "clipStartTime", "clipEndTime")
            if c in base.columns
        ]
        raise ValueError(
            "At least one analyzed clip falls in the unviewed gap, outside both "
            "movie segments, or crosses a segment boundary. No analysis was run.\n"
            + base.loc[bad, cols].to_string(index=False)
        )

    out = base.copy()
    out["alignmentSegment"] = segment_index.astype(int)

    for i, seg in enumerate(segments, start=1):
        mask = out["alignmentSegment"] == i
        factor = 1.0 + seg["drift"]

        # Preserve the existing pipeline convention:
        # frame/fps movie time is multiplied by the drift correction factor.
        out.loc[mask, "clipStartTime"] = raw_start.loc[mask] * factor
        out.loc[mask, "clipEndTime"] = raw_end.loc[mask] * factor

    out["clipStartTimeMs"] = (
        pd.to_numeric(out["clipStartTime"]) * 1000.0
    ).round().astype(int)
    out["clipEndTimeMs"] = (
        pd.to_numeric(out["clipEndTime"]) * 1000.0
    ).round().astype(int)
    out["clipDurationMs"] = out["clipEndTimeMs"] - out["clipStartTimeMs"]
    out["clipDurationSec"] = out["clipEndTime"] - out["clipStartTime"]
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

    output_csv.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(output_csv, index=False)

    try:
        temp.unlink()
    except OSError:
        pass

    print()
    print("=" * 78)
    print("PIECEWISE TRIAL TABLE QC")
    print("=" * 78)
    print(f"Analyzed Movie-24 trials : {len(out)}")
    for i in (1, 2):
        d = out[out["alignmentSegment"] == i]
        n_rem = int((pd.to_numeric(d["isAccurate"]) == 1).sum())
        n_forg = int((pd.to_numeric(d["isAccurate"]) == 0).sum())
        print(
            f"Segment {i}: {len(d)} trials "
            f"({n_rem} remembered, {n_forg} forgotten)"
        )
    print(f"Saved: {output_csv}")
    print("=" * 78)

    return out


# -----------------------------------------------------------------------------
# Piecewise Align1
# -----------------------------------------------------------------------------

def _align_one_neuron_piecewise(
    spike_csv: Path,
    output_path: Path,
    segments: list[dict[str, float]],
) -> Path:
    df = pd.read_csv(spike_csv)

    required = {"units", "s"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(
            f"{spike_csv.name} missing required columns: {sorted(missing)}"
        )

    units = pd.to_numeric(df["units"], errors="raise").astype(int)
    raw = pd.to_numeric(df["s"], errors="coerce")
    valid = raw.notna()
    source = pd.DataFrame(
        {
            "units": units[valid].to_numpy(),
            "spikeTimeRawS": raw[valid].to_numpy(dtype=float),
        }
    )

    pieces = []

    for i, seg in enumerate(segments, start=1):
        mask = (
            (source["spikeTimeRawS"] >= seg["neural_start"])
            & (source["spikeTimeRawS"] <= seg["neural_end"])
        )
        part = source.loc[mask].copy()
        if part.empty:
            continue

        # start_rel_rec is the recording-relative start of THIS segment.
        # Convert elapsed neural time within the segment back onto the global
        # corrected movie-time axis used by the behavioral trial table.
        part["movieAlignedTimeS"] = (
            part["spikeTimeRawS"]
            - seg["offset"]
            + seg["video_start"] * (1.0 + seg["drift"])
        )
        part["movieAlignedTimeMs"] = part["movieAlignedTimeS"] * 1000.0
        part["alignmentSegment"] = i
        pieces.append(part)

    if pieces:
        aligned = pd.concat(pieces, ignore_index=True)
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

    output_path.parent.mkdir(parents=True, exist_ok=True)
    aligned.to_csv(output_path, index=False, float_format="%.4f")
    return output_path


def _align_all_neurons_piecewise(
    patient_folder: Path,
    align1_dir: Path,
    segments: list[dict[str, float]],
) -> list[Path]:
    inputs = sorted(patient_folder.glob("times_manual*_unit_*.csv"))
    if not inputs:
        raise FileNotFoundError("No preprocessed neuron CSVs available for Align1.")

    outputs = []
    for spike_csv in inputs:
        out = align1_dir / f"align1_{spike_csv.name}"
        outputs.append(
            _align_one_neuron_piecewise(
                spike_csv=spike_csv,
                output_path=out,
                segments=segments,
            )
        )

    # Aggregate coverage QC across all units.
    total_by_segment = {1: 0, 2: 0}
    nonempty_by_segment = {1: 0, 2: 0}
    for path in outputs:
        d = pd.read_csv(path)
        if "alignmentSegment" not in d.columns or d.empty:
            continue
        for i in (1, 2):
            n = int((pd.to_numeric(d["alignmentSegment"], errors="coerce") == i).sum())
            total_by_segment[i] += n
            nonempty_by_segment[i] += int(n > 0)

    print()
    print("=" * 78)
    print("PIECEWISE ALIGN1 QC")
    print("=" * 78)
    print(f"Neuron files: {len(outputs)}")
    for i in (1, 2):
        print(
            f"Segment {i}: {total_by_segment[i]} spikes across "
            f"{nonempty_by_segment[i]}/{len(outputs)} neuron files"
        )
        if total_by_segment[i] == 0:
            raise ValueError(
                f"No neural spikes were found in segment {i}'s derived neural "
                "window. Check offset/drift/segment values before continuing."
            )
    print("=" * 78)

    return outputs


# -----------------------------------------------------------------------------
# Remaining normal pipeline stages
# -----------------------------------------------------------------------------

def _write_localization_trace(
    align1_dir: Path,
    localization_file: Path,
    output_path: Path,
) -> Path | None:
    loc_df = load_localization_map(localization_file)
    align1_files = sorted(align1_dir.glob("align1_*.csv"))
    if not align1_files:
        return None

    rows = []
    for path in align1_files:
        neuron_name = path.name.removeprefix("align1_").removesuffix(".csv")
        try:
            electrode_code, full_location, region_abbr = infer_neuron_localization(
                neuron_name, loc_df
            )
        except Exception:
            electrode_code, full_location, region_abbr = (
                "UNKNOWN", "Unknown", "UNKNOWN"
            )
        rows.append(
            {
                "neuron_name": neuron_name,
                "electrode_code": electrode_code,
                "full_location": full_location,
                "region_abbr": region_abbr,
            }
        )

    pd.DataFrame(rows).to_csv(output_path, index=False)
    return output_path


def _artifact(path: Path, artifact_type: str) -> dict[str, str]:
    return {
        "name": path.name,
        "path": str(path),
        "artifact_type": artifact_type,
    }


def _run_piecewise_pipeline(
    patient_folder: Path,
    output_root: Path,
    patient_id: int,
    localization_file: Path,
    behavioral_csv: Path,
    segments: list[dict[str, float]],
    analysis_cfg: Any,
) -> Path:
    patient_root = output_root / str(patient_id)

    if patient_root.exists():
        answer = input(
            f"\nOutput folder already exists:\n  {patient_root}\n"
            "Delete it and rebuild this experimental patient from scratch? [y/N]: "
        ).strip().lower()
        if answer not in ("y", "yes"):
            raise RuntimeError(
                "Existing patient output was not deleted. Experimental run cancelled."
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

    for d in (
        data_dir, align1_dir, align2_dir, binning_dir, stats_dir,
        rasters_dir, swarm_dir, dashboards_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    artifacts: list[dict[str, str]] = []

    trial_table_path = data_dir / "trial_table.csv"
    trial_df = _build_piecewise_trial_table(
        behavioral_csv=behavioral_csv,
        output_csv=trial_table_path,
        segments=segments,
    )
    artifacts.append(_artifact(trial_table_path, "trial_table"))

    align1_files = _align_all_neurons_piecewise(
        patient_folder=patient_folder,
        align1_dir=align1_dir,
        segments=segments,
    )
    artifacts.extend(_artifact(p, "align1_csv") for p in align1_files)

    align2_files = align_session_folder_align2(
        align1_input_dir=align1_dir,
        trial_table=trial_df,
        align2_output_dir=align2_dir,
    )
    artifacts.extend(_artifact(Path(p), "align2_csv") for p in align2_files)

    bin_size_s = int(
        getattr(
            analysis_cfg,
            "movie_bin_size_s",
            getattr(PIPELINE_ANALYSIS_CONFIG, "movie_bin_size_s", 10),
        )
    )
    binned = bin_align1_folder(
        align1_dir=align1_dir,
        output_dir=binning_dir,
        bin_size_s=bin_size_s,
    )
    artifacts.extend(_artifact(Path(p), "binned_csv") for p in binned)

    clips_df = load_clip_table(trial_table_path)
    stats_csv = stats_dir / "neuron_summary.csv"
    summary = analyze_align1_folder(
        align1_dir=align1_dir,
        clips_df=clips_df,
        patient_id=str(patient_id),
        output_csv=stats_csv,
        output_tag="",
        min_rate_hz=analysis_cfg.min_rate_hz,
        pre_window_ms=analysis_cfg.pre_window_ms,
        post_window_ms=analysis_cfg.post_window_ms,
        alpha=analysis_cfg.alpha,
        significance_method="p_value",
    )
    artifacts.append(_artifact(stats_csv, "neuron_summary_csv"))

    if summary.empty:
        raise ValueError(
            "neuron_summary.csv is empty. Stop here and inspect alignment QC."
        )

    raster_pngs = plot_align1_folder(
        align1_dir=align1_dir,
        clips_table=trial_table_path,
        output_dir=rasters_dir,
        patient_id=str(patient_id),
        localization_file=str(localization_file),
        summary_csv=stats_csv,
        output_tag="",
        window_start_ms=analysis_cfg.raster_window_ms[0],
        window_end_ms=analysis_cfg.raster_window_ms[1],
        split_by_accuracy=True,
        show_clip_end_marker=True,
        smooth_type=analysis_cfg.smoothing,
        min_rate_hz=analysis_cfg.min_rate_hz,
    )
    artifacts.extend(_artifact(Path(p), "raster_png") for p in raster_pngs)

    trace = _write_localization_trace(
        align1_dir,
        localization_file,
        patient_root / "localization_trace.csv",
    )
    if trace:
        artifacts.append(_artifact(trace, "localization_trace"))

    generate_population_swarm_plot(
        summary_csv=stats_csv,
        output_dir=swarm_dir,
        localization_file=str(localization_file),
    )
    artifacts.append(_artifact(swarm_dir, "swarm_output_dir"))

    run_summary_df, dashboard_pngs = generate_summary_figures(
        output_root=swarm_dir,
        summary_csv=stats_csv,
    )
    if not run_summary_df.empty:
        run_summary_csv = dashboards_dir / "Run_Summary.csv"
        run_summary_df.to_csv(run_summary_csv, index=False)
        artifacts.append(_artifact(run_summary_csv, "run_summary_csv"))
    artifacts.extend(_artifact(Path(p), "dashboard_png") for p in dashboard_pngs)

    # Preserve the exact piecewise parameters alongside outputs.
    piecewise_qc = {
        "patient_id": patient_id,
        "mapping": ("movieAlignedTime = (rawNeuralTime-start_rel_rec[i]) + ""vid_segment[i][0]*(1+drift[i])"),
        "segments": segments,
        "n_trials": int(len(trial_df)),
        "n_neurons_in_summary": int(len(summary)),
        "behavioral_source": str(behavioral_csv),
        "localization_source": str(localization_file),
    }
    qc_path = patient_root / "piecewise_alignment_qc.json"
    qc_path.write_text(json.dumps(piecewise_qc, indent=4) + "\n", encoding="utf-8")
    artifacts.append(_artifact(qc_path, "piecewise_alignment_qc"))

    manifest = patient_root / "pipeline_artifacts.json"
    manifest.write_text(json.dumps(artifacts, indent=2) + "\n", encoding="utf-8")

    print()
    print("=" * 78)
    print("EXPERIMENTAL TWO-SEGMENT RUN COMPLETE")
    print("=" * 78)
    print(f"Patient output      : {patient_root}")
    print(f"Trials analyzed     : {len(trial_df)}")
    print(f"Neurons in summary  : {len(summary)}")
    print(f"Trial table         : {trial_table_path}")
    print(f"Neuron summary      : {stats_csv}")
    print(f"Piecewise QC        : {qc_path}")
    print()
    print("DO NOT run refresh_cohort.py yet.")
    print("Inspect trial_table.csv + piecewise_alignment_qc.json first.")
    print("=" * 78)

    return patient_root


# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------

def _analysis_override(
    raster_window_ms: tuple[int, int] | None,
) -> dict[str, Any] | None:
    if raster_window_ms is None:
        return None
    a, b = raster_window_ms
    if a >= b:
        raise ValueError("Raster window must be increasing.")
    return {"raster_window_ms": [a, b]}


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "EXPERIMENTAL two-segment MovieParadigm launcher using a memtest "
            "behavioral source and piecewise offset/drift alignment."
        )
    )
    parser.add_argument(
        "--memtest",
        type=Path,
        default=None,
        help="Optional PRE-SLEEP memtest MAT; otherwise a picker is shown.",
    )
    parser.add_argument(
        "--convert-only",
        action="store_true",
        help="Create/locate behavioral CSV and piecewise metadata, then stop.",
    )
    parser.add_argument(
        "--raster-window-ms",
        nargs=2,
        type=int,
        metavar=("START_MS", "END_MS"),
        default=None,
    )
    args = parser.parse_args()

    try:
        patient_folder = _choose_patient_folder()

        print()
        print("=" * 78)
        print("EXPERIMENTAL TWO-SEGMENT LAUNCHER")
        print("=" * 78)
        print(f"Patient folder : {patient_folder}")
        print("=" * 78)

        localization = _ensure_localization(patient_folder)
        behavioral = _ensure_behavioral_csv(patient_folder, args.memtest)
        _, patient_id, fps, segments = _ensure_piecewise_metadata(patient_folder)

        if args.convert_only:
            print("\n--convert-only requested. No neural pipeline was run.")
            return 0

        _ensure_neuron_csvs(patient_folder)

        analysis_cfg = analysis_dict_to_config(
            _analysis_override(args.raster_window_ms)
        )
        output_root = _choose_output_root(patient_folder)

        _run_piecewise_pipeline(
            patient_folder=patient_folder,
            output_root=output_root,
            patient_id=patient_id,
            localization_file=localization,
            behavioral_csv=behavioral,
            segments=segments,
            analysis_cfg=analysis_cfg,
        )
        return 0

    except Exception as exc:
        print()
        print("=" * 78)
        print("EXPERIMENTAL TWO-SEGMENT RUN FAILED")
        print("=" * 78)
        print(exc)
        print("=" * 78)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
