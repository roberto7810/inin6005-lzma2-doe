# ININ 6005 — LZMA2 Compression Experiment

Design of Experiments project investigating how compression
settings and file characteristics affect elapsed compression time.

## Experimental Design

Full factorial 2^4 design with four factors:

- A: Compression level (1, 9)
- B: Thread count (1, 4)
- C: File entropy (Low, High)
- D: Concurrent processes (1, 3)

Response variable:

- Total elapsed compression time (seconds)

The experiment uses randomized execution order and supports
multiple repetitions.

## Supported Operating Systems

- Linux
- Windows 11
- macOS

Additional compatibility testing:

- Android through Termux

## Requirements

- Python 3.12
- 7-Zip 26.00 for the main experiment

Windows and macOS installation launchers are included.

## Command-Line Usage

Example:

    python ININ6005_runner_commented.py \
      --cli \
      --machine TEST \
      --size 32 \
      --phase pilot

## Experimental Data

Generated input files and experimental results are stored locally
and excluded from Git version control by default.

## Project Status

Pilot testing and cross-platform validation in progress.
The official experimental protocol has not yet been finalized.
