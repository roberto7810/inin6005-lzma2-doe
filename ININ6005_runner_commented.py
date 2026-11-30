#!/usr/bin/env python3
"""
ININ 6005 — LZMA2 Compression Experiment Runner (explained edition)
==================================================================

PURPOSE
-------
Run a reproducible 2^4 factorial experiment measuring ONE response:
    Y = elapsed wall-clock time (seconds) to compress three files.

EXPERIMENTAL FACTORS (coded as -1 / +1)
---------------------------------------
A. Compression level:     -1 -> 1       +1 -> 9
B. Requested threads:     -1 -> 1       +1 -> 4
C. Input byte entropy:    -1 -> low     +1 -> high
D. Concurrent 7-Zip jobs: -1 -> 1       +1 -> 3

One treatment comprises three files of the selected entropy level.
D=1 compresses them sequentially; D=3 compresses them concurrently.
The recorded response is the TOTAL time for that treatment.

EXPERIMENT SIZE
---------------
2^4 = 16 treatments per round.
Pilot = 1 round (16 measurements per machine).
Final = 3 rounds (48 measurements per machine).
Four different computers are treated as blocks, not as factor levels.

REQUIREMENTS
------------
* Python 3.9 or later; no third-party Python packages.
* 7-Zip command-line application supporting LZMA2 (7zz or 7z).
* Tkinter only if you want the graphical interface.

EXAMPLES
--------
Graphical interface:
    python3 ININ6005_runner_commented.py

Small terminal test (generates six 1 MiB input files):
    python3 ININ6005_runner_commented.py --cli --machine TEST --size 1 --phase pilot

IMPORTANT
---------
This is the SAME four-factor design as the original runner: it does NOT
implement a six-factor fractional factorial design. The input dataset is
reproducible, but compressor versions, CPU/OS differences, caching, and
thermal behavior can still influence timing. Validate before final data
collection. Do not run two copies against the same results file.
"""

# ============================================================================
# 1. IMPORTS — Python standard library only
# ============================================================================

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
from typing import Optional, Tuple


# ============================================================================
# 2. CONSTANTS — experimental settings and output location
# ============================================================================

# All datasets and CSV files are stored beside THIS Python file, regardless
# of the working directory from which the program is launched.
ROOT = Path(__file__).resolve().parent

# 1 MiB = 1,048,576 bytes. Read/write in chunks to avoid holding an entire
# large input file in RAM.
BYTES_PER_MIB = 1024 * 1024
CHUNK_SIZE = BYTES_PER_MIB

# Maps ANY byte (0..255) into one of just 16 values (0..15).
# Uniformly distributed values from 0..15 have a theoretical entropy of
# log2(16) = 4 bits per byte, compared with log2(256) = 8 for 0..255.
LOW_ENTROPY_TABLE = bytes(value % 16 for value in range(256))

# Column order is fixed so that all machines produce compatible CSV files.
CSV_FIELDS = [
    "machine",
    "round",
    "order",
    "A",
    "B",
    "C",
    "D",
    "compression",
    "threads",
    "entropy",
    "processes",
    "seconds",
    "file_mib",
    "dataset_id",
    "os",
    "cpu",
    "compressor_version",
    "phase",
]

VALID_MACHINES = ("M1", "M2", "M3", "M4", "TEST")

# Human-readable descriptions for the experiment's coded factor columns.
# These labels are presentation-only; the measurement/CSV protocol is unchanged.
FACTOR_DEFINITIONS = (
    ("A", "Compression level", "1", "9"),
    ("B", "Requested 7-Zip threads", "1", "4"),
    ("C", "File byte entropy", "low (~4 bits/byte)", "high (~8 bits/byte)"),
    ("D", "Concurrent processes", "1 (sequential)", "3 (parallel)"),
)


def factor_values(levels: tuple) -> tuple:
    """Convert coded A/B/C/D levels to the physical treatment settings."""
    A, B, C, D = levels
    return (
        1 if A == -1 else 9,
        1 if B == -1 else 4,
        "low" if C == -1 else "high",
        1 if D == -1 else 3,
    )


def print_factor_legend(log=print) -> None:
    """Explain the experiment's CSV columns before any measurements."""
    log("Factor columns (coded -1 / +1):")
    for code, name, low, high in FACTOR_DEFINITIONS:
        log(f"  {code}: {name:27s} -1 = {low}; +1 = {high}")
    log("  Y: seconds = total elapsed wall-clock compression time (one response).")
    log("  round/order = randomized trial position; file_mib = size of EACH file.")
    log("  dataset_id = fingerprint of the six-file manifest.")
    log("Input columns: file name | size | measured Shannon H | SHA-256 | status.")
    log("SHA-256 comparison is against the LOCAL manifest, not an external reference.")
    log("Full CSV header (unchanged): " + ", ".join(CSV_FIELDS))


def print_input_record(record: dict, log=print) -> None:
    """Print the complete file hash and verification result to the CLI."""
    log(
        f"  {record['filename']:<12s} "
        f"{record['bytes'] // BYTES_PER_MIB:>4} MiB | "
        f"H={record['entropy']:.6f} bits/byte | "
        f"SHA-256={record['sha256']} | {record['status']}"
    )
    if record['status'] != 'MATCH':
        log(f"    expected SHA-256: {record['expected_sha256']}")
        log(f"    actual   SHA-256: {record['sha256']}")


def print_measurement_header(log=print) -> None:
    """CLI table headers using the factor names, not bare coded tuples."""
    log("Round/Order | A:level | B:threads | C:entropy | D:jobs | Y:seconds | source")
    log("-" * 83)


def print_measurement_row(row: dict, resumed=False, log=print) -> None:
    """One self-explanatory terminal line for each recorded treatment."""
    A, B, C, D = (int(row[letter]) for letter in "ABCD")
    log(
        f"{int(row['round']):>5}/{int(row['order']):<5} | "
        f"{A:+d}:{row['compression']:<5} | "
        f"{B:+d}:{row['threads']:<9} | "
        f"{C:+d}:{row['entropy']:<9} | "
        f"{D:+d}:{row['processes']:<5} | "
        f"{float(row['seconds']):>9.4f} | "
        f"{'existing' if resumed else 'new'}"
    )


# ============================================================================
# 3. MEASURE FILE PROPERTIES — SHA-256, size, Shannon byte entropy
# ============================================================================


def digest(file_path: Path) -> dict:
    """Measure a file without reading all of it into memory at once.

    Returns a dictionary such as:
        {
            "sha256": "...",         # Identifies the exact file contents.
            "bytes": 1048576,        # Actual file size.
            "entropy": 3.9999,       # Measured bits per byte.
        }

    Shannon's formula:
        H(X) = -sum(p_i * log2(p_i))

    p_i = occurrences of byte value i / number of bytes in the file.
    Note: This measures BYTE FREQUENCIES, not the predictability of
    multi-byte patterns and not the compression ratio.
    """
    sha256_hash = hashlib.sha256()
    byte_counts = Counter()
    total_bytes = 0

    # "rb" = read binary. Each chunk is bytes, whose elements are integers
    # between 0 and 255; Counter counts their occurrences.
    with file_path.open("rb") as input_file:
        while True:
            chunk = input_file.read(CHUNK_SIZE)
            if not chunk:  # End of file.
                break

            sha256_hash.update(chunk)     # Update fingerprint incrementally.
            byte_counts.update(chunk)    # Count each observed byte value.
            total_bytes += len(chunk)     # Track the true number of bytes.

    # Collect the individual terms, then sum them before applying the
    # minus sign. Besides matching Shannon's equation, this preserves the
    # precise floating-point summation order used by the original runner.
    # That matters because the exact entropy numbers are stored in the
    # manifest, and the manifest determines the cross-machine dataset ID.
    entropy_terms = []
    if total_bytes > 0:
        for occurrences in byte_counts.values():
            probability = occurrences / total_bytes
            entropy_terms.append(probability * math.log2(probability))

    entropy = -sum(entropy_terms)

    return {
        "sha256": sha256_hash.hexdigest(),
        "bytes": total_bytes,
        "entropy": entropy,
    }


# ============================================================================
# 4. GENERATE THE SIX REPRODUCIBLE INPUT FILES
# ============================================================================


def prepare(mib: int, dataset_dir: Path, report_file=None) -> str:
    """Create the six files (if necessary), verify them, return dataset ID.

    For each entropy level, generate three independently labeled files:
        low_1.bin   low_2.bin   low_3.bin
        high_1.bin  high_2.bin  high_3.bin

    Every file is exactly 'mib' MiB. File content is deterministic:
    SHAKE256 produces the same output for the same label on all machines.

    On later runs, an existing manifest causes verification instead of
    regenerating or silently replacing the files.
    """
    dataset_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = dataset_dir / "manifest.json"

    # Existing dataset: DO NOT overwrite it. Check its recorded size and
    # independently verify all six files first.
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        if manifest["mib"] != mib:
            raise ValueError("Dataset size does not match the manifest")
        return verify(dataset_dir, mib, report_file=report_file)

    # Create 3 files for each of the 2 entropy levels = 6 files total.
    for entropy_level in ("low", "high"):
        for file_index in range(1, 4):
            file_path = dataset_dir / f"{entropy_level}_{file_index}.bin"

            bytes_remaining = mib * BYTES_PER_MIB
            chunk_index = 0

            with file_path.open("wb") as output_file:  # "wb" = write binary.
                while bytes_remaining > 0:
                    # Last chunk may be smaller than 1 MiB.
                    chunk_length = min(bytes_remaining, CHUNK_SIZE)

                    # Different files and successive chunks get unique labels.
                    # The same label always generates the same pseudorandom
                    # output, allowing four computers to reproduce the data.
                    label = (
                        f"ININ-v1:{entropy_level}:{file_index}:{chunk_index}"
                    )
                    chunk = hashlib.shake_256(
                        label.encode("utf-8")
                    ).digest(chunk_length)

                    if entropy_level == "low":
                        # Transform random bytes from 256 possible values
                        # into just 16 possible values. Entropy approaches
                        # log2(16) = 4 bits per byte.
                        chunk = chunk.translate(LOW_ENTROPY_TABLE)

                    # For "high", do not transform the SHAKE256 output:
                    # 256 possible byte values -> ~8 bits per byte.
                    output_file.write(chunk)
                    bytes_remaining -= chunk_length
                    chunk_index += 1

    # Measure all files AFTER generation. Store actual sizes, hashes and
    # entropies in a JSON manifest so the inputs can be verified later.
    files = {}
    for file_path in sorted(dataset_dir.glob("*.bin")):
        files[file_path.name] = digest(file_path)

    manifest = {"mib": mib, "files": files}
    manifest_path.write_text(json.dumps(manifest, indent=2))

    return verify(dataset_dir, mib, report_file=report_file)


# ============================================================================
# 5. VERIFY THE DATASET BEFORE TIMING COMPRESSION
# ============================================================================


def verify(dataset_dir: Path, mib: int, report_file=None) -> str:
    """Reject missing/modified/wrong-size/wrong-entropy input files.

    Return a dataset ID: SHA-256 of a canonicalized JSON manifest.
    Identical manifests across machines -> identical dataset IDs.
    """
    manifest_path = dataset_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text())

    expected_filenames = {
        f"{level}_{index}.bin"
        for level in ("low", "high")
        for index in range(1, 4)
    }

    if (
        manifest["mib"] != mib
        or set(manifest["files"]) != expected_filenames
    ):
        raise ValueError("Invalid dataset manifest")

    for filename, recorded in manifest["files"].items():
        measured = digest(dataset_dir / filename)
        target_entropy = 4.0 if filename.startswith("low") else 8.0

        # Compare hashes and sizes; accept small natural deviations from the
        # theoretical entropy targets due to the finite number of samples.
        has_expected_hash = measured["sha256"] == recorded["sha256"]
        has_expected_size = measured["bytes"] == mib * BYTES_PER_MIB
        has_expected_entropy = abs(measured["entropy"] - target_entropy) <= 0.02

        valid = has_expected_hash and has_expected_size and has_expected_entropy
        if report_file is not None:
            # No extra disk read: reuse the digest already computed by verify().
            report_file({
                "filename": filename,
                "bytes": measured["bytes"],
                "entropy": measured["entropy"],
                "sha256": measured["sha256"],
                "expected_sha256": recorded["sha256"],
                "status": "MATCH" if valid else "MISMATCH",
                "expected_bytes": mib * BYTES_PER_MIB,
                "entropy_target": target_entropy,
            })

        if not valid:
            raise ValueError(f"Invalid input file: {filename}")

    # Sorting JSON keys makes the same manifest produce the same ID even if
    # dictionary insertion order differs across machines.
    canonical_json = json.dumps(manifest, sort_keys=True)
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


# ============================================================================
# 6. LOCATE 7-ZIP AND CHECK THAT IT SUPPORTS LZMA2
# ============================================================================


def executable(explicit_path: Optional[str] = None) -> Tuple[str, str]:
    """Find a supported 7-Zip executable; return (full path, version string).

    7z / 7zz executable names alone do NOT guarantee the same version.
    The detected version is recorded with every result for later checking.
    """
    if explicit_path:
        candidates = [explicit_path]
    else:
        candidates = [
            "7zz",  # Common name for official standalone 7-Zip.
            "7z",   # Official 7-Zip or p7zip, depending on installation.
            "7za",
            r"C:\Program Files\7-Zip\7z.exe",  # Windows default location.
            "/opt/homebrew/bin/7zz",               # Apple Silicon Homebrew.
            "/usr/local/bin/7zz",
        ]

    for candidate in candidates:
        # shutil.which searches PATH. Absolute paths are also accepted.
        found_path = shutil.which(candidate)
        if found_path is None and Path(candidate).is_file():
            found_path = candidate
        if found_path is None:
            continue

        # "7z i" prints supported codecs and the program's version banner.
        # Only accept the executable if LZMA2 is listed.
        result = subprocess.run(
            [found_path, "i"],
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
        )
        if "LZMA2" not in result.stdout:
            continue

        version = "unknown"
        for line in result.stdout.splitlines():
            if "7-Zip" in line or "7z " in line:
                version = line.strip()
                break

        return str(Path(found_path).resolve()), version

    raise RuntimeError(
        "No 7-Zip executable supporting LZMA2 was found. "
        "Install 7-Zip or supply --exe PATH."
    )


# ============================================================================
# 7. BUILD THE 2^4 FULL FACTORIAL SCHEDULE
# ============================================================================


def schedule(machine: str, rounds: int):
    """Yield (round_number, order_within_round, (A, B, C, D)).

    itertools.product((-1, 1), repeat=4) produces all 16 coded treatments.
    We shuffle treatments independently inside each round, using a fixed
    machine-specific seed to make an interrupted experiment resumable.

    Important: this is a FULL four-factor experiment, not a fractional one.
    """
    for round_number in range(1, rounds + 1):
        treatments = list(itertools.product((-1, 1), repeat=4))

        # Same machine and round -> same order on every rerun.
        # Different machines or rounds generally get different orders.
        random_seed = f"ININ-v1:{machine}:{round_number}"
        random.Random(random_seed).shuffle(treatments)

        for order, factor_levels in enumerate(treatments, start=1):
            yield round_number, order, factor_levels


# ============================================================================
# 8. RUN ONE TREATMENT AND MEASURE THE SINGLE RESPONSE Y
# ============================================================================


def batch(exe: str, dataset_dir: Path, levels: tuple):
    """Compress three files at specified A/B/C/D settings, measure seconds.

    The stopwatch starts immediately before launching the first 7-Zip job,
    and stops after ALL three 7-Zip jobs complete.

    Included in timing: process startup, compression, archive writes and
    Python dispatch/thread-pool overhead.
    Excluded from timing: input generation/verification and archive cleanup.
    """
    A, B, C, D = levels

    # Convert coded DOE factor levels (-1/+1) to physical settings.
    compression_level = 1 if A == -1 else 9
    requested_threads = 1 if B == -1 else 4
    entropy_level = "low" if C == -1 else "high"
    concurrent_jobs = 1 if D == -1 else 3

    # Temporary archives are created INSIDE the dataset directory's volume.
    # They are removed after the treatment has completed.
    with tempfile.TemporaryDirectory(
        prefix="output-", dir=dataset_dir
    ) as temporary_directory:
        output_dir = Path(temporary_directory)

        def compress(file_index: int) -> None:
            """Run one 7-Zip process for one of the three input files."""
            source = dataset_dir / f"{entropy_level}_{file_index}.bin"
            destination = output_dir / f"{file_index}.7z"

            # 7-Zip switches:
            #   a               add/compress a file into an archive
            #   -t7z            use the .7z archive format
            #   -m0=LZMA2       explicitly select the LZMA2 codec
            #   -mx=N           compression level: 1 or 9 (factor A)
            #   -mmt=N          requested threads: 1 or 4 (factor B)
            #   -ms=off         disable solid archiving
            #   -y              automatically answer yes to prompts
            command = [
                exe,
                "a",
                "-t7z",
                "-m0=LZMA2",
                f"-mx={compression_level}",
                f"-mmt={requested_threads}",
                "-ms=off",
                "-y",
                str(destination),
                str(source),
            ]

            # Each process is awaited until completion. We discard normal
            # output but retain stderr for a meaningful failure message.
            result = subprocess.run(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )

            if result.returncode != 0 or not destination.is_file():
                error_message = result.stderr.decode(errors="replace")
                raise RuntimeError(
                    f"Compression failed for {source.name} "
                    f"(exit code {result.returncode}): {error_message}"
                )

        start_time = time.perf_counter()  # High-resolution monotonic clock.

        if concurrent_jobs == 1:
            # Factor D low: compress each file ONE AFTER ANOTHER.
            for index in range(1, 4):
                compress(index)
        else:
            # Factor D high: launch THREE independent 7-Zip processes.
            # These are external processes; the Python threads only manage
            # their execution and wait for each one to finish.
            with ThreadPoolExecutor(max_workers=3) as executor:
                list(executor.map(compress, range(1, 4)))

        elapsed_seconds = time.perf_counter() - start_time

    return (
        elapsed_seconds,
        compression_level,
        requested_threads,
        entropy_level,
        concurrent_jobs,
    )


# ============================================================================
# 9. COORDINATE A COMPLETE PILOT OR FINAL EXPERIMENT
# ============================================================================


def run(
    machine: str,
    mib: int,
    phase: str,
    exe_path: Optional[str] = None,
    log=print,
    on_dataset=None,
    on_measurement=None,
) -> Path:
    """Prepare data, create randomized schedule, run/resume, save CSV.

    * Pilot: one complete round = 16 treatments.
    * Final: three complete rounds = 48 treatments.
    * After EVERY treatment, flush the completed CSV row to disk.
    * If restarted, skip already completed rows after validation.
    """
    if machine not in VALID_MACHINES:
        raise ValueError(f"Machine must be one of: {', '.join(VALID_MACHINES)}")
    if not 1 <= mib <= 4096:
        raise ValueError("File size must be between 1 and 4096 MiB")
    if phase not in ("pilot", "final"):
        raise ValueError("Phase must be 'pilot' or 'final'")

    # Resolve compressor before doing work; store its banner in every row.
    exe, compressor_version = executable(exe_path)

    print_factor_legend(log)
    log(f"Compressor: {compressor_version}")
    dataset_dir = ROOT / "datasets" / f"{mib}MiB"
    log("Preparing and verifying the six input files...")

    def report_file(record: dict) -> None:
        print_input_record(record, log)
        if on_dataset is not None:
            on_dataset(record)

    dataset_id = prepare(mib, dataset_dir, report_file=report_file)
    log(f"Verified dataset ID (all six files): {dataset_id}")

    rounds = 1 if phase == "pilot" else 3
    result_path = ROOT / "results" / f"{machine}_{phase}_{mib}MiB.csv"
    result_path.parent.mkdir(exist_ok=True)

    # Build the deterministic randomized order for ALL rounds.
    treatment_plan = list(schedule(machine, rounds))
    planned_levels = {
        (round_number, order): levels
        for round_number, order, levels in treatment_plan
    }

    # If we have a CSV from an earlier run, validate the entries before
    # resuming. In particular, never mix different input files, compressors,
    # randomization schedules, machines or pilot/final phases.
    completed = {}

    if result_path.exists():
        with result_path.open(newline="") as result_file:
            for old_row in csv.DictReader(result_file):
                key = (int(old_row["round"]), int(old_row["order"]))
                actual_levels = tuple(int(old_row[factor]) for factor in "ABCD")
                expected_levels = planned_levels.get(key)

                incompatible = (
                    key in completed
                    or actual_levels != expected_levels
                    or old_row["dataset_id"] != dataset_id
                    or old_row["compressor_version"] != compressor_version
                    or old_row["machine"] != machine
                    or old_row["phase"] != phase
                )
                if incompatible:
                    raise ValueError(
                        "Existing CSV is incompatible. "
                        "Do not mix measurements from different sessions."
                    )

                completed[key] = old_row

    print_measurement_header(log)
    # Display previously recorded measurements in the GUI, in trial order.
    for round_number, order, _levels in treatment_plan:
        saved = completed.get((round_number, order))
        if saved is not None:
            print_measurement_row(saved, resumed=True, log=log)
            if on_measurement is not None:
                on_measurement(saved, True)
    if completed:
        log(f"Resuming: {len(completed)}/{len(treatment_plan)} measurements already saved.")

    # Create an exclusive lock file: if it exists, another runner may still
    # be active. Do not manually delete it unless you verified none is alive.
    lock_path = result_path.with_suffix(".lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.close(lock_fd)

    try:
        with result_path.open("a", newline="") as result_file:
            csv_writer = csv.DictWriter(result_file, fieldnames=CSV_FIELDS)

            # Write headers only for a brand-new CSV.
            if result_file.tell() == 0:
                csv_writer.writeheader()
                result_file.flush()

            for round_number, order, levels in treatment_plan:
                if (round_number, order) in completed:
                    continue  # Already finished before a previous interruption.

                treatment_number = (round_number - 1) * 16 + order
                A, B, C, D = levels
                preset, threads, entropy, jobs = factor_values(levels)
                log(
                    f"Treatment {treatment_number}/{len(treatment_plan)} "
                    f"(round {round_number}, order {order}): "
                    f"A={A:+d} (level {preset}), B={B:+d} ({threads} threads), "
                    f"C={C:+d} ({entropy} entropy), D={D:+d} ({jobs} jobs)"
                )

                (
                    elapsed_seconds,
                    compression_level,
                    requested_threads,
                    entropy_level,
                    concurrent_jobs,
                ) = batch(exe, dataset_dir, levels)

                # The coded factors A/B/C/D and their physical settings are
                # both recorded for Minitab and for reproducibility.
                row = dict(zip("ABCD", levels))
                row.update(
                    machine=machine,
                    round=round_number,
                    order=order,
                    compression=compression_level,
                    threads=requested_threads,
                    entropy=entropy_level,
                    processes=concurrent_jobs,
                    seconds=f"{elapsed_seconds:.9f}",
                    file_mib=mib,
                    dataset_id=dataset_id,
                    os=platform.platform(),
                    cpu=platform.processor() or platform.machine(),
                    compressor_version=compressor_version,
                    phase=phase,
                )

                csv_writer.writerow(row)

                # Flush Python's buffer and request an OS sync, reducing
                # the chance that completed rows are lost on interruption.
                result_file.flush()
                os.fsync(result_file.fileno())
                print_measurement_row(row, resumed=False, log=log)
                if on_measurement is not None:
                    on_measurement(row, False)
                log(f"Completed in {elapsed_seconds:.3f} seconds")

        log(f"Finished. Results: {result_path}")
        return result_path
    finally:
        # This also runs after normal Python exceptions. A forced power-off
        # may leave the lock file behind, requiring manual verification.
        lock_path.unlink(missing_ok=True)


# ============================================================================
# 10. OPTIONAL TKINTER GUI — FOR TEAMMATES WHO DON'T USE THE TERMINAL
# ============================================================================


def gui() -> None:
    """Graphical interface with factor definitions, hashes, and live measurements.

    The worker runs the EXISTING experimental procedure. All widget updates
    occur on the main Tk thread via a queue; measurement code is unchanged.
    """
    import queue
    import threading
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    window = tk.Tk()
    window.title("ININ 6005 — 2^4 LZMA2 Experiment")
    window.geometry("1090x730")
    window.minsize(790, 560)

    messages = queue.Queue()
    panel = ttk.Frame(window, padding=12)
    panel.pack(fill="both", expand=True)

    ttk.Label(
        panel,
        text="ININ 6005 — Four-factor LZMA2 experiment",
        font=("TkDefaultFont", 15, "bold"),
    ).pack(anchor="w", pady=(0, 8))

    machine_variable = tk.StringVar(value="M1")
    size_variable = tk.StringVar(value="16")
    exe_variable = tk.StringVar(value="")
    phase_variable = tk.StringVar(value="pilot")
    status_variable = tk.StringVar(value="Ready. Select settings, then start.")
    dataset_id_variable = tk.StringVar(value="Dataset ID: not verified yet")

    # Configuration always stays visible, even on a small laptop screen.
    controls = ttk.Frame(panel)
    controls.pack(fill="x", pady=(0, 5))
    controls.columnconfigure(3, weight=1)

    ttk.Label(controls, text="Machine ID").grid(row=0, column=0, sticky="w", padx=(0, 10))
    ttk.Label(controls, text="Phase").grid(row=0, column=1, sticky="w", padx=(0, 10))
    ttk.Label(controls, text="File size (MiB, each file)").grid(row=0, column=2, sticky="w", padx=(0, 10))
    ttk.Label(controls, text="7-Zip executable (optional)").grid(row=0, column=3, sticky="w")

    machine_combo = ttk.Combobox(
        controls, textvariable=machine_variable,
        values=VALID_MACHINES, width=12, state="readonly",
    )
    machine_combo.grid(row=1, column=0, sticky="ew", padx=(0, 10))
    phase_combo = ttk.Combobox(
        controls, textvariable=phase_variable,
        values=("pilot", "final"), width=11, state="readonly",
    )
    phase_combo.grid(row=1, column=1, sticky="ew", padx=(0, 10))
    size_entry = ttk.Entry(controls, textvariable=size_variable, width=14)
    size_entry.grid(row=1, column=2, sticky="ew", padx=(0, 10))

    exe_row = ttk.Frame(controls)
    exe_row.grid(row=1, column=3, sticky="ew")
    exe_row.columnconfigure(0, weight=1)
    exe_entry = ttk.Entry(exe_row, textvariable=exe_variable)
    exe_entry.grid(row=0, column=0, sticky="ew")
    browse_button = ttk.Button(
        exe_row, text="Browse",
        command=lambda: exe_variable.set(filedialog.askopenfilename() or exe_variable.get()),
    )
    browse_button.grid(row=0, column=1, padx=(5, 0))

    notebook = ttk.Notebook(panel)
    notebook.pack(fill="both", expand=True, pady=(8, 6))

    # -- Factor definitions tab: identifies EACH column and its actual levels.
    factor_tab = ttk.Frame(notebook, padding=10)
    notebook.add(factor_tab, text="Factor / column definitions")

    ttk.Label(
        factor_tab,
        text="Full 2^4 factorial: 16 treatments per round; pilot = 1 round; final = 3 rounds.",
    ).pack(anchor="w", pady=(0, 8))
    ttk.Label(
        factor_tab,
        text="Coded -1/+1 are experimental levels, NOT negative physical values.",
    ).pack(anchor="w", pady=(0, 8))

    factor_cols = ("letter", "meaning", "low", "high")
    factor_tree = ttk.Treeview(
        factor_tab, columns=factor_cols, show="headings", height=5,
        selectmode="none",
    )
    for key, heading, width in (
        ("letter", "CSV column", 85),
        ("meaning", "Factor / physical variable", 270),
        ("low", "-1 (LOW)", 210),
        ("high", "+1 (HIGH)", 210),
    ):
        factor_tree.heading(key, text=heading)
        factor_tree.column(key, width=width, minwidth=75, stretch=(key != "letter"))
    for factor in FACTOR_DEFINITIONS:
        factor_tree.insert("", "end", values=factor)
    factor_tree.pack(fill="x", pady=(0, 8))

    ttk.Label(
        factor_tab,
        text=(
            "Y / seconds = elapsed time to compress THREE files (one response per treatment).\n"
            "round = repetition number; order = randomized position within a round.\n"
            "file_mib = size of EACH input file; dataset_id identifies the six generated inputs.\n"
            "The CSV also stores physical settings: compression, threads, entropy, processes."
        ),
        justify="left",
    ).pack(anchor="w", pady=5)
    ttk.Label(
        factor_tab,
        text="Full CSV column names (unchanged): " + ", ".join(CSV_FIELDS),
        justify="left", wraplength=1000,
    ).pack(anchor="w", pady=(6, 0))

    # -- Input integrity tab: full file-name + SHA information, separately.
    inputs_tab = ttk.Frame(notebook, padding=8)
    notebook.add(inputs_tab, text="Input files / SHA-256")
    ttk.Label(
        inputs_tab,
        text=(
            "Six input files (3 low-entropy + 3 high-entropy). "
            "MATCH compares actual contents with the LOCAL manifest.\n"
            "Compare these SHA-256 values against your teammates' files or an external reference "
            "to establish cross-machine identity."
        ),
        justify="left",
        wraplength=980,
    ).pack(anchor="w", pady=(0, 5))
    ttk.Label(inputs_tab, textvariable=dataset_id_variable).pack(anchor="w", pady=(0, 5))

    input_cols = ("file", "size", "entropy", "expected", "actual", "status")
    inputs_grid = ttk.Frame(inputs_tab)
    inputs_grid.pack(fill="both", expand=True)
    inputs_grid.rowconfigure(0, weight=1)
    inputs_grid.columnconfigure(0, weight=1)
    input_tree = ttk.Treeview(inputs_grid, columns=input_cols, show="headings", height=8)
    input_spec = (
        ("file", "File name", 120),
        ("size", "Size", 75),
        ("entropy", "Shannon H (bits/byte)", 160),
        ("expected", "Expected SHA-256 (local manifest)", 495),
        ("actual", "Measured SHA-256", 495),
        ("status", "Status", 90),
    )
    for key, heading, width in input_spec:
        input_tree.heading(key, text=heading)
        input_tree.column(key, width=width, stretch=False, anchor="w")
    input_tree.grid(row=0, column=0, sticky="nsew")
    input_ybar = ttk.Scrollbar(inputs_grid, orient="vertical", command=input_tree.yview)
    input_ybar.grid(row=0, column=1, sticky="ns")
    xbar = ttk.Scrollbar(inputs_grid, orient="horizontal", command=input_tree.xview)
    xbar.grid(row=1, column=0, sticky="ew")
    input_tree.configure(yscrollcommand=input_ybar.set, xscrollcommand=xbar.set)

    # -- Live measurements tab: physical settings and elapsed time, as columns.
    data_tab = ttk.Frame(notebook, padding=8)
    notebook.add(data_tab, text="Live measurements / labeled columns")
    ttk.Label(
        data_tab,
        text="Each row represents ONE randomized treatment of three input files. "
             "The CSV is saved after each completed treatment.",
    ).pack(anchor="w", pady=(0, 5))
    measure_cols = ("round", "order", "A", "B", "C", "D", "Y", "source")
    measure_grid = ttk.Frame(data_tab)
    measure_grid.pack(fill="both", expand=True)
    measure_grid.rowconfigure(0, weight=1)
    measure_grid.columnconfigure(0, weight=1)
    measure_tree = ttk.Treeview(measure_grid, columns=measure_cols, show="headings")
    measure_spec = (
        ("round", "Round", 60),
        ("order", "Order", 65),
        ("A", "A: compression level", 155),
        ("B", "B: 7-Zip threads", 140),
        ("C", "C: entropy", 145),
        ("D", "D: processes", 140),
        ("Y", "Y: seconds", 130),
        ("source", "Row", 90),
    )
    for key, heading, width in measure_spec:
        measure_tree.heading(key, text=heading)
        measure_tree.column(key, width=width, minwidth=60, anchor="w", stretch=True)
    measure_tree.grid(row=0, column=0, sticky="nsew")
    ybar = ttk.Scrollbar(measure_grid, orient="vertical", command=measure_tree.yview)
    ybar.grid(row=0, column=1, sticky="ns")
    measure_tree.configure(yscrollcommand=ybar.set)

    # -- Console tab: preserves detailed CLI-style diagnostics and errors.
    log_tab = ttk.Frame(notebook, padding=8)
    notebook.add(log_tab, text="Detailed log")
    log_tab.columnconfigure(0, weight=1)
    log_tab.rowconfigure(0, weight=1)
    output = tk.Text(log_tab, height=12, wrap="word", state="disabled")
    output.grid(row=0, column=0, sticky="nsew")
    console_scroll = ttk.Scrollbar(log_tab, orient="vertical", command=output.yview)
    console_scroll.grid(row=0, column=1, sticky="ns")
    output.configure(yscrollcommand=console_scroll.set)

    def clear_tree(tree) -> None:
        for item in tree.get_children():
            tree.delete(item)

    def start_experiment() -> None:
        try:
            file_size_mib = int(size_variable.get().strip())
            if not 1 <= file_size_mib <= 4096:
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid size", "Enter a whole number from 1 to 4096 MiB.")
            return

        accepted = messagebox.askyesno(
            "Confirm experiment",
            "Keep the computer plugged in, close other applications, "
            "and avoid using it during timing measurements. Continue?",
        )
        if not accepted:
            return

        settings = (
            machine_variable.get(), file_size_mib,
            phase_variable.get(), exe_variable.get().strip() or None,
        )
        clear_tree(input_tree)
        clear_tree(measure_tree)
        dataset_id_variable.set("Dataset ID: preparing / verifying...")
        output.config(state="normal")
        output.delete("1.0", "end")
        output.config(state="disabled")
        notebook.select(data_tab)
        status_variable.set("Experiment running; dataset verification first...")
        start_button.config(state="disabled")
        for control in (machine_combo, phase_combo, size_entry, exe_entry, browse_button):
            control.config(state="disabled")

        def worker() -> None:
            try:
                path = run(
                    *settings,
                    log=lambda msg: messages.put(("log", msg)),
                    on_dataset=lambda info: messages.put(("dataset", info)),
                    on_measurement=lambda row, existing: messages.put(
                        ("measurement", (row, existing))
                    ),
                )
                messages.put(("success", str(path)))
            except Exception as error:
                messages.put(("error", str(error)))
            finally:
                messages.put(("done", ""))

        threading.Thread(target=worker, daemon=False).start()

    footer = ttk.Frame(panel)
    footer.pack(fill="x", pady=(2, 0))
    start_button = ttk.Button(
        footer, text="Start / Resume experiment", command=start_experiment,
    )
    start_button.pack(side="left", padx=(0, 15))
    ttk.Label(footer, textvariable=status_variable).pack(side="left", fill="x", expand=True)

    def update_output() -> None:
        while True:
            try:
                message_type, value = messages.get_nowait()
            except queue.Empty:
                break

            if message_type == "log":
                output.config(state="normal")
                output.insert("end", str(value) + "\n")
                output.see("end")
                output.config(state="disabled")
                if str(value).startswith("Verified dataset ID"):
                    dataset_id_variable.set("Dataset ID: " + str(value).split(": ", 1)[-1])

            elif message_type == "dataset":
                record = value
                input_tree.insert("", "end", values=(
                    record["filename"],
                    f"{record['bytes'] / BYTES_PER_MIB:g} MiB",
                    f"{record['entropy']:.6f} (target {record['entropy_target']:.0f})",
                    record["expected_sha256"],
                    record["sha256"],
                    record["status"],
                ))

            elif message_type == "measurement":
                row, existing = value
                levels = tuple(int(row[f]) for f in "ABCD")
                measure_tree.insert("", "end", values=(
                    row["round"], row["order"],
                    f"{levels[0]:+d} → {row['compression']}",
                    f"{levels[1]:+d} → {row['threads']}",
                    f"{levels[2]:+d} → {row['entropy']}",
                    f"{levels[3]:+d} → {row['processes']}",
                    f"{float(row['seconds']):.4f}",
                    "existing" if existing else "new",
                ))
                children = measure_tree.get_children()
                if children:
                    measure_tree.see(children[-1])
                status_variable.set(f"Measurements displayed: {len(children)}")

            elif message_type == "success":
                status_variable.set(f"Finished. CSV: {value}")

            elif message_type == "error":
                status_variable.set(f"ERROR: {value}")
                notebook.select(log_tab)
                messagebox.showerror("Experiment failed", value)

            elif message_type == "done":
                start_button.config(state="normal")
                for control, enabled_state in (
                    (machine_combo, "readonly"), (phase_combo, "readonly"),
                    (size_entry, "normal"), (exe_entry, "normal"),
                    (browse_button, "normal"),
                ):
                    control.config(state=enabled_state)

        window.after(150, update_output)

    def on_close() -> None:
        if str(start_button.cget("state")) == "disabled":
            messagebox.showinfo("Running", "The experiment is still running. Wait until it finishes.")
            return
        window.destroy()

    window.protocol("WM_DELETE_WINDOW", on_close)
    update_output()
    window.mainloop()


# ============================================================================
# 11. COMMAND-LINE INTERFACE AND PROGRAM ENTRY POINT
# ============================================================================


def main() -> None:
    """Parse options, then start either the terminal or graphical runner."""
    parser = argparse.ArgumentParser(
        description="ININ 6005 — reproducible four-factor LZMA2 experiment"
    )
    parser.add_argument(
        "--cli", action="store_true", help="Use terminal instead of Tkinter GUI"
    )
    parser.add_argument(
        "--machine", default="TEST", choices=VALID_MACHINES
    )
    parser.add_argument(
        "--size", type=int, default=16, help="Size of EACH input file in MiB"
    )
    parser.add_argument(
        "--phase", choices=("pilot", "final"), default="pilot"
    )
    parser.add_argument(
        "--exe", help="Explicit path to the 7-Zip executable (optional)"
    )
    parser.add_argument(
        "--verify-only", action="store_true",
        help="Prepare/verify the six files, print all SHA-256 hashes, and exit; no 7-Zip needed",
    )

    args = parser.parse_args()

    if args.verify_only:
        if not 1 <= args.size <= 4096:
            parser.error("--size must be between 1 and 4096 MiB")
        print_factor_legend()
        print(f"Preparing/verifying the six {args.size} MiB input files...")
        ds_dir = ROOT / "datasets" / f"{args.size}MiB"
        dataset_id = prepare(args.size, ds_dir, report_file=print_input_record)
        print(f"Verified dataset ID: {dataset_id}")
    elif args.cli:
        run(args.machine, args.size, args.phase, args.exe)
    else:
        gui()


if __name__ == "__main__":
    main()
