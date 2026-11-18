from pathlib import Path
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

OUTPUTS_ROOT = (
    PROJECT_ROOT
    / "New Script Output"
)

LOCALIZATIONS_ROOT = (
    PROJECT_ROOT
    / "Patient Data Input"
    / "localizations"
)

COHORT_OUTPUT = (
    PROJECT_ROOT
    / "current_full_cohort"
)


# ============================================================
# PERMANENT / KNOWN EXCLUSIONS
# ============================================================

# _box = duplicate legacy outputs
#
# P574 = currently excluded because its available localization
# workbook does not contain the required BIPOLAR information.

EXCLUSIONS = (
    "_box",
    "P574",
)


def main():

    print("=" * 80)
    print("REFRESHING FULL COHORT")
    print("=" * 80)

    print(f"Patient outputs : {OUTPUTS_ROOT}")
    print(f"Localizations   : {LOCALIZATIONS_ROOT}")
    print(f"Cohort output   : {COHORT_OUTPUT}")
    print(f"Exclusions      : {', '.join(EXCLUSIONS)}")

    print()

    # ========================================================
    # 1. REBUILD AUTHORITATIVE COMBINED TABLE
    # ========================================================

    generate_cross_patient_plots(
        outputs_root=OUTPUTS_ROOT,
        output_dir=COHORT_OUTPUT,
        localizations_root=LOCALIZATIONS_ROOT,
        exclude_substrings=EXCLUSIONS,
    )


    # ========================================================
    # 2. LOAD RESULT
    # ========================================================

    combined_path = (
        COHORT_OUTPUT
        / "combined_neuron_summary.csv"
    )

    combined = pd.read_csv(
        combined_path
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
    print("FINAL COHORT")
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

    print(
        f"Patients: {len(patients)}"
    )

    print(
        f"Neurons : {len(combined)}"
    )

    print()


    # ========================================================
    # 4. MAKE FINAL NON-HPC 3x3
    # ========================================================

    make_figure(
        combined=combined,

        output_path=(
            COHORT_OUTPUT
            / "participant_swarm_nonHPC_MTL_wilcoxon_3x3.png"
        ),

        stats_output_path=(
            COHORT_OUTPUT
            / "participant_swarm_nonHPC_MTL_wilcoxon_3x3_stats.csv"
        ),
    )


    # ========================================================
    # DONE
    # ========================================================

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
        f"{COHORT_OUTPUT / 'participant_swarm_nonHPC_MTL_wilcoxon_3x3.png'}"
    )

    print()

    print(
        "3x3 statistics:\n"
        f"{COHORT_OUTPUT / 'participant_swarm_nonHPC_MTL_wilcoxon_3x3_stats.csv'}"
    )


if __name__ == "__main__":
    main()