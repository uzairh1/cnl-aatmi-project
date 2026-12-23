from pathlib import Path
import shutil

import pandas as pd

from plotting.cross_patient_bipolar_signed_z import (
    generate_cross_patient_plots,
)

from plotting.participant_swarm_nonHPC_MTL_wilcoxon_3x3 import (
    make_figure,
)


# ============================================================
# PERMANENT PROJECT LOCATIONS
# ============================================================

PROJECT_ROOT = Path(
    "C:/Users/Uzair/Desktop/CNL/cnl_aatmi_project"
)

# Individual patient pipeline outputs live here.
OUTPUTS_ROOT = (
    PROJECT_ROOT
    / "New Script Output"
)

# Source localization workbooks with authoritative BIPOLAR
# assignments live here.
LOCALIZATIONS_ROOT = (
    PROJECT_ROOT
    / "Patient Data Input"
    / "localizations"
)

# This is the single authoritative cross-patient output folder.
COHORT_OUTPUT = (
    OUTPUTS_ROOT
    / "cross_patient"
)

# Build into a temporary folder first. The current authoritative
# cohort is replaced only after the entire refresh succeeds.
STAGING_OUTPUT = (
    OUTPUTS_ROOT
    / "_cross_patient_refresh_tmp"
)

# Temporary backup used only during the final folder swap.
BACKUP_OUTPUT = (
    OUTPUTS_ROOT
    / "_cross_patient_previous_backup"
)


# ============================================================
# PERMANENT / KNOWN EXCLUSIONS
# ============================================================

# P574 is intentionally excluded completely from this cohort.
#
# IMPORTANT:
# _box is NOT an exclusion. The cross-patient discovery code now
# uses the following rule for each patient:
#   - non-Box + Box available -> use non-Box
#   - non-Box only            -> use non-Box
#   - Box only                -> use Box
#   - never include both

EXCLUSIONS = (
    "P574",
)


# ============================================================
# HELPERS
# ============================================================

def _remove_tree(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def _recover_interrupted_swap() -> None:
    """Recover safely if a previous run stopped during the final folder swap."""

    if BACKUP_OUTPUT.exists() and not COHORT_OUTPUT.exists():
        print(
            "Recovering previous authoritative cohort from interrupted refresh:\n"
            f"{BACKUP_OUTPUT}"
        )
        BACKUP_OUTPUT.rename(COHORT_OUTPUT)

    elif BACKUP_OUTPUT.exists() and COHORT_OUTPUT.exists():
        # The authoritative folder is present, so this is only a stale backup.
        _remove_tree(BACKUP_OUTPUT)


def _prepare_staging_folder() -> None:
    """Create a clean staging folder while preserving historical patient colors."""

    _remove_tree(STAGING_OUTPUT)
    STAGING_OUTPUT.mkdir(parents=True, exist_ok=True)

    old_color_key = (
        COHORT_OUTPUT
        / "patient_color_key.csv"
    )

    staged_color_key = (
        STAGING_OUTPUT
        / "patient_color_key.csv"
    )

    if old_color_key.exists():
        shutil.copy2(
            old_color_key,
            staged_color_key,
        )
        print(
            "Preserved existing patient color assignments from:\n"
            f"{old_color_key}"
        )
    else:
        print(
            "No existing patient_color_key.csv found. "
            "A new persistent color key will be created."
        )


def _install_staged_cohort() -> None:
    """Replace cross_patient only after the staged refresh is fully successful."""

    _remove_tree(BACKUP_OUTPUT)

    if COHORT_OUTPUT.exists():
        COHORT_OUTPUT.rename(BACKUP_OUTPUT)

    try:
        STAGING_OUTPUT.rename(COHORT_OUTPUT)

    except Exception:
        # Restore the previous known-good cohort if the final swap fails.
        if not COHORT_OUTPUT.exists() and BACKUP_OUTPUT.exists():
            BACKUP_OUTPUT.rename(COHORT_OUTPUT)
        raise

    _remove_tree(BACKUP_OUTPUT)


# ============================================================
# MAIN
# ============================================================

def main():

    print("=" * 80)
    print("REFRESHING FULL COHORT")
    print("=" * 80)

    print(f"Patient outputs : {OUTPUTS_ROOT}")
    print(f"Localizations   : {LOCALIZATIONS_ROOT}")
    print(f"Cohort output   : {COHORT_OUTPUT}")
    print(f"Exclusions      : {', '.join(EXCLUSIONS)}")
    print()

    _recover_interrupted_swap()
    _prepare_staging_folder()

    # ========================================================
    # 1. REBUILD CROSS-PATIENT OUTPUTS IN STAGING
    # ========================================================

    # If anything below fails, the existing COHORT_OUTPUT is left untouched.
    generate_cross_patient_plots(
        outputs_root=OUTPUTS_ROOT,
        output_dir=STAGING_OUTPUT,
        localizations_root=LOCALIZATIONS_ROOT,
        exclude_substrings=EXCLUSIONS,
    )


    # ========================================================
    # 2. LOAD STAGED AUTHORITATIVE COMBINED TABLE
    # ========================================================

    staged_combined_path = (
        STAGING_OUTPUT
        / "combined_neuron_summary.csv"
    )

    combined = pd.read_csv(
        staged_combined_path
    )


    # ========================================================
    # 3. COHORT QC
    # ========================================================

    patients = sorted(
        combined[
            "Patient ID"
        ]
        .astype(str)
        .unique()
    )

    print()
    print("=" * 80)
    print("FINAL COHORT QC")
    print("=" * 80)

    for patient in patients:

        n = int(
            (
                combined["Patient ID"]
                .astype(str)
                == patient
            ).sum()
        )

        print(
            f"{patient}: {n} neurons"
        )

    print("-" * 80)
    print(f"Patients: {len(patients)}")
    print(f"Neurons : {len(combined)}")
    print()


    # ========================================================
    # 4. MAKE FINAL NON-HPC MTL 3x3 IN STAGING
    # ========================================================

    make_figure(
        combined=combined,

        output_path=(
            STAGING_OUTPUT
            / "participant_swarm_nonHPC_MTL_wilcoxon_3x3.png"
        ),

        stats_output_path=(
            STAGING_OUTPUT
            / "participant_swarm_nonHPC_MTL_wilcoxon_3x3_stats.csv"
        ),
    )


    # ========================================================
    # 5. INSTALL THE NEW COHORT ONLY AFTER EVERYTHING SUCCEEDS
    # ========================================================

    _install_staged_cohort()


    # ========================================================
    # DONE
    # ========================================================

    combined_path = (
        COHORT_OUTPUT
        / "combined_neuron_summary.csv"
    )

    figure_path = (
        COHORT_OUTPUT
        / "participant_swarm_nonHPC_MTL_wilcoxon_3x3.png"
    )

    stats_path = (
        COHORT_OUTPUT
        / "participant_swarm_nonHPC_MTL_wilcoxon_3x3_stats.csv"
    )

    color_key_path = (
        COHORT_OUTPUT
        / "patient_color_key.csv"
    )

    print()
    print("=" * 80)
    print("COHORT REFRESH COMPLETE")
    print("=" * 80)

    print(
        f"Combined table:\n{combined_path}"
    )

    print()

    print(
        "3x3 figure:\n"
        f"{figure_path}"
    )

    print()

    print(
        "3x3 statistics:\n"
        f"{stats_path}"
    )

    print()

    print(
        "Persistent patient colors:\n"
        f"{color_key_path}"
    )


if __name__ == "__main__":
    main()