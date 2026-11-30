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
                 Default generator F = ABCDE; I = ABCDEF (resolution VI).
--design quarter: 2^(6-2) = 16 treatments / round (QUARTER fraction)
                 Default generators E = ABC, F = BCD (resolution IV).
--generator-f / --generator-e allow selecting generators. The GUI and CLI
show the resulting defining relations and aliases. Resolution must be IV+.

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

# Examine alias groups without generating files or compressing:
python ININ6005_six_factor_commented.py --show-aliases --design quarter \
    --generator-e ABC --generator-f BCD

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
FACTOR_LABELS = (
    ("A", "Compression preset", "1", "9"),
    ("B", "7-Zip threads requested", "1", "4"),
    ("C", "Byte entropy", "Low (~4 bits/byte)", "High (~8 bits/byte)"),
    ("D", "Concurrent jobs", "1 (sequential)", "3 (parallel)"),
    ("E", "Each file size (MiB)", "E low size", "E high size"),
    ("F", "File structure", "Independent", "Repeated 1-MiB blocks"),
)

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
                   structure: str, on_file=None) -> dict:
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

        # A local manifest can identify damage or accidental edits. A separate
        # organizer's reference is still needed for cross-machine verification.
        if on_file is not None:
            on_file({
                "dataset": dataset_key(mib, entropy, structure),
                "filename": filename,
                "file_mib": mib,
                "entropy_level": entropy,
                "structure": structure,
                "entropy": measured["entropy"],
                "bytes": measured["bytes"],
                "expected_sha256": recorded["sha256"],
                "sha256": measured["sha256"],
                "status": "MATCH (local)",
            })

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


def prepare_dataset(mib: int, entropy: str, structure: str, on_file=None) -> dict:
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

    return verify_dataset(directory, mib, entropy, structure, on_file=on_file)


def prepare_all_datasets(sizes: tuple[int, int], log=print, on_file=None) -> dict:
    """Prepare 2 sizes × 2 entropies × 2 structures = EIGHT datasets.

    Each dataset has three files, so the full collection contains 24 files.
    These are SHARED across factorial treatments and rounds, not regenerated
    separately for every compression run.
    """
    def report_one_file(record: dict) -> None:
        # Print full hashes to CLI and to the GUI detailed log, not shortened IDs.
        log(f"  {record['dataset']}/{record['filename']} "
            f"| {record['bytes']} bytes "
            f"| H={record['entropy']:.6f} bits/byte "
            f"| SHA-256 expected={record['expected_sha256']} "
            f"actual={record['sha256']} | {record['status']}")
        if on_file is not None:
            on_file(record)

    datasets = {}
    for mib, entropy, structure in itertools.product(
        sizes, ENTROPY_LEVELS, STRUCTURE_LEVELS
    ):
        key = dataset_key(mib, entropy, structure)
        log(f"Preparing/verifying {key} ...")
        datasets[key] = prepare_dataset(
            mib, entropy, structure, on_file=report_one_file
        )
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
# 9. REGULAR FRACTIONAL-FACTORIAL DESIGN AND ALIAS ALGEBRA
# =============================================================================


def normalize_generator(expression: str, permitted: str) -> str:
    """Accept products of distinct basic factors, e.g. 'BCD' or 'B*C*D'.

    The generator describes a DERIVED factor, so it cannot contain itself.
    Sorting makes equivalent products (ABC and CBA) have the same design ID.
    """
    letters = expression.strip().upper().replace("*", "").replace(" ", "")
    if not letters or any(letter not in permitted for letter in letters):
        raise ValueError(f"Generator must use letters from {permitted}: {expression!r}")
    if len(set(letters)) != len(letters):
        raise ValueError("Each generator letter may appear only once")
    return "".join(sorted(letters))


def product_word(*groups: str) -> str:
    """Multiply effect words with A^2=B^2=...=I (symmetric difference)."""
    letters = set()
    for group in groups:
        letters.symmetric_difference_update(group)
    return "".join(sorted(letters))


def design_spec(design: str, generator_e: str | None = None,
                generator_f: str | None = None) -> dict:
    """Validate generators and return a canonical, collision-safe design ID.

    Only regular designs of resolution IV or higher are supported. This
    prevents main effects being aliased with two-factor interactions.
    """
    if design == "full":
        if generator_e is not None or generator_f is not None:
            raise ValueError("Full factorial design does not use generators")
        return {"name": "full", "id": "full", "E": None, "F": None,
                "defining": ("",), "resolution": None, "runs": 64}

    if design == "half":
        if generator_e is not None:
            raise ValueError("Half fraction derives F only; do not provide E generator")
        f = normalize_generator(generator_f or "ABCDE", "ABCDE")
        if len(f) < 3:
            raise ValueError("Half-fraction generator needs >=3 base letters "
                             "to preserve resolution IV or higher")
        word = product_word("F", f)
        return {"name": "half", "id": "half" if f == "ABCDE" else f"half_F-{f}",
                "E": None, "F": f, "defining": ("", word),
                "resolution": len(word), "runs": 32}

    if design == "quarter":
        e = normalize_generator(generator_e or "ABC", "ABCD")
        f = normalize_generator(generator_f or "BCD", "ABCD")
        w1 = product_word("E", e)
        w2 = product_word("F", f)
        w3 = product_word(w1, w2)
        resolution = min(map(len, (w1, w2, w3)))
        if resolution < 4:
            raise ValueError(
                f"This quarter fraction has resolution {resolution} (< IV). "
                "Choose two generators of at least three A-D letters whose "
                "products differ in at least two A-D letters."
            )
        return {"name": "quarter", "id": f"quarter_E-{e}_F-{f}",
                "E": e, "F": f, "defining": ("", w1, w2, w3),
                "resolution": resolution, "runs": 16}

    raise ValueError("Design must be 'full', 'half', or 'quarter'")


HALF_RESOLUTION_GENERATORS = {
    4: "ABC",    # I = ABCF  => resolution IV.
    5: "ABCD",   # I = ABCDF => resolution V.
    6: "ABCDE",  # I = ABCDEF => resolution VI.
}


def choose_resolution(design: str, generator_e: str | None = None,
                      generator_f: str | None = None,
                      target_resolution: int | None = None) -> tuple[str | None, str | None, dict]:
    """Resolve requested resolution into generators and validate the actual design.

    A resolution target does NOT modify the alias structure in isolation:
    the defining words produced by the selected generator(s) determine it.
    The 16-run regular quarter fraction of six factors cannot attain V.
    """
    if target_resolution is not None:
        if target_resolution not in (4, 5, 6):
            raise ValueError("Resolution must be IV (4), V (5), or VI (6)")
        if design == "full":
            raise ValueError("A full factorial has no aliasing: no resolution target is needed")
        if design == "quarter" and target_resolution != 4:
            raise ValueError(
                "A regular 2^(6-2) quarter fraction (16 runs) cannot reach "
                "resolution V or VI. Choose the 32-run half fraction or the "
                "64-run full design."
            )
        if design == "half" and generator_f is None:
            generator_f = HALF_RESOLUTION_GENERATORS[target_resolution]

    spec = design_spec(design, generator_e, generator_f)
    if target_resolution is not None and spec["resolution"] != target_resolution:
        raise ValueError(
            f"The chosen generators produce resolution {spec['resolution']}, "
            f"not requested resolution {target_resolution}. Change the generators "
            "or choose Automatic/custom."
        )
    return generator_e, generator_f, spec


def aliases_of(effect: str, spec: dict) -> tuple[str, ...]:
    """Complete regular-design alias class of one factorial effect.

    Multiplication is XOR of letters: AB * ABCE = CE. This is the
    defining-group algebra used in regular fractional factorial designs.
    """
    group = {product_word(effect, word) or "I" for word in spec["defining"]}
    return tuple(sorted(group, key=lambda term: (len(term) if term != "I" else 0, term)))


def alias_report(spec: dict, sizes: tuple[int, int] = (2, 4)) -> str:
    """Readable alias table for the GUI and --show-aliases CLI switch."""
    lines = [f"Design: {spec['id']} — {spec['runs']} treatments/round"]
    lines.append("Coded levels: -1 = low, +1 = high")
    lines.append("")
    lines.append("FACTOR / PHYSICAL SETTINGS")
    for letter, name, low, high in FACTOR_LABELS:
        if letter == "E":
            low, high = f"{sizes[0]} MiB", f"{sizes[1]} MiB"
        lines.append(f"  {letter}: {name}:  -1 => {low};  +1 => {high}")

    lines.append("")
    if spec["name"] == "full":
        lines.extend(("FULL FACTORIAL", "No factorial effects are aliased by the design."))
        return "\n".join(lines)

    lines.append("GENERATORS")
    if spec["E"]:
        lines.append(f"  E = {spec['E']}")
    lines.append(f"  F = {spec['F']}")
    lines.append(f"Resolution: {spec['resolution']} " +
                 ("(IV)" if spec["resolution"] == 4 else
                  "(V)" if spec["resolution"] == 5 else "(VI)"))
    lines.append("Defining relation: " + " = ".join(
        word or "I" for word in spec["defining"]
    ))
    lines.append("")
    lines.append("ALIAS GROUPS INVOLVING MAIN OR TWO-FACTOR EFFECTS")
    lines.append("Each line is one inseparable alias class (including higher orders).")
    effects = list(FACTOR_NAMES) + ["".join(pair) for pair in itertools.combinations(FACTOR_NAMES, 2)]
    seen = set()
    for effect in effects:
        group = aliases_of(effect, spec)
        if group in seen:
            continue
        seen.add(group)
        lines.append("  " + " = ".join(group))
    # The groups above address the effects most commonly interpreted in DOE.
    # Also display the remaining classes so the entire regular-fraction alias
    # structure (including higher-order-only groups) is transparent.
    lines.append("")
    lines.append("REMAINING HIGHER-ORDER ALIAS GROUPS")
    for size in range(3, 7):
        for indices in itertools.combinations(FACTOR_NAMES, size):
            effect = "".join(indices)
            group = aliases_of(effect, spec)
            if group in seen or "I" in group:
                continue  # The defining group containing I was printed above.
            seen.add(group)
            lines.append("  " + " = ".join(group))
    lines.append("")
    lines.append("Effects in the same alias group cannot be identified separately.")
    lines.append("Interpreting an estimated effect requires assumptions about its aliases.")
    return "\n".join(lines)


def treatments(design: str, generator_e: str | None = None,
               generator_f: str | None = None) -> list[tuple[int, ...]]:
    """Build all coded (-1/+1) settings for a validated regular design."""
    spec = design_spec(design, generator_e, generator_f)
    if design == "full":
        return list(itertools.product((-1, +1), repeat=6))

    if design == "half":
        rows = []
        for first_five in itertools.product((-1, +1), repeat=5):
            values = dict(zip("ABCDE", first_five))
            f = math.prod(values[letter] for letter in spec["F"])
            rows.append((*first_five, f))
        return rows

    rows = []
    for first_four in itertools.product((-1, +1), repeat=4):
        values = dict(zip("ABCD", first_four))
        e = math.prod(values[letter] for letter in spec["E"])
        f = math.prod(values[letter] for letter in spec["F"])
        rows.append((*first_four, e, f))
    return rows


def randomized_schedule(machine: str, design: str, rounds: int,
                        generator_e: str | None = None,
                        generator_f: str | None = None) -> list:
    """Randomize each round reproducibly, preserving old full/half seeds."""
    spec = design_spec(design, generator_e, generator_f)
    complete_schedule = []
    for round_number in range(1, rounds + 1):
        round_treatments = treatments(design, generator_e, generator_f).copy()
        seed = f"{GENERATOR_VERSION}:{spec['id']}:{machine}:{round_number}"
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
                   reference_path: Path | None = None, log=print,
                   generator_e: str | None = None,
                   generator_f: str | None = None, on_row=None,
                   on_file=None, target_resolution: int | None = None) -> Path:
    """Coordinate verification, randomization, execution, CSV, and resuming.

    For each machine:
       full+pilot  = 64 observations; full+final  = 64*3 = 192.
       half+pilot  = 32 observations; half+final  = 32*3 = 96.
       quarter+pilot = 16 observations; quarter+final = 16*3 = 48.

    Every completed treatment is flushed to CSV immediately. A later run
    validates and skips completed observations, but never mixes results from
    different factor levels, reference files, generators or compressors.
    """
    if machine not in MACHINES:
        raise ValueError(f"Unknown machine ID: {machine}")
    validate_sizes(sizes)
    if phase not in ("pilot", "final"):
        raise ValueError("Phase must be 'pilot' or 'final'")
    generator_e, generator_f, spec = choose_resolution(
        design, generator_e, generator_f, target_resolution
    )
    log(f"Design: {spec['id']}; resolution: {spec['resolution'] or 'full'}")
    log("Columns: A=compression, B=threads, C=entropy, D=jobs, "
        "E=file size, F=structure, Y=seconds")
    log("Coded factor levels: -1=low, +1=high")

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
    datasets = prepare_all_datasets(sizes, log=log, on_file=on_file)

    # Compare to the independently distributed reference if supplied.
    reference_id = "NONE-PILOT"
    if reference_path is not None:
        reference_id = load_and_verify_reference(reference_path, sizes, datasets)
        log(f"Organizer's reference SHA-256 verified for ALL 24 input files: {reference_id}")

    rounds = 1 if phase == "pilot" else 3
    plan = randomized_schedule(machine, design, rounds, generator_e, generator_f)
    expected_by_position = {
        (round_number, order): levels
        for round_number, order, levels in plan
    }

    filename = f"{machine}_{spec['id']}_{phase}_{sizes[0]}-{sizes[1]}MiB.csv"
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
                        or row["design"] != spec["id"]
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
                    if on_row is not None:
                        on_row(row)  # Show validated existing rows when resuming.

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
                index = (round_number - 1) * spec["runs"] + order
                code = " ".join(f"{factor}={value:+d}" for factor, value in zip(FACTOR_NAMES, levels))
                log(f"Treatment {index}/{len(plan)}: {code} | {key} "
                    f"| A=compression({settings['compression']}) "
                    f"B=threads({settings['threads']}) "
                    f"C=entropy({settings['entropy']}) "
                    f"D=jobs({settings['processes']}) "
                    f"E=size({settings['file_mib']} MiB) "
                    f"F=structure({settings['structure']})")

                seconds = compress_treatment(
                    exe, datasets[key]["directory"], settings
                )

                # Keep both coded and physical factor values for Minitab.
                row = dict(zip(FACTOR_NAMES, levels))
                row.update({
                    "machine": machine,
                    "design": spec["id"],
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
                if on_row is not None:
                    on_row(row)  # Notify GUI only after CSV row is safely written.
                log(f"Completed: {seconds:.3f} seconds")

        log(f"Results: {result_path}")
        return result_path
    finally:
        lock_path.unlink(missing_ok=True)


# =============================================================================
# 13. OPTIONAL GRAPHICAL INTERFACE FOR NON-PROGRAMMER TEAMMATES
# =============================================================================


def gui() -> None:
    """Tkinter GUI with factor mappings, live named columns, and alias preview."""
    import queue
    import threading
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    window = tk.Tk()
    window.title("ININ 6005 — Six-Factor LZMA2 Experiment")
    window.geometry("1190x810")
    window.minsize(920, 620)

    messages = queue.Queue()
    container = ttk.Frame(window, padding=12)
    container.pack(fill="both", expand=True)
    ttk.Label(container, text="LZMA2 — Six-Factor Experiment",
              font=("TkDefaultFont", 15, "bold")).pack(anchor="w")
    ttk.Label(container, text="Y = total seconds to compress three files. "
              "Coded factor levels: -1 = low, +1 = high.").pack(anchor="w", pady=(0, 7))

    machine = tk.StringVar(value="TEST")
    design = tk.StringVar(value="full")
    phase = tk.StringVar(value="pilot")
    small_size = tk.StringVar(value="2")
    large_size = tk.StringVar(value="4")
    half_f = tk.StringVar(value="ABCDE")
    quarter_e = tk.StringVar(value="ABC")
    quarter_f = tk.StringVar(value="BCD")
    resolution_target = tk.StringVar(value="Automatic/custom")
    reference_status = tk.StringVar(
        value="Input status: not verified. MATCH (local) is not organizer verification."
    )
    run_status = tk.StringVar(value="Ready. Inspect factor and alias tabs before starting.")
    executable_path = tk.StringVar(value="")
    reference_path = tk.StringVar(value="")

    top = ttk.Frame(container)
    top.pack(fill="x")
    for column in range(3):
        top.columnconfigure(column, weight=1)
    for index, (title, selected, choices) in enumerate((
        ("Machine ID", machine, MACHINES),
        ("Design (64 / 32 / 16 treatments)", design, ("full", "half", "quarter")),
        ("Phase", phase, ("pilot", "final")),
    )):
        ttk.Label(top, text=title).grid(row=0, column=index, sticky="w")
        ttk.Combobox(top, values=choices, textvariable=selected,
                     state="readonly").grid(row=1, column=index, sticky="ew", padx=(0, 10))

    size_frame = ttk.Frame(container)
    size_frame.pack(fill="x", pady=(7, 3))
    ttk.Label(size_frame, text="E low (MiB)").pack(side="left")
    ttk.Entry(size_frame, width=7, textvariable=small_size).pack(side="left", padx=(4, 15))
    ttk.Label(size_frame, text="E high (MiB)").pack(side="left")
    ttk.Entry(size_frame, width=7, textvariable=large_size).pack(side="left", padx=4)
    ttk.Label(size_frame, text="(Pilot: 2 and 4 MiB)").pack(side="left", padx=14)

    gen_frame = ttk.Frame(container)
    gen_frame.pack(fill="x", pady=(2, 5))
    ttk.Label(gen_frame, text="Target resolution:").pack(side="left", padx=(0, 5))
    resolution_combo = ttk.Combobox(
        gen_frame, textvariable=resolution_target, state="readonly", width=18,
        values=("Automatic/custom", "IV", "V", "VI"),
    )
    resolution_combo.pack(side="left", padx=(0, 12))
    ttk.Label(gen_frame, text="Half: IV/V/VI. Quarter: IV only. Full: no aliasing.").pack(side="left")
    generator_row = ttk.Frame(container)
    generator_row.pack(fill="x", pady=(0, 3))
    half_inputs = ttk.Frame(generator_row)
    ttk.Label(half_inputs, text="Half-fraction generator F =").pack(side="left")
    ttk.Entry(half_inputs, width=10, textvariable=half_f).pack(side="left", padx=5)
    ttk.Label(half_inputs, text="(Default ABCDE gives resolution VI)").pack(side="left")
    quarter_inputs = ttk.Frame(generator_row)
    ttk.Label(quarter_inputs, text="Quarter generators E =").pack(side="left")
    ttk.Entry(quarter_inputs, width=8, textvariable=quarter_e).pack(side="left", padx=4)
    ttk.Label(quarter_inputs, text="F =").pack(side="left")
    ttk.Entry(quarter_inputs, width=8, textvariable=quarter_f).pack(side="left", padx=4)
    ttk.Label(quarter_inputs, text="(Defaults ABC / BCD, resolution IV)").pack(side="left")

    buttons = ttk.Frame(container)
    buttons.pack(fill="x", pady=(2, 4))
    ttk.Button(buttons, text="Choose 7-Zip executable (optional)",
               command=lambda: executable_path.set(filedialog.askopenfilename())).pack(side="left", padx=(0, 8))
    ttk.Button(buttons, text="Choose reference manifest (required for final)",
               command=lambda: reference_path.set(filedialog.askopenfilename())).pack(side="left")
    ttk.Label(container, text="Pilot: one randomized round. Final: three rounds "
              "and an approved reference_manifest.json. Choose generators before collecting data.",
              wraplength=1050).pack(anchor="w", pady=(0, 7))

    notebook = ttk.Notebook(container)
    notebook.pack(fill="both", expand=True)
    design_tab = ttk.Frame(notebook, padding=7)
    inputs_tab = ttk.Frame(notebook, padding=7)
    execution_tab = ttk.Frame(notebook, padding=7)
    log_tab = ttk.Frame(notebook, padding=7)
    notebook.add(design_tab, text="Factor definitions / aliases")
    notebook.add(inputs_tab, text="Input files / SHA-256")
    notebook.add(execution_tab, text="Live measurements / columns")
    notebook.add(log_tab, text="Detailed log")

    # Keep coded and physical values in one column, so reviewers can follow
    # a treatment without having to remember what -1 or +1 represents.
    ttk.Label(execution_tab, text="One row per treatment; labels identify the "
              "actual factors (coded level → physical setting). Validated resumed "
              "rows also appear here.").pack(anchor="w")
    names = ("round", "order", "A", "B", "C", "D", "E", "F", "seconds")
    table_frame = ttk.Frame(execution_tab)
    table_frame.pack(fill="both", expand=True, pady=(4, 5))
    table = ttk.Treeview(table_frame, columns=names, show="headings", height=10)
    headings = {
        "round": "Round", "order": "Order", "A": "A: Compression",
        "B": "B: 7-Zip threads", "C": "C: Entropy", "D": "D: Jobs",
        "E": "E: File size", "F": "F: Structure", "seconds": "Y: Seconds",
    }
    widths = {"round": 55, "order": 55, "A": 120, "B": 120, "C": 145,
              "D": 120, "E": 110, "F": 165, "seconds": 100}
    for col in names:
        table.heading(col, text=headings[col])
        table.column(col, width=widths[col], minwidth=55, stretch=(col in ("C", "F")),
                     anchor="center" if col in ("round", "order", "seconds") else "w")
    vertical = ttk.Scrollbar(table_frame, orient="vertical", command=table.yview)
    horizontal = ttk.Scrollbar(table_frame, orient="horizontal", command=table.xview)
    table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    table.grid(row=0, column=0, sticky="nsew")
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal.grid(row=1, column=0, sticky="ew")
    table_frame.rowconfigure(0, weight=1)
    table_frame.columnconfigure(0, weight=1)

    ttk.Label(log_tab, text="Complete execution log: input hashes, factor labels, "
              "reference verification and errors").pack(anchor="w")
    log_frame = ttk.Frame(log_tab)
    log_frame.pack(fill="both", expand=True)
    log_frame.rowconfigure(0, weight=1)
    log_frame.columnconfigure(0, weight=1)
    log_display = tk.Text(log_frame, state="disabled", wrap="word")
    log_display.grid(row=0, column=0, sticky="nsew")
    log_bar = ttk.Scrollbar(log_frame, orient="vertical", command=log_display.yview)
    log_bar.grid(row=0, column=1, sticky="ns")
    log_display.configure(yscrollcommand=log_bar.set)

    # 24 inputs: 2 file sizes x 2 entropy levels x 2 structures x 3 files.
    # Show full SHA-256 values, never truncated; horizontal scrolling is enabled.
    ttk.Label(inputs_tab, text="24 files across 8 datasets. MATCH (local) "
              "means actual file == local manifest. An organizer's reference "
              "is checked separately for FINAL runs.",
              wraplength=1050).pack(anchor="w", pady=(0, 4))
    ttk.Label(inputs_tab, textvariable=reference_status,
              wraplength=1050).pack(anchor="w", pady=(0, 6))
    file_columns = ("dataset", "filename", "bytes", "entropy", "expected", "actual", "status")
    file_table_frame = ttk.Frame(inputs_tab)
    file_table_frame.pack(fill="both", expand=True)
    file_table_frame.columnconfigure(0, weight=1)
    file_table_frame.rowconfigure(0, weight=1)
    file_table = ttk.Treeview(file_table_frame, columns=file_columns,
                              show="headings", height=12)
    file_headings = (
        ("dataset", "Dataset: E/C/F", 220),
        ("filename", "File", 105),
        ("bytes", "Size (MiB)", 95),
        ("entropy", "Shannon H (bits/byte)", 155),
        ("expected", "SHA-256 expected (local manifest)", 510),
        ("actual", "SHA-256 measured", 510),
        ("status", "Verification", 135),
    )
    for key, heading, width in file_headings:
        file_table.heading(key, text=heading)
        file_table.column(key, width=width, minwidth=60, stretch=False)
    file_table.grid(row=0, column=0, sticky="nsew")
    file_y = ttk.Scrollbar(file_table_frame, orient="vertical", command=file_table.yview)
    file_x = ttk.Scrollbar(file_table_frame, orient="horizontal", command=file_table.xview)
    file_y.grid(row=0, column=1, sticky="ns")
    file_x.grid(row=1, column=0, sticky="ew")
    file_table.configure(yscrollcommand=file_y.set, xscrollcommand=file_x.set)

    ttk.Label(execution_tab, text="CSV column names: " + ", ".join(CSV_COLUMNS),
              wraplength=1080, justify="left").pack(anchor="w", pady=(0, 3))

    ttk.Label(design_tab, text="Full alias class means that the effects are "
              "confounded. Choose generators above and inspect the defining "
              "relation BEFORE running.", wraplength=950).pack(anchor="w", pady=(0, 5))
    alias_frame = ttk.Frame(design_tab)
    alias_frame.pack(fill="both", expand=True)
    alias_text = tk.Text(alias_frame, wrap="none", font="TkFixedFont", state="disabled")
    alias_scroll = ttk.Scrollbar(alias_frame, orient="vertical", command=alias_text.yview)
    alias_text.configure(yscrollcommand=alias_scroll.set)
    alias_text.grid(row=0, column=0, sticky="nsew")
    alias_scroll.grid(row=0, column=1, sticky="ns")
    alias_frame.rowconfigure(0, weight=1)
    alias_frame.columnconfigure(0, weight=1)

    def selected_resolution() -> int | None:
        return {"IV": 4, "V": 5, "VI": 6}.get(resolution_target.get())

    def preset_resolution(_event=None) -> None:
        desired = selected_resolution()
        if design.get() == "half" and desired in HALF_RESOLUTION_GENERATORS:
            half_f.set(HALF_RESOLUTION_GENERATORS[desired])
        show_aliases()

    resolution_combo.bind("<<ComboboxSelected>>", preset_resolution)

    def selected_generators():
        if design.get() == "half":
            return None, half_f.get()
        if design.get() == "quarter":
            return quarter_e.get(), quarter_f.get()
        return None, None

    def show_aliases(*_args) -> None:
        half_inputs.pack_forget()
        quarter_inputs.pack_forget()
        if design.get() == "half":
            half_inputs.pack(anchor="w")
        elif design.get() == "quarter":
            quarter_inputs.pack(anchor="w")
        try:
            e, f = selected_generators()
            _, _, spec = choose_resolution(design.get(), e, f, selected_resolution())
            report = alias_report(spec, (int(small_size.get()), int(large_size.get())))
            if selected_resolution() is None:
                report = "Resolution selector: Automatic/custom; generators determine the actual resolution.\n\n" + report
            else:
                report = f"Requested resolution: {resolution_target.get()} (validated).\n\n" + report
        except ValueError as error:
            report = f"INVALID DESIGN / SETTINGS: {error}"
        alias_text.configure(state="normal")
        alias_text.delete("1.0", "end")
        alias_text.insert("1.0", report)
        alias_text.configure(state="disabled")

    for variable in (design, resolution_target, half_f, quarter_e, quarter_f,
                     small_size, large_size):
        variable.trace_add("write", show_aliases)
    show_aliases()

    def start() -> None:
        try:
            sizes = (int(small_size.get()), int(large_size.get()))
            validate_sizes(sizes)
            e, f = selected_generators()
            _, _, spec = choose_resolution(design.get(), e, f, selected_resolution())
        except ValueError as error:
            messagebox.showerror("Invalid experiment settings", str(error))
            notebook.select(design_tab)
            return

        count = spec["runs"] * (1 if phase.get() == "pilot" else 3)
        if not messagebox.askyesno(
            "Confirm experimental settings",
            f"Design: {spec['id']} ({count} measurements)\n"
            f"Sizes: {sizes[0]}/{sizes[1]} MiB\n"
            "Do not change the design or run other CPU workloads during the experiment."
        ):
            return

        target = selected_resolution()
        selected = (machine.get(), sizes, design.get(), phase.get(),
                    executable_path.get() or None,
                    Path(reference_path.get()) if reference_path.get() else None)
        start_button.config(state="disabled")
        resolution_combo.config(state="disabled")
        for tree in (table, file_table):
            for item in tree.get_children():
                tree.delete(item)
        log_display.configure(state="normal")
        log_display.delete("1.0", "end")
        log_display.configure(state="disabled")
        reference_status.set("Checking 24 inputs against their LOCAL manifests...")
        run_status.set(f"Running {spec['id']}; {count} treatments (including repeats)")
        notebook.select(inputs_tab)

        def worker() -> None:
            try:
                run_experiment(*selected,
                               log=lambda msg: messages.put(("log", msg)),
                               generator_e=e, generator_f=f,
                               target_resolution=target,
                               on_file=lambda record: messages.put(("file", record)),
                               on_row=lambda row: messages.put(("row", row)))
            except Exception as error:
                messages.put(("log", f"ERROR: {error}"))
            finally:
                messages.put(("done", ""))

        threading.Thread(target=worker, daemon=False).start()

    start_button = ttk.Button(container, text="Start / Resume Experiment", command=start)
    start_button.pack(pady=(8, 2))
    ttk.Label(container, textvariable=run_status, wraplength=1070).pack(anchor="w")

    def show_row(row: dict) -> None:
        coded = {letter: int(row[letter]) for letter in FACTOR_NAMES}
        values = (
            row["round"], row["order"],
            f"{coded['A']:+d} → {row['compression']}",
            f"{coded['B']:+d} → {row['threads']}",
            f"{coded['C']:+d} → {row['entropy']}",
            f"{coded['D']:+d} → {row['processes']}",
            f"{coded['E']:+d} → {row['file_mib']} MiB",
            f"{coded['F']:+d} → {row['structure']}",
            f"{float(row['seconds']):.3f}",
        )
        item = table.insert("", "end", values=values)
        table.see(item)

    def update_gui() -> None:
        while not messages.empty():
            kind, payload = messages.get_nowait()
            if kind == "done":
                start_button.config(state="normal")
                resolution_combo.config(state="readonly")
            elif kind == "row":
                show_row(payload)
                run_status.set(f"Displayed {len(table.get_children())} measurements")
                notebook.select(execution_tab)
            elif kind == "file":
                record = payload
                row = (
                    record["dataset"], record["filename"],
                    f"{record['bytes'] / ONE_MIB:g}",
                    f"{record['entropy']:.6f}",
                    record["expected_sha256"], record["sha256"],
                    record["status"],
                )
                file_table.insert("", "end", values=row)
                reference_status.set(
                    f"Locally verified {len(file_table.get_children())}/24 files. "
                    "Organizer reference status appears in Detailed log."
                )
            else:
                if payload.startswith("Organizer's reference SHA-256 verified"):
                    reference_status.set(payload)
                if payload.startswith("Results:"):
                    run_status.set(payload)
                if payload.startswith("ERROR:"):
                    run_status.set(payload)
                    notebook.select(log_tab)
                log_display.configure(state="normal")
                log_display.insert("end", payload + "\n")
                log_display.see("end")
                log_display.configure(state="disabled")
        window.after(150, update_gui)

    def on_close() -> None:
        if str(start_button.cget("state")) == "disabled":
            messagebox.showinfo("Experiment running", "Close after the run completes.")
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
    parser.add_argument("--design", choices=("full", "half", "quarter"), default="full")
    parser.add_argument("--generator-e", help="Quarter fraction E generator using A-D; default ABC")
    parser.add_argument("--generator-f", help="Half F generator using A-E (default ABCDE), "
                        "or quarter F generator using A-D (default BCD)")
    parser.add_argument("--show-aliases", action="store_true",
                        help="Print the alias table and factor definitions without running")
    parser.add_argument("--resolution", choices=("IV", "V", "VI"),
                        help="Target resolution; for half selects F=ABC/ABCD/ABCDE "
                        "unless --generator-f is supplied; quarter supports IV only")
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
    target = {"IV": 4, "V": 5, "VI": 6}.get(args.resolution)
    generator_e, generator_f, spec = choose_resolution(
        args.design, args.generator_e, args.generator_f, target
    )

    if args.show_aliases:
        print(alias_report(spec, sizes))
        return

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
            generator_e=generator_e,
            generator_f=generator_f,
            target_resolution=target,
        )
    else:
        gui()


if __name__ == "__main__":
    main()
