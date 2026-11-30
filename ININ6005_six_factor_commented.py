#!/usr/bin/env python3
"""
ININ 6005 — SIX-FACTOR LZMA2 EXPERIMENT (COMMENTED EDITION)
==========================================================

PURPOSE
-------
Study how six factors affect ONE response:

    Y = total elapsed wall-clock time (seconds) to compress three files.

INDEPENDENT FACTORS                         LOW (-1)        HIGH (+1)
---------------------------------------------------------------------
A. Compression preset                       1               9
B. Requested 7-Zip threads                  1               4
C. Shannon byte entropy                     ~4 bits/byte    ~8 bits/byte
D. Concurrent compression jobs              1               3
E. Size of EACH input file                  e.g. 16 MiB     e.g. 64 MiB
F. File structure                           independent     repeated 1-MiB blocks

The E levels are configurable. 16/64 MiB are EXAMPLES, not approved final
levels. F is a NEW proposed factor: repetition at the level of 1-MiB blocks.
F changes how easy LZMA2 finds repeated sequences without deliberately
changing the single-byte Shannon entropy (factor C).

DESIGNS
-------
--design full  : 2^6 = 64 treatments / round (FULL factorial)
--design half  : 2^(6-1) = 32 treatments / round (HALF fraction)
                 Generator F = A*B*C*D*E (product of coded +/-1 levels).
                 Defining relation I = ABCDEF, resolution VI.

Pilot: 1 round. Final: 3 independently randomized rounds.
Machine IDs M1..M4 identify BLOCKS, not factor levels.
Three files compressed per treatment -> ONE measurement, not 3 replicates.

CROSS-MACHINE DATA INTEGRITY
----------------------------
* Input files are generated deterministically from SHAKE256 labels.
* Each dataset has a manifest containing SHA-256 hashes, sizes, entropy.
* For FINAL, distribute an external reference_manifest.json containing
  the authoritative SHA-256 values for all 24 files.
* A teammate's runner checks each actual file against those reference hashes
  BEFORE recording any final measurements.

IMPORTANT LIMITATIONS
---------------------
* This is a NEW SIX-FACTOR experiment; it is NOT the same as the approved
  four-factor proposal. Consult your group/professor before final collection.
* Repeated blocks change higher-order structure/compressibility. Shannon's
  byte entropy measures only byte frequencies, not sequence predictability.
* The 7-Zip -mmt switch REQUESTS a thread count; verify actual use in a pilot.
* Hardware, CPU, OS, caching, thermal state and compressor implementation
  still influence time. Record and control conditions as much as possible.
* Never run two copies of the program into the same results CSV.

REQUIREMENTS
------------
Python 3.9+, 7-Zip supporting LZMA2, optional Tkinter GUI.
No third-party Python libraries.

EXAMPLE WORKFLOW (Ubuntu/Gentoo/macOS/Windows Python)
-----------------------------------------------------
# Quick complete pilot with small files (F requires >=2 MiB):
python ININ6005_six_factor_commented.py --cli --machine TEST \
    --phase pilot --design half --sizes 2 4

# On the organizer's machine, choose agreed final sizes and create reference:
python ININ6005_six_factor_commented.py --cli --prepare-only \
    --sizes 16 64 --export-reference reference_manifest.json

# Send BOTH this .py and reference_manifest.json to each team member.
# The reference is detected automatically when placed beside this script.
# After the team approves the 6-factor design and final file sizes:
python ININ6005_six_factor_commented.py --cli --machine M1 \
    --phase final --design full --sizes 16 64

# To launch the graphical interface:
python ININ6005_six_factor_commented.py
"""

from __future__ import annotations  # Keep type hints usable with Python 3.9.

# =============================================================================
# 1. IMPORTS — all from the Python standard library
# =============================================================================

import argparse
import csv
import hashlib
import itertools
import json
import math
import os
import platform
import random
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


# =============================================================================
# 2. CONSTANTS — change these ONLY before creating official datasets
# =============================================================================

# Store datasets and result files beside this script, regardless of where
# Python was started from.
ROOT = Path(__file__).resolve().parent

ONE_MIB = 1024 * 1024       # 1 mebibyte = 1,048,576 bytes.
CHUNK_BYTES = ONE_MIB       # Generate and measure files one MiB at a time.
GENERATOR_VERSION = "ININ6005-6F-v1-shake256-1MiB"
REFERENCE_FILENAME = "reference_manifest.json"

# For C=low, convert any byte 0..255 into a byte 0..15.
# If all 16 values are equally likely, H = log2(16) = 4 bits/byte.
LOW_ENTROPY_TRANSLATION = bytes(value % 16 for value in range(256))

MACHINES = ("M1", "M2", "M3", "M4", "TEST")
ENTROPY_LEVELS = ("low", "high")
STRUCTURE_LEVELS = ("independent", "repeated")
FACTOR_NAMES = "ABCDEF"

CSV_COLUMNS = [
    "machine", "design", "phase", "round", "order",
    "A", "B", "C", "D", "E", "F",
    "compression", "threads", "entropy", "processes", "file_mib", "structure",
    "seconds", "dataset_id", "reference_id", "generator_version",
    "os", "cpu", "compressor_version",
]


# =============================================================================
# 3. SMALL UTILITIES — consistent SHA-256 / JSON representations
# =============================================================================


def canonical_json(value: dict) -> str:
    """Use deterministic key ordering and compact separators for stable IDs."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def sha256_of_json(value: dict) -> str:
    """Create an identifier for a dataset or reference manifest."""
    data = canonical_json(value).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def dataset_key(mib: int, entropy: str, structure: str) -> str:
    """Uniquely name one size × entropy × structure combination."""
    return f"{mib}MiB/{entropy}/{structure}"


def dataset_directory(mib: int, entropy: str, structure: str) -> Path:
    """Each dataset contains exactly three input files and one manifest."""
    return ROOT / "datasets" / GENERATOR_VERSION / f"{mib}MiB" / entropy / structure


def validate_sizes(sizes: tuple[int, int]) -> None:
    """Protect against sizes that make F meaningless or are unreasonable."""
    low_mib, high_mib = sizes
    if low_mib < 2 or high_mib <= low_mib:
        raise ValueError("Use two increasing sizes, with low >= 2 MiB (e.g. 2 4).")
    if high_mib > 4096:
        raise ValueError("Maximum supported file size is 4096 MiB.")


# =============================================================================
# 4. MEASURE A FILE: SHA-256, SIZE, SHANNON ENTROPY
# =============================================================================


def digest(file_path: Path) -> dict:
    """
    Read a file in chunks and measure:
      * SHA-256: determines whether the file contents are identical.
      * bytes: actual file size.
      * entropy: empirical Shannon entropy in BITS PER BYTE.

    Shannon's equation:
        H(X) = - SUM over byte values i of [ p(i) * log2(p(i)) ]

    p(i) = occurrences of byte value i / total bytes in file.

    This does NOT measure the redundancy of multi-byte patterns. Two files
    with equal H(X) can have vastly different LZMA2 compression times.
    """
    sha256 = hashlib.sha256()
    byte_frequencies = Counter()
    total_bytes = 0

    with file_path.open("rb") as input_file:   # rb = read binary.
        while True:
            chunk = input_file.read(CHUNK_BYTES)
            if not chunk:                      # End of file.
                break

            sha256.update(chunk)              # Update hash without storing file.
            byte_frequencies.update(chunk)    # Count bytes 0..255.
            total_bytes += len(chunk)

    if total_bytes == 0:
        raise ValueError(f"Empty experimental input: {file_path}")

    entropy = 0.0
    for occurrences in byte_frequencies.values():
        probability = occurrences / total_bytes
        entropy -= probability * math.log2(probability)

    return {
        "sha256": sha256.hexdigest(),
        "bytes": total_bytes,
        "entropy": entropy,
    }


# =============================================================================
# 5. GENERATE FILE CONTENT — HOW C AND F WORK
# =============================================================================


def generate_one_file(destination: Path, mib: int, entropy: str,
                      structure: str, file_index: int) -> None:
    """Generate ONE deterministic binary file.

    C (byte entropy):
        high -> SHAKE256 output has values 0..255 (~8 bits/byte).
        low  -> translate values to 0..15 (~4 bits/byte).

    F (repetition structure):
        independent -> every 1 MiB block gets a distinct SHAKE256 label.
        repeated    -> all 1 MiB blocks reuse the FIRST block's label.

    This means F changes multi-byte repetitions while keeping approximately
    the same single-byte frequencies C. The first block is intentionally
    identical in both F conditions for the same entropy and file index.

    The label deliberately excludes CPU, OS, machine ID, date and E size.
    Therefore all systems generate the same bytes for the same settings.
    """
    remaining_bytes = mib * ONE_MIB
    block_number = 0

    # Write a temporary .part file first, so interruption never silently
    # presents a partially generated file as a complete .bin file.
    temporary_path = destination.with_suffix(".part")
    try:
        with temporary_path.open("wb") as output_file:
            while remaining_bytes:
                write_length = min(remaining_bytes, CHUNK_BYTES)

                # For repeated data, every block uses seed block 0.
                # For independent data, each block uses its own index.
                source_block = 0 if structure == "repeated" else block_number

                seed_label = (
                    f"{GENERATOR_VERSION}:{entropy}:file{file_index}:"
                    f"block{source_block}"
                )

                # SHAKE256 is deterministic (NOT random based on OS entropy).
                # digest(n) returns n bytes for the fixed seed_label.
                block = hashlib.shake_256(
                    seed_label.encode("utf-8")
                ).digest(write_length)

                if entropy == "low":
                    block = block.translate(LOW_ENTROPY_TRANSLATION)

                output_file.write(block)
                remaining_bytes -= write_length
                block_number += 1

        # Atomically rename completed data to the final filename.
        temporary_path.replace(destination)
    finally:
        temporary_path.unlink(missing_ok=True)


# =============================================================================
# 6. DATASET CREATION / LOCAL VERIFICATION
# =============================================================================


def expected_filenames() -> list[str]:
    """Each treatment always compresses files 1, 2, and 3."""
    return [f"input_{index}.bin" for index in (1, 2, 3)]


def verify_dataset(directory: Path, mib: int, entropy: str,
                   structure: str) -> dict:
    """Verify actual files against the local dataset manifest.

    A local manifest catches corruption and accidental changes, but it is
    not an independent cross-machine reference; section 8 adds that check.
    """
    manifest = json.loads((directory / "manifest.json").read_text("utf-8"))

    expected_settings = {
        "generator_version": GENERATOR_VERSION,
        "file_mib": mib,
        "entropy": entropy,
        "structure": structure,
    }
    for setting, expected_value in expected_settings.items():
        if manifest.get(setting) != expected_value:
            raise ValueError(f"Wrong manifest setting: {setting} in {directory}")

    if sorted(manifest.get("files", {})) != expected_filenames():
        raise ValueError(f"Dataset must contain exactly three named inputs: {directory}")

    target_entropy = 4.0 if entropy == "low" else 8.0
    for filename in expected_filenames():
        path = directory / filename
        measured = digest(path)
        recorded = manifest["files"][filename]

        if measured["sha256"] != recorded["sha256"]:
            raise ValueError(f"SHA-256 mismatch for {path}")
        if measured["bytes"] != mib * ONE_MIB:
            raise ValueError(f"Wrong file size for {path}")
        if abs(measured["entropy"] - target_entropy) > 0.02:
            raise ValueError(f"Unexpected Shannon entropy for {path}")

    # Dataset ID uses hashes and experiment settings, NOT floating-point
    # entropy estimates, which might differ minutely across environments.
    identity = {
        **expected_settings,
        "sha256": {
            filename: manifest["files"][filename]["sha256"]
            for filename in expected_filenames()
        },
    }
    return {"id": sha256_of_json(identity), "identity": identity, "directory": directory}


def prepare_dataset(mib: int, entropy: str, structure: str) -> dict:
    """Generate one set of three files if absent, otherwise validate it."""
    directory = dataset_directory(mib, entropy, structure)
    directory.mkdir(parents=True, exist_ok=True)
    manifest_path = directory / "manifest.json"

    if not manifest_path.exists():
        # Avoid overwriting a damaged/partial earlier dataset silently.
        if any(directory.iterdir()):
            raise ValueError(
                f"Unfinished dataset at {directory}. Inspect and remove it "
                "manually if this is an abandoned test."
            )

        measured_files = {}
        for index, filename in enumerate(expected_filenames(), start=1):
            destination = directory / filename
            generate_one_file(destination, mib, entropy, structure, index)
            measured_files[filename] = digest(destination)

        manifest = {
            "generator_version": GENERATOR_VERSION,
            "file_mib": mib,
            "entropy": entropy,
            "structure": structure,
            "files": measured_files,
        }
        temporary_manifest = directory / "manifest.json.part"
        temporary_manifest.write_text(json.dumps(manifest, indent=2), "utf-8")
        temporary_manifest.replace(manifest_path)

    return verify_dataset(directory, mib, entropy, structure)


def prepare_all_datasets(sizes: tuple[int, int], log=print) -> dict:
    """Prepare 2 sizes × 2 entropies × 2 structures = EIGHT datasets.

    Each dataset has three files, so the full collection contains 24 files.
    These are SHARED across factorial treatments and rounds, not regenerated
    separately for every compression run.
    """
    datasets = {}
    for mib, entropy, structure in itertools.product(
        sizes, ENTROPY_LEVELS, STRUCTURE_LEVELS
    ):
        key = dataset_key(mib, entropy, structure)
        log(f"Preparing/verifying {key} ...")
        datasets[key] = prepare_dataset(mib, entropy, structure)
    return datasets


# =============================================================================
# 7. CREATE AN AUTHORITATIVE REFERENCE MANIFEST FOR TEAMMATES
# =============================================================================


def create_reference(sizes: tuple[int, int], datasets: dict) -> dict:
    """Build a portable reference using only exact SHA-256 hashes.

    The organizer generates this ONCE for the agreed file sizes, sends it
    with the script, and teammates verify their own local datasets against it.
    """
    return {
        "generator_version": GENERATOR_VERSION,
        "sizes_mib": list(sizes),
        "datasets": {
            key: info["identity"]["sha256"]
            for key, info in sorted(datasets.items())
        },
    }


def export_reference(path: Path, reference: dict) -> None:
    """Never overwrite a conflicting reference file silently."""
    if path.exists():
        old = json.loads(path.read_text("utf-8"))
        if old != reference:
            raise ValueError(f"Existing reference differs: {path}")
        print(f"Existing reference already matches: {path}")
        return
    path.write_text(json.dumps(reference, indent=2, sort_keys=True) + "\n", "utf-8")
    print(f"Created reference manifest: {path}")


def load_and_verify_reference(path: Path, sizes: tuple[int, int],
                              datasets: dict) -> str:
    """Compare each local file against the organizer's published SHA-256.

    This is DIFFERENT from comparing files against their own local manifest.
    A mismatch blocks a final run instead of contaminating its measurements.
    """
    reference = json.loads(path.read_text("utf-8"))
    if reference.get("generator_version") != GENERATOR_VERSION:
        raise ValueError("Reference uses the wrong file generator version")
    if reference.get("sizes_mib") != list(sizes):
        raise ValueError("Reference file sizes do not match requested E levels")
    if set(reference.get("datasets", {})) != set(datasets):
        raise ValueError("Reference does not contain the expected eight datasets")

    for key, info in datasets.items():
        actual_hashes = info["identity"]["sha256"]
        expected_hashes = reference["datasets"][key]
        if actual_hashes != expected_hashes:
            raise ValueError(f"Reference SHA-256 mismatch: {key}")

    return sha256_of_json(reference)


# =============================================================================
# 8. LOCATE 7-ZIP — ensure LZMA2 support, record version
# =============================================================================


def find_7zip(user_path: str | None = None) -> tuple[str, str]:
    """Return executable path and its version banner; fail if no LZMA2.

    '7z' and '7zz' are not necessarily identical across computers. We store
    the actual version banner in results for cross-machine comparison.
    """
    candidates = [user_path] if user_path else [
        "7zz", "7z", "7za",
        r"C:\Program Files\7-Zip\7z.exe",  # Typical Windows installation.
        "/opt/homebrew/bin/7zz",              # Typical Apple Silicon path.
        "/usr/local/bin/7zz",
    ]

    for candidate in candidates:
        found = shutil.which(candidate)
        if found is None and Path(candidate).is_file():
            found = candidate
        if found is None:
            continue

        result = subprocess.run(
            [found, "i"], capture_output=True, text=True, errors="replace"
        )
        if result.returncode != 0 or "LZMA2" not in result.stdout:
            continue

        banner = next(
            (line.strip() for line in result.stdout.splitlines()
             if "7-Zip" in line or "7z " in line),
            "unknown version",
        )
        return str(Path(found).resolve()), banner

    raise RuntimeError("7-Zip with LZMA2 not found. Install 7-Zip or pass --exe.")


# =============================================================================
# 9. BUILD THE DOE — FULL 64-RUN AND HALF 32-RUN DESIGNS
# =============================================================================


def treatments(design: str) -> list[tuple[int, ...]]:
    """Return coded factor settings, where -1 means low and +1 high.

    Full design:  64 = 2^6 independent combinations of A B C D E F.

    Half design:  32 = 2^5 independent A B C D E combinations.
                  Set F = A*B*C*D*E.

                  Example: A=-1, B=-1, C=+1, D=+1, E=+1
                           F=(-1)*(-1)*(+1)*(+1)*(+1) = +1

    Defining relation: I = ABCDEF -> resolution VI.
    No two main effects or two-factor interactions are aliased with each other
    in this half-fraction, although higher-order aliasing still exists.
    """
    if design == "full":
        return list(itertools.product((-1, +1), repeat=6))

    if design == "half":
        rows = []
        for first_five in itertools.product((-1, +1), repeat=5):
            F = math.prod(first_five)
            rows.append((*first_five, F))
        return rows

    raise ValueError("Design must be 'full' or 'half'")


def randomized_schedule(machine: str, design: str, rounds: int) -> list:
    """Randomize the SAME treatment combinations separately in each round.

    A reproducible machine- and round-specific seed ensures a resumed run
    has the same order it had when it started; no measurements are reshuffled.
    """
    complete_schedule = []
    for round_number in range(1, rounds + 1):
        round_treatments = treatments(design).copy()
        seed = f"{GENERATOR_VERSION}:{design}:{machine}:{round_number}"
        random.Random(seed).shuffle(round_treatments)

        for order, levels in enumerate(round_treatments, start=1):
            complete_schedule.append((round_number, order, levels))

    return complete_schedule


# =============================================================================
# 10. TRANSLATE CODED LEVELS INTO PHYSICAL EXPERIMENT SETTINGS
# =============================================================================


def physical_settings(levels: tuple[int, ...],
                      sizes: tuple[int, int]) -> dict:
    """Map factorial +/-1 levels to the settings passed into 7-Zip.

    This is the ONLY place factor-to-real-world mappings are defined, so
    students can inspect what every coded variable actually controls.
    """
    A, B, C, D, E, F = levels

    return {
        "compression": 1 if A == -1 else 9,
        "threads": 1 if B == -1 else 4,
        "entropy": "low" if C == -1 else "high",
        "processes": 1 if D == -1 else 3,
        "file_mib": sizes[0] if E == -1 else sizes[1],
        "structure": "independent" if F == -1 else "repeated",
    }


# =============================================================================
# 11. RUN ONE TREATMENT — THREE FILES, ONE RESPONSE (SECONDS)
# =============================================================================


def compress_treatment(exe: str, dataset_dir: Path,
                       settings: dict) -> float:
    """Run all three input files and return total elapsed wall-clock seconds.

    D=-1: launch each 7-Zip process AFTER the previous one completes.
    D=+1: launch three independent 7-Zip processes at about the same time.

    Stopwatch begins immediately BEFORE launching the first compression job
    and stops when ALL three jobs are finished. Therefore Y is one time
    measurement per treatment, not three separate response observations.

    Included: 7-Zip process creation, compression, archive writing, and
              Python dispatch overhead.
    Excluded: input generation/verification, deletion of temporary archives.
    """
    compression_level = settings["compression"]
    requested_threads = settings["threads"]
    concurrent_jobs = settings["processes"]

    # Each temporary output archive is unique. Archives are removed after
    # this treatment, so a later treatment starts with clean output paths.
    with tempfile.TemporaryDirectory(prefix="archives-", dir=dataset_dir) as tmp:
        output_dir = Path(tmp)

        def compress_one(index: int) -> None:
            source = dataset_dir / f"input_{index}.bin"
            archive = output_dir / f"archive_{index}.7z"

            command = [
                exe,
                "a",                    # Add/compress file into an archive.
                "-t7z",                  # Use .7z container format.
                "-m0=LZMA2",             # Explicitly select LZMA2.
                f"-mx={compression_level}",   # A: preset 1 or 9.
                f"-mmt={requested_threads}",  # B: requested threads 1 or 4.
                "-ms=off",               # Disable solid archiving.
                "-y",                    # Do not pause for confirmation.
                str(archive),
                str(source),
            ]

            completed = subprocess.run(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )

            if completed.returncode != 0 or not archive.is_file():
                error = completed.stderr.decode(errors="replace")
                raise RuntimeError(
                    f"7-Zip failed on file {index} with code "
                    f"{completed.returncode}: {error}"
                )

        # perf_counter is a monotonic high-resolution clock: appropriate for
        # measuring elapsed durations, unlike wall clock date/time.
        started = time.perf_counter()

        if concurrent_jobs == 1:
            for file_index in (1, 2, 3):
                compress_one(file_index)
        else:
            # Threads here CONTROL three independent 7-Zip processes.
            # They are NOT the same as factor B (7-Zip's internal threads).
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(compress_one, (1, 2, 3)))

        elapsed = time.perf_counter() - started

    return elapsed


# =============================================================================
# 12. RUN / RESUME A PILOT OR FINAL EXPERIMENT
# =============================================================================


def run_experiment(machine: str, sizes: tuple[int, int], design: str,
                   phase: str, exe_path: str | None = None,
                   reference_path: Path | None = None, log=print) -> Path:
    """Coordinate verification, randomization, execution, CSV, and resuming.

    For each machine:
       full+pilot  = 64 observations; full+final  = 64*3 = 192.
       half+pilot  = 32 observations; half+final  = 32*3 = 96.

    Every completed treatment is flushed to CSV immediately. A later run
    validates and skips completed observations, but never mixes results from
    different factor levels, reference files, generators or compressors.
    """
    if machine not in MACHINES:
        raise ValueError(f"Unknown machine ID: {machine}")
    validate_sizes(sizes)
    if phase not in ("pilot", "final"):
        raise ValueError("Phase must be 'pilot' or 'final'")
    if design not in ("full", "half"):
        raise ValueError("Design must be 'full' or 'half'")

    # A reference is REQUIRED for the official phase. If distributed beside
    # this script, the teammate doesn't need to select it manually.
    if reference_path is None:
        default_reference = ROOT / REFERENCE_FILENAME
        if default_reference.exists():
            reference_path = default_reference
    if phase == "final" and reference_path is None:
        raise ValueError(
            "Final runs require reference_manifest.json from the organizer "
            "beside this script (or --reference PATH)."
        )

    exe, version = find_7zip(exe_path)
    log(f"7-Zip: {version}")
    log("Preparing/verifying all 24 input files...")
    datasets = prepare_all_datasets(sizes, log=log)

    # Compare to the independently distributed reference if supplied.
    reference_id = "NONE-PILOT"
    if reference_path is not None:
        reference_id = load_and_verify_reference(reference_path, sizes, datasets)
        log(f"Reference SHA-256 verified: {reference_id}")

    rounds = 1 if phase == "pilot" else 3
    plan = randomized_schedule(machine, design, rounds)
    expected_by_position = {
        (round_number, order): levels
        for round_number, order, levels in plan
    }

    filename = f"{machine}_{design}_{phase}_{sizes[0]}-{sizes[1]}MiB.csv"
    result_path = ROOT / "results" / filename
    result_path.parent.mkdir(parents=True, exist_ok=True)

    # We lock BEFORE opening/writing the CSV. It rejects concurrent copies
    # writing to the same results file. An abrupt power-off may leave a stale
    # lock; verify no runner is active before removing a stale lock manually.
    lock_path = result_path.with_suffix(".lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.close(lock_fd)

    try:
        completed_positions = set()

        if result_path.exists():
            with result_path.open("r", newline="", encoding="utf-8") as existing:
                reader = csv.DictReader(existing)
                if reader.fieldnames != CSV_COLUMNS:
                    raise ValueError("Existing CSV columns differ from this runner")

                for row in reader:
                    position = (int(row["round"]), int(row["order"]))
                    factor_levels = tuple(int(row[f]) for f in FACTOR_NAMES)
                    expected = expected_by_position.get(position)

                    # Recompute the expected dataset selection using E,C,F.
                    settings = physical_settings(factor_levels, sizes)
                    key = dataset_key(
                        settings["file_mib"], settings["entropy"], settings["structure"]
                    )
                    incompatible = (
                        position in completed_positions
                        or expected != factor_levels
                        or row["machine"] != machine
                        or row["phase"] != phase
                        or row["design"] != design
                        or row["dataset_id"] != datasets[key]["id"]
                        or row["reference_id"] != reference_id
                        or row["compressor_version"] != version
                        or row["generator_version"] != GENERATOR_VERSION
                        or row["file_mib"] != str(settings["file_mib"])
                        or row["structure"] != settings["structure"]
                    )
                    if incompatible:
                        raise ValueError(
                            "Existing CSV is incompatible with this experiment. "
                            "Do not merge different sessions into one file."
                        )
                    completed_positions.add(position)

        with result_path.open("a", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(output, fieldnames=CSV_COLUMNS)
            if output.tell() == 0:
                writer.writeheader()
                output.flush()

            for round_number, order, levels in plan:
                if (round_number, order) in completed_positions:
                    continue

                settings = physical_settings(levels, sizes)
                key = dataset_key(
                    settings["file_mib"], settings["entropy"], settings["structure"]
                )
                index = (round_number - 1) * len(treatments(design)) + order
                log(f"Treatment {index}/{len(plan)}: A..F={levels}, {key}")

                seconds = compress_treatment(
                    exe, datasets[key]["directory"], settings
                )

                # Keep both coded and physical factor values for Minitab.
                row = dict(zip(FACTOR_NAMES, levels))
                row.update({
                    "machine": machine,
                    "design": design,
                    "phase": phase,
                    "round": round_number,
                    "order": order,
                    **settings,
                    "seconds": f"{seconds:.9f}",
                    "dataset_id": datasets[key]["id"],
                    "reference_id": reference_id,
                    "generator_version": GENERATOR_VERSION,
                    "os": platform.platform(),
                    "cpu": platform.processor() or platform.machine(),
                    "compressor_version": version,
                })
                writer.writerow(row)
                output.flush()
                os.fsync(output.fileno())
                log(f"Completed: {seconds:.3f} seconds")

        log(f"Results: {result_path}")
        return result_path
    finally:
        lock_path.unlink(missing_ok=True)


# =============================================================================
# 13. OPTIONAL GRAPHICAL INTERFACE FOR NON-PROGRAMMER TEAMMATES
# =============================================================================


def gui() -> None:
    """Tkinter GUI; imported only here so CLI works on headless/Termux."""
    import queue
    import threading
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    window = tk.Tk()
    window.title("ININ 6005 — Six-Factor LZMA2 Experiment")
    window.geometry("730x630")

    messages = queue.Queue()
    container = ttk.Frame(window, padding=18)
    container.pack(fill="both", expand=True)

    ttk.Label(
        container, text="LZMA2 — Six-Factor Experiment",
        font=("TkDefaultFont", 16, "bold")
    ).pack(anchor="w")
    ttk.Label(
        container,
        text="One response: total seconds to compress three files."
    ).pack(anchor="w", pady=(0, 12))

    machine = tk.StringVar(value="TEST")
    design = tk.StringVar(value="full")
    phase = tk.StringVar(value="pilot")
    small_size = tk.StringVar(value="2")
    large_size = tk.StringVar(value="4")
    executable_path = tk.StringVar(value="")
    reference_path = tk.StringVar(value="")

    for title, selected, choices in (
        ("Machine ID", machine, MACHINES),
        ("Design (full: 64 treatments; half: 32 treatments)", design, ("full", "half")),
        ("Phase (pilot: 1 round; final: 3 rounds)", phase, ("pilot", "final")),
    ):
        ttk.Label(container, text=title).pack(anchor="w")
        ttk.Combobox(
            container, values=choices, textvariable=selected, state="readonly"
        ).pack(fill="x", pady=(0, 5))

    sizes_row = ttk.Frame(container)
    sizes_row.pack(fill="x")
    ttk.Label(sizes_row, text="E low size (MiB)").pack(side="left")
    ttk.Entry(sizes_row, width=8, textvariable=small_size).pack(side="left", padx=12)
    ttk.Label(sizes_row, text="E high size (MiB)").pack(side="left")
    ttk.Entry(sizes_row, width=8, textvariable=large_size).pack(side="left", padx=12)

    ttk.Button(
        container,
        text="Choose 7-Zip executable (optional)",
        command=lambda: executable_path.set(filedialog.askopenfilename()),
    ).pack(anchor="w", pady=(7, 2))
    ttk.Button(
        container,
        text="Choose reference manifest (optional for pilot; REQUIRED for final)",
        command=lambda: reference_path.set(filedialog.askopenfilename()),
    ).pack(anchor="w", pady=2)

    instructions = (
        "For the quick pilot, choose sizes 2 and 4 MiB. "
        "For final collection, everyone must use the agreed sizes and "
        "the organizer's reference_manifest.json."
    )
    ttk.Label(container, text=instructions, wraplength=660).pack(
        anchor="w", pady=(10, 5)
    )

    log_display = tk.Text(container, height=14, state="disabled")
    log_display.pack(fill="both", expand=True)

    def start() -> None:
        try:
            sizes = (int(small_size.get()), int(large_size.get()))
            validate_sizes(sizes)
        except ValueError as error:
            messagebox.showerror("Invalid input", str(error))
            return

        count = len(treatments(design.get())) * (1 if phase.get() == "pilot" else 3)
        if not messagebox.askyesno(
            "Confirm experimental settings",
            f"Run {count} treatments using {sizes[0]}/{sizes[1]} MiB files?\n"
            "Close other applications; keep the computer plugged in."
        ):
            return

        settings = (
            machine.get(), sizes, design.get(), phase.get(),
            executable_path.get() or None,
            Path(reference_path.get()) if reference_path.get() else None,
        )
        start_button.config(state="disabled")

        def worker() -> None:
            try:
                run_experiment(*settings, log=lambda msg: messages.put(("log", msg)))
            except Exception as error:
                messages.put(("log", f"ERROR: {error}"))
            finally:
                messages.put(("done", ""))

        threading.Thread(target=worker, daemon=False).start()

    start_button = ttk.Button(
        container, text="Start / Resume Experiment", command=start
    )
    start_button.pack(pady=9)

    def update_gui() -> None:
        while not messages.empty():
            kind, message = messages.get_nowait()
            if kind == "done":
                start_button.config(state="normal")
            else:
                log_display.config(state="normal")
                log_display.insert("end", message + "\n")
                log_display.see("end")
                log_display.config(state="disabled")
        window.after(150, update_gui)

    def on_close() -> None:
        if str(start_button.cget("state")) == "disabled":
            messagebox.showinfo("Experiment running", "Stop after this run completes.")
            return
        window.destroy()

    window.protocol("WM_DELETE_WINDOW", on_close)
    update_gui()
    window.mainloop()


# =============================================================================
# 14. COMMAND-LINE INTERFACE AND PROGRAM ENTRY POINT
# =============================================================================


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Commented six-factor LZMA2 factorial experiment runner"
    )
    parser.add_argument("--cli", action="store_true", help="Use terminal, not GUI")
    parser.add_argument("--machine", choices=MACHINES, default="TEST")
    parser.add_argument("--design", choices=("full", "half"), default="full")
    parser.add_argument("--phase", choices=("pilot", "final"), default="pilot")
    parser.add_argument(
        "--sizes", nargs=2, type=int, metavar=("LOW_MIB", "HIGH_MIB"),
        default=(2, 4), help="Factor E size levels in MiB (e.g., 2 4 or 16 64)"
    )
    parser.add_argument("--exe", help="Custom path to 7z/7zz")
    parser.add_argument("--reference", type=Path, help="Organizer's reference JSON")
    parser.add_argument(
        "--prepare-only", action="store_true",
        help="Generate/verify all 24 inputs without running compression"
    )
    parser.add_argument(
        "--export-reference", type=Path,
        help="With --prepare-only, export SHA-256 reference to this JSON path"
    )
    args = parser.parse_args()
    sizes = tuple(args.sizes)

    if args.export_reference and not args.prepare_only:
        parser.error("--export-reference requires --prepare-only")

    if args.prepare_only:
        validate_sizes(sizes)
        all_datasets = prepare_all_datasets(sizes)
        if args.export_reference:
            reference = create_reference(sizes, all_datasets)
            export_reference(args.export_reference, reference)
            print(f"Reference ID: {sha256_of_json(reference)}")
        print("Prepared and verified all 24 input files.")
        return

    if args.cli:
        run_experiment(
            machine=args.machine,
            sizes=sizes,
            design=args.design,
            phase=args.phase,
            exe_path=args.exe,
            reference_path=args.reference,
        )
    else:
        gui()


if __name__ == "__main__":
    main()
