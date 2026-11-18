from pathlib import Path
import pandas as pd


# ============================================================
# INPUTS
# ============================================================

OLD_FILE = Path(
    "C:/Users/Uzair/Desktop/CNL/cnl_aatmi_project/"
    "12-oct-bipolar-wilcoxon/combined_neuron_summary.csv"
)

NEW_FILE = Path(
    "C:/Users/Uzair/Desktop/CNL/cnl_aatmi_project/"
    "New Script Output/cross_patient/combined_neuron_summary.csv"
)

OUT_FILE = Path(
    "C:/Users/Uzair/Desktop/CNL/cnl_aatmi_project/"
    "final_old_plus_565_571/combined_neuron_summary.csv"
)


# ============================================================
# LOAD
# ============================================================

old = pd.read_csv(OLD_FILE)
new = pd.read_csv(NEW_FILE)


# Normalize Patient ID just to be safe
def normalize_patient_id(x):
    x = str(x).strip()

    if x.upper().startswith("P"):
        return "P" + x[1:]

    return "P" + x


old["Patient ID"] = old["Patient ID"].map(
    normalize_patient_id
)

new["Patient ID"] = new["Patient ID"].map(
    normalize_patient_id
)


# ============================================================
# TAKE ONLY THE TWO NEW PATIENTS
# ============================================================

wanted_new = {
    "P565",
    "P571",
}

new_two = new[
    new["Patient ID"].isin(wanted_new)
].copy()


# Make sure both were actually found
found = set(
    new_two["Patient ID"].unique()
)

missing = wanted_new - found

if missing:
    raise ValueError(
        "Could not find new patient(s): "
        + ", ".join(sorted(missing))
    )


# ============================================================
# MAKE SURE THEY ARE NOT ALREADY IN OLD DATA
# ============================================================

old_patients = set(
    old["Patient ID"].unique()
)

overlap = (
    wanted_new
    & old_patients
)

if overlap:
    raise ValueError(
        "These new patients are already present in the "
        "old combined file: "
        + ", ".join(sorted(overlap))
    )


# ============================================================
# APPEND
# ============================================================

combined = pd.concat(
    [
        old,
        new_two,
    ],
    ignore_index=True,
    sort=False,
)


# ============================================================
# QC
# ============================================================

print("\nOLD COHORT:")
print(
    sorted(
        old["Patient ID"].unique()
    )
)
print(
    f"{old['Patient ID'].nunique()} patients, "
    f"{len(old)} neurons"
)


print("\nNEW PATIENTS BEING ADDED:")

for patient in sorted(wanted_new):

    n = (
        new_two["Patient ID"]
        == patient
    ).sum()

    print(
        f"{patient}: {n} neurons"
    )


print("\nFINAL COHORT:")
print(
    sorted(
        combined["Patient ID"].unique()
    )
)

print(
    f"{combined['Patient ID'].nunique()} patients, "
    f"{len(combined)} neurons"
)


# ============================================================
# SAVE
# ============================================================

OUT_FILE.parent.mkdir(
    parents=True,
    exist_ok=True,
)

combined.to_csv(
    OUT_FILE,
    index=False,
)

print(
    f"\nSaved:\n{OUT_FILE}"
)