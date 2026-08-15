"""Build a schema description for the LLM by introspecting the live database.

Introspection instead of a hardcoded schema doc means the card never drifts
from reality when Synthea versions change column sets.
"""

from __future__ import annotations

from pophealth.db.connect import Backend

TABLE_HINTS = {
    "patients": "One row per patient. Join key: Id.",
    "encounters": "Clinical visits. PATIENT references patients.Id. Has START/STOP timestamps, "
    "ENCOUNTERCLASS (ambulatory, emergency, inpatient, wellness, urgentcare), and costs.",
    "conditions": "Diagnoses with SNOMED CODE and DESCRIPTION. PATIENT and ENCOUNTER foreign keys. "
    "START/STOP dates; STOP is empty for active conditions. DESCRIPTION values carry a SNOMED "
    "semantic tag suffix, e.g. 'Diabetes mellitus type 2 (disorder)', 'Stress (finding)': "
    "match names with ILIKE '%...%', not equality.",
    "medications": "Prescriptions with RxNorm CODE and DESCRIPTION, START/STOP, "
    "PATIENT/ENCOUNTER foreign keys, DISPENSES and cost columns.",
    "observations": "Vitals and lab results. LOINC CODE, DESCRIPTION, VALUE, UNITS. "
    "VALUE is text; cast for math.",
    "procedures": "Procedures with SNOMED CODE, DESCRIPTION, and costs.",
    "immunizations": "Vaccines administered (CVX CODE).",
    "allergies": "Allergy records with onset START.",
    "providers": "Clinicians. ORGANIZATION foreign key, SPECIALITY.",
    "organizations": "Facilities with address and utilization.",
    "payers": "Insurance payers with coverage amounts.",
}


def allowed_tables(backend: Backend) -> set[str]:
    """Tables the agent may see and query: present in the DB AND on the allowlist."""
    from pophealth.pipeline.load import TABLES

    allow = {t.lower() for t in TABLES}
    return {t for t in backend.list_tables() if t.lower() in allow}


def build_schema_card(backend: Backend) -> str:
    lines: list[str] = [f"SQL dialect: {backend.dialect}", "", "Tables:"]
    for table in sorted(allowed_tables(backend)):
        cols = backend.describe_table(table)
        col_desc = ", ".join(f"{name} {dtype}" for name, dtype in cols)
        hint = TABLE_HINTS.get(table.lower(), "")
        lines.append(f"- {table}: {col_desc}")
        if hint:
            lines.append(f"  Notes: {hint}")
    lines.append("")
    lines.append(
        "Join convention: child tables reference patients via PATIENT column "
        "(patients primary key is Id) and encounters via ENCOUNTER column."
    )
    return "\n".join(lines)
