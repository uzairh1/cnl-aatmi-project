#!/usr/bin/env python3
"""Interactive per-patient pipeline launcher with folder discovery and optional dry-run.

If a selected legacy patient folder has no JSON metadata, the launcher can
interactively create minimal single-segment manual movie-alignment metadata and
then continue through the normal validation and scientific pipeline.

Cross-patient aggregation is intentionally NOT run here. After processing patients,
run refresh_cohort.py separately to rebuild the authoritative cohort outputs.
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



DEFAULT_MANUAL_FPS = 29.97


def _existing_jsons(folder: Path) -> list[Path]:
    """Return JSON files directly inside a patient input folder."""
    return sorted(
        path
        for path in folder.glob("*.json")
        if path.is_file()
    )


def _infer_patient_id_from_folder(folder: Path) -> str | None:
    """
    Infer a numeric patient ID from common input-folder names.

    Examples:
        562      -> 562
        562_box  -> 562
        P562     -> 562
    """
    match = re.match(
        r"^P?(\d+)",
        folder.name,
        flags=re.IGNORECASE,
    )
    return match.group(1) if match else None


def _prompt_float(
    label: str,
    *,
    default: float | None = None,
) -> float:
    """Prompt until the user enters a finite numeric value."""
    while True:
        prompt = (
            f"{label}: "
            if default is None
            else f"{label} [{default}]: "
        )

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
    """Prompt for patient ID, offering the folder name when possible."""
    inferred = _infer_patient_id_from_folder(folder)

    while True:
        if inferred is not None:
            raw = input(
                f"Patient ID [{inferred}]: "
            ).strip()

            if raw == "":
                raw = inferred
        else:
            raw = input(
                "Patient ID: "
            ).strip()

        match = re.fullmatch(
            r"P?(\d+)",
            raw,
            flags=re.IGNORECASE,
        )

        if match:
            return int(match.group(1))

        print(
            "  Enter the numeric patient ID, "
            "for example 562 or P562."
        )


def _create_manual_metadata_json(
    patient_folder: Path,
) -> Path:
    """
    Interactively create minimal legacy movie-alignment metadata.

    This supports one continuous movie segment with one movie-start offset
    and one drift rate.

    The existing downstream pipeline uses:

        session_start_seconds = start_unix_0 - matLab

    Therefore manual metadata deliberately uses a RELATIVE timing coordinate:

        rec_t0_unix = 0
        start_unix  = supplied movie-start offset

    Their difference is exactly the scientifically relevant movie-to-neural
    recording offset. These are explicitly marked as relative/manual values
    in the generated JSON.
    """

    print()
    print("=" * 72)
    print("NO JSON FOUND - MANUAL LEGACY METADATA")
    print("=" * 72)
    print(f"Patient folder : {patient_folder}")
    print()
    print(
        "This mode is for a SINGLE continuous movie segment "
        "with one movie-start offset and one drift rate."
    )
    print(
        "Enter values from the authoritative source "
        "(for example the Fried Lab Movie sheet)."
    )
    print()

    patient_id = _prompt_manual_patient_id(
        patient_folder
    )

    movie_start_s = _prompt_float(
        "Movie start relative to neural recording start (seconds)"
    )

    drift_rate = _prompt_float(
        "Drift rate"
    )

    print()
    print(
        "Movie segment is expressed in VIDEO TIME, in seconds."
    )

    segment_start_s = _prompt_float(
        "Movie segment start (video seconds)",
        default=0.0,
    )

    segment_end_s = _prompt_float(
        "Movie segment end (video seconds)"
    )

    if segment_end_s <= segment_start_s:
        raise ValueError(
            "Movie segment end must be greater than movie segment start."
        )

    # The current folder_discovery.py derives duration from
    # vid_segment[0][1], not end-start. Refuse a nonzero-start segment rather
    # than silently passing incorrect timing into the existing pipeline.
    if abs(segment_start_s) > 1e-12:
        raise ValueError(
            "Manual metadata mode currently supports only a movie segment "
            "starting at video time 0. This patient needs special/segmented "
            "alignment handling; no JSON was written."
        )

    fps = _prompt_float(
        "Video FPS",
        default=DEFAULT_MANUAL_FPS,
    )

    if fps <= 0:
        raise ValueError(
            "FPS must be greater than zero."
        )

    output_path = (
        patient_folder
        / f"{patient_id}_manual_movie_start_time.json"
    )

    metadata = {
        "pID": patient_id,

        # Relative timing coordinate used intentionally:
        "rec_t0_unix": 0.0,
        "start_unix": [movie_start_s],

        "gsheet_start": [movie_start_s],
        "start_rel_rec": [movie_start_s],
        "gsheet_drift_rate": [drift_rate],

        "vid_segment": [
            [
                segment_start_s,
                segment_end_s,
            ]
        ],

        "fps": fps,
        "time_units": "seconds",

        "drift_correction_multiplier": [
            1.0 + drift_rate
        ],

        "manual_metadata": True,
        "manual_timing_coordinate_system":
            "relative_seconds_from_neural_recording_start",
        "manual_movie_start_relative_to_recording_s":
            movie_start_s,

        "json_created": (
            datetime.now()
            .astimezone()
            .isoformat(timespec="seconds")
        ),

        "note": (
            "Legacy/manual metadata generated by setup_and_run.py. "
            "rec_t0_unix=0 and start_unix is stored in a relative "
            "coordinate system so start_unix - rec_t0_unix equals "
            "the supplied movie start relative to neural recording start."
        ),

        "note_on_drift": (
            "drift_correction_multiplier = 1 + gsheet_drift_rate."
        ),

        "note_on_segments": (
            "Single-segment manual mode. vid_segment gives start and end "
            "in video time, seconds."
        ),
    }

    print()
    print("-" * 72)
    print("MANUAL METADATA SUMMARY")
    print("-" * 72)
    print(f"Patient ID       : {patient_id}")
    print(
        f"Movie start      : {movie_start_s:.9g} s "
        "after neural recording start"
    )
    print(f"Drift rate       : {drift_rate:.9g}")
    print(
        f"Movie segment    : "
        f"{segment_start_s:.9g} -> {segment_end_s:.9g} s"
    )
    print(f"FPS               : {fps:.9g}")
    print(f"JSON              : {output_path}")
    print()
    print(
        "Downstream timing check:"
    )
    print(
        f"  start_unix - rec_t0_unix = "
        f"{movie_start_s:.9g} - 0 = {movie_start_s:.9g} s"
    )
    print("-" * 72)

    answer = input(
        "Write this JSON and continue? [Y/n]: "
    ).strip().lower()

    if answer not in ("", "y", "yes"):
        raise RuntimeError(
            "Manual metadata entry cancelled by user."
        )

    output_path.write_text(
        json.dumps(
            metadata,
            indent=4,
        )
        + "\n",
        encoding="utf-8",
    )

    print()
    print(
        f"Manual metadata written:\n"
        f"{output_path}"
    )
    print(
        "Continuing with normal pipeline validation..."
    )
    print()

    return output_path


def _ensure_patient_json(
    patient_folder: Path,
) -> Path:
    """
    Ensure the selected patient folder contains exactly one JSON.

    - One JSON: use it unchanged.
    - No JSON: offer interactive manual legacy metadata entry.
    - More than one JSON: stop; the normal pipeline requires exactly one.
    """

    existing = _existing_jsons(
        patient_folder
    )

    if len(existing) == 1:
        return existing[0]

    if len(existing) > 1:
        raise RuntimeError(
            "Expected exactly one JSON in patient folder, but found:\n"
            + "\n".join(
                f"  {path.name}"
                for path in existing
            )
        )

    print()
    print(
        f"No JSON metadata found for patient folder:\n"
        f"{patient_folder}"
    )

    answer = input(
        "Enter legacy/manual timing metadata now? [Y/n]: "
    ).strip().lower()

    if answer not in ("", "y", "yes"):
        raise RuntimeError(
            "No JSON metadata available. Patient skipped."
        )

    return _create_manual_metadata_json(
        patient_folder
    )


def _choose_patient_folders() -> list[Path]:
    """Select one or more patient folders using a simple Tk directory picker."""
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
    """
    Let the user choose the shared output directory.

    This can already contain outputs from previously processed patients.
    New patient outputs will be added alongside them.
    """

    try:
        root = tk.Tk()
        root.withdraw()
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(
            "tkinter is not available, so output folder selection cannot run."
        ) from exc

    try:
        initial_dir = (
            patient_folders[0].resolve().parent
            if patient_folders
            else Path.cwd()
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


def _analysis_override_from_args(raster_window_ms: tuple[int, int] | None) -> dict[str, Any] | None:
    """Build the minimal analysis override dict for the pipeline executor."""
    if raster_window_ms is None:
        return None
    start_ms, end_ms = raster_window_ms
    if start_ms >= end_ms:
        raise ValueError("raster window must be an increasing interval")
    return {"raster_window_ms": [start_ms, end_ms]}


def _movie_bin_size_s_from_config(cfg: Any) -> int:
    """Get the shared movie bin size from the available config object(s)."""
    if hasattr(cfg, "movie_bin_size_s"):
        return int(getattr(cfg, "movie_bin_size_s"))
    fallback = getattr(PIPELINE_ANALYSIS_CONFIG, "movie_bin_size_s", 10)
    return int(fallback)


def _print_tree(plan: dict[str, Any]) -> None:
    print()
    print("=" * 72)
    print("Planned Output")
    print("=" * 72)

    print(f"patient_root: {plan['patient_root']}")

    print()
    print("Folders")
    for item in plan["folders"]:
        print(f"  {item}")

    print()
    print("Canonical files")
    for item in plan["canonical_files"]:
        print(f"  {item}")

    print()
    print("Raster CSVs")
    for item in plan["raster_csvs"]:
        print(f"  {item}")

    print()
    print("Regional raster CSVs")
    for item in plan["raster_region_csvs"]:
        print(f"  {item}")

    print()
    print("Swarm outputs")
    for item in plan["swarm_files"]:
        print(f"  {item}")

    print()
    print("Dashboards")
    for item in plan["dashboards"]:
        print(f"  {item}")

    print()
    print(f"movie_bin_size_s: {plan['bin_size_s']}")
    print("=" * 72)


def _run_one_patient(
    patient_folder: Path,
    output_root: Path,
    analysis_cfg: Any,
    raw_analysis_override: dict[str, Any] | None,
    dry_run: bool,
) -> bool:
    """Validate, preprocess, and launch one patient folder."""
    try:
        print()
        print("=" * 80)
        print(f"Processing {patient_folder.name}")
        print("=" * 80)

        # Normal patients already have one JSON. Legacy patients can create
        # equivalent minimal metadata interactively here, then proceed through
        # the exact same discovery/validation/downstream pipeline.
        _ensure_patient_json(patient_folder)

        contents = discover_patient_folder(patient_folder)
        report = validate_patient_folder(contents)
        print_run_summary(contents, report)

        if not confirm_run(report):
            print(f"Skipping {patient_folder.name}.")
            return False

        run_preprocessing_if_needed(contents)

        # Refresh after preprocessing so the discovered folder state is current.
        contents = discover_patient_folder(patient_folder)
        raw_patient = build_patient_dict(contents)

        movie_bin_size_s = _movie_bin_size_s_from_config(analysis_cfg)
        raster_window = getattr(analysis_cfg, "raster_window_ms", (-3000, 5000))
        print(
            f"Raster window      : {raster_window[0]} to {raster_window[1]} ms"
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

        print()
        print(f"SUCCESS: {patient_folder.name}")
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
        description="Per-patient pipeline launcher. Run refresh_cohort.py separately for cohort outputs."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Only display the planned output tree without running the pipeline.",
    )
    parser.add_argument(
        "--raster-window-ms",
        nargs=2,
        type=int,
        metavar=("START_MS", "END_MS"),
        default=None,
        help=(
            "Optional raster window in milliseconds. Example: "
            "--raster-window-ms -5000 5000"
        ),
    )
    args = parser.parse_args()

    patient_folders = _choose_patient_folders()
    if not patient_folders:
        print("No patient folders selected.")
        return 1

    output_root = _choose_output_root(patient_folders)
    raw_analysis_override = _analysis_override_from_args(args.raster_window_ms)
    analysis_cfg = analysis_dict_to_config(raw_analysis_override)

    raster_window = getattr(analysis_cfg, "raster_window_ms", (-3000, 5000))
    print()
    print("=" * 80)
    print("Launcher Settings")
    print("=" * 80)
    print(f"Selected folders   : {len(patient_folders)}")
    print(f"Output root        : {output_root}")
    print(f"Raster window      : {raster_window[0]} to {raster_window[1]} ms")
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
        )
        if ok:
            n_success += 1
        else:
            n_failed += 1

    print()
    print("=" * 80)
    print("Pipeline Summary")
    print("=" * 80)
    print(f"Patient folders selected : {len(patient_folders)}")
    print(f"Successful               : {n_success}")
    print(f"Failed / skipped         : {n_failed}")
    print(f"Outputs written to       : {output_root}")
    print("=" * 80)

    if n_failed == 0:
        print("ALL PATIENTS COMPLETED SUCCESSFULLY")
        return 0

    print("PIPELINE COMPLETED WITH ERRORS")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())