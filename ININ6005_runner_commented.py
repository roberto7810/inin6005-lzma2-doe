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


def prepare(mib: int, dataset_dir: Path) -> str:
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
        return verify(dataset_dir, mib)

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

    return verify(dataset_dir, mib)


# ============================================================================
# 5. VERIFY THE DATASET BEFORE TIMING COMPRESSION
# ============================================================================


def verify(dataset_dir: Path, mib: int) -> str:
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

        if not (has_expected_hash and has_expected_size and has_expected_entropy):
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

    dataset_dir = ROOT / "datasets" / f"{mib}MiB"
    log("Preparing and verifying the six input files...")
    dataset_id = prepare(mib, dataset_dir)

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
                log(f"Treatment {treatment_number}/{len(treatment_plan)}: {levels}")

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
    """Display a simple form and run the benchmark in a worker thread.

    Tkinter is imported ONLY here. Therefore --cli works on Termux and on
    machines without the Tk GUI package installed.
    """
    import queue
    import threading
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    window = tk.Tk()
    window.title("ININ 6005 — LZMA2 Experiment")
    window.geometry("680x470")

    # A queue safely transfers progress messages from the worker thread to
    # the GUI thread. Tkinter widgets must be updated on the GUI thread.
    messages = queue.Queue()

    panel = ttk.Frame(window, padding=18)
    panel.pack(fill="both", expand=True)

    ttk.Label(
        panel,
        text="LZMA2 Compression Experiment",
        font=("TkDefaultFont", 16, "bold"),
    ).pack(anchor="w")

    machine_variable = tk.StringVar(value="M1")
    size_variable = tk.StringVar(value="16")
    exe_variable = tk.StringVar(value="")
    phase_variable = tk.StringVar(value="pilot")

    for label_text, variable, options in (
        ("Computer ID", machine_variable, list(VALID_MACHINES)),
        ("Mode", phase_variable, ["pilot", "final"]),
    ):
        ttk.Label(panel, text=label_text).pack(anchor="w")
        ttk.Combobox(
            panel,
            textvariable=variable,
            values=options,
            state="readonly",
        ).pack(fill="x")

    ttk.Label(
        panel,
        text="File size (MiB) — agree on one size before final runs",
    ).pack(anchor="w")
    ttk.Entry(panel, textvariable=size_variable).pack(fill="x")

    ttk.Button(
        panel,
        text="Select 7-Zip executable (optional)",
        command=lambda: exe_variable.set(filedialog.askopenfilename()),
    ).pack(anchor="w", pady=5)

    output = tk.Text(panel, height=10, state="disabled")
    output.pack(fill="both", expand=True)

    def start_experiment() -> None:
        """Validate the form and start the experiment without freezing GUI."""
        try:
            file_size_mib = int(size_variable.get())
        except ValueError:
            messagebox.showerror("Invalid size", "Enter an integer")
            return

        accepted = messagebox.askyesno(
            "Confirm",
            "Keep the computer plugged in, close other applications, "
            "and do not use it during the experiment. Continue?",
        )
        if not accepted:
            return

        settings = (
            machine_variable.get(),
            file_size_mib,
            phase_variable.get(),
            exe_variable.get() or None,
        )
        start_button.config(state="disabled")

        def worker() -> None:
            """Run in a background THREAD, not a background service."""
            try:
                run(*settings, log=lambda message: messages.put(("log", message)))
            except Exception as error:
                messages.put(("log", f"ERROR: {error}"))
            finally:
                messages.put(("done", ""))

        threading.Thread(target=worker, daemon=False).start()

    start_button = ttk.Button(
        panel,
        text="Start / Resume experiment",
        command=start_experiment,
    )
    start_button.pack(pady=8)

    def update_output() -> None:
        """Move queued log messages into the Tkinter output area."""
        while not messages.empty():
            message_type, message_text = messages.get()

            output.config(state="normal")
            output.insert("end", message_text + "\n")
            output.see("end")
            output.config(state="disabled")

            if message_type == "done":
                start_button.config(state="normal")

        window.after(150, update_output)  # Check messages every 150 ms.

    def on_close() -> None:
        if str(start_button.cget("state")) == "disabled":
            messagebox.showinfo(
                "Running", "Wait until the experiment finishes."
            )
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

    args = parser.parse_args()

    if args.cli:
        run(args.machine, args.size, args.phase, args.exe)
    else:
        gui()


if __name__ == "__main__":
    main()
