"""Synthea synthetic patient generation.

Downloads the official synthea-with-dependencies.jar from GitHub releases
and runs it with CSV export enabled. All data is synthetic: no PHI, no HIPAA
scope, safe for a public portfolio project.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from pophealth.config import PROJECT_ROOT

SYNTHEA_JAR_URL = (
    "https://github.com/synthetichealth/synthea/releases/latest/download/"
    "synthea-with-dependencies.jar"
)
JAR_PATH = PROJECT_ROOT / "data" / "synthea-with-dependencies.jar"
OUTPUT_DIR = PROJECT_ROOT / "data" / "synthea"


def ensure_jar(jar_path: Path = JAR_PATH) -> Path:
    if jar_path.exists():
        return jar_path
    jar_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["curl", "-L", "--fail", "-o", str(jar_path), SYNTHEA_JAR_URL],
        check=True,
    )
    return jar_path


def generate(
    population: int = 1000,
    state: str = "Massachusetts",
    seed: int = 4242,
    output_dir: Path = OUTPUT_DIR,
) -> Path:
    """Run Synthea; returns the directory containing csv/ output."""
    jar = ensure_jar()
    output_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        "java",
        "-jar",
        str(jar),
        "-p",
        str(population),
        "-s",
        str(seed),
        "--exporter.csv.export=true",
        "--exporter.fhir.export=false",
        "--exporter.hospital.fhir.export=false",
        "--exporter.practitioner.fhir.export=false",
        f"--exporter.baseDirectory={output_dir}",
        state,
    ]
    subprocess.run(cmd, check=True)
    csv_dir = output_dir / "csv"
    if not csv_dir.exists():
        raise FileNotFoundError(f"Synthea finished but {csv_dir} is missing")
    return csv_dir
