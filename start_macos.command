#!/bin/bash
# ININ 6005 -- macOS bootstrap for the four-factor experiment.
# Installs Python 3.12/Tkinter via Homebrew, and uses a verified local 7-Zip 26.00.
set -euo pipefail

cd -- "$(dirname -- "$0")"
RUNNER="$(pwd)/ININ6005_runner_commented.py"
if [[ ! -f "$RUNNER" ]]; then
    echo "ERROR: runner missing beside launcher: $RUNNER" >&2
    exit 1
fi

# Reuse Homebrew, whether the Mac has Apple Silicon or Intel.
if [[ -x /opt/homebrew/bin/brew ]]; then
    eval "$(/opt/homebrew/bin/brew shellenv)"
elif [[ -x /usr/local/bin/brew ]]; then
    eval "$(/usr/local/bin/brew shellenv)"
fi

if ! command -v brew >/dev/null 2>&1; then
    echo 'Installing Homebrew. It may request permission, a password, or Command Line Tools.'
    TEMP_BREW_INSTALLER="$(mktemp "${TMPDIR:-/tmp}/inin-brew.XXXXXX")"
    trap 'rm -f "$TEMP_BREW_INSTALLER"' EXIT
    curl --fail --location --show-error --retry 3 \
        'https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh' \
        --output "$TEMP_BREW_INSTALLER"
    /bin/bash "$TEMP_BREW_INSTALLER"
    rm -f "$TEMP_BREW_INSTALLER"
    trap - EXIT

    if [[ -x /opt/homebrew/bin/brew ]]; then
        eval "$(/opt/homebrew/bin/brew shellenv)"
    elif [[ -x /usr/local/bin/brew ]]; then
        eval "$(/usr/local/bin/brew shellenv)"
    else
        echo 'ERROR: Homebrew installation could not be verified.' >&2
        exit 1
    fi
fi

# Both packages are needed: Homebrew keeps Tkinter separate from Python.
echo 'Checking Python 3.12 and Tkinter...'
brew install python@3.12 python-tk@3.12
PYTHON="$(brew --prefix python@3.12)/bin/python3.12"
"$PYTHON" -c 'import sys, tkinter; assert sys.version_info[:2] == (3, 12); print("Python/Tkinter OK")'

# Use the original macOS binary, not a newer Homebrew 7-Zip release.
DEPS="$(pwd)/.inin_deps"
ZIP="$DEPS/7zz"
mkdir -p "$DEPS"

if [[ ! -f "$ZIP" ]]; then
    echo 'Downloading official 7-Zip 26.00 for macOS...'
    TMP_ARCHIVE="$(mktemp "${TMPDIR:-/tmp}/inin-7zip.XXXXXX")"
    trap 'rm -f "$TMP_ARCHIVE"' EXIT
    curl --fail --location --show-error --retry 3 \
        'https://github.com/ip7z/7zip/releases/download/26.00/7z2600-mac.tar.xz' \
        --output "$TMP_ARCHIVE"

    # SHA-256 published by the official 7-Zip GitHub release.
    EXPECTED='8a2ea734b52b2cb7d568f5f13e0a137bea3004b221bdbee53197728a9051c849'
    ACTUAL="$(shasum -a 256 "$TMP_ARCHIVE" | awk '{print $1}')"
    if [[ "$ACTUAL" != "$EXPECTED" ]]; then
        echo 'ERROR: 7-Zip download checksum did not match the official release.' >&2
        exit 1
    fi

    tar -xJf "$TMP_ARCHIVE" -C "$DEPS" 7zz
    chmod 755 "$ZIP"
    rm -f "$TMP_ARCHIVE"
    trap - EXIT
fi

# Reject altered or incompatible binaries before collecting measurements.
if [[ ! -x "$ZIP" ]]; then
    echo "ERROR: 7-Zip isn't executable: $ZIP" >&2
    exit 1
fi
if ! BANNER="$("$ZIP" i)"; then
    echo 'ERROR: 7-Zip could not run on this Mac.' >&2
    exit 1
fi
if [[ "$BANNER" != *'7-Zip'*'26.00'* || "$BANNER" != *'LZMA2'* ]]; then
    echo 'ERROR: 7-Zip is not version 26.00 with LZMA2 support.' >&2
    exit 1
fi

# The runner searches for 7zz on PATH, so prioritize our verified binary.
export PATH="$DEPS:$PATH"
echo "Python: $PYTHON"
echo "7-Zip:  $ZIP"

# CI / noninteractive validation: perform installation checks but do not
# open Tkinter, which requires a logged-in graphical macOS session.
if [[ "${ININ_SETUP_ONLY:-0}" == "1" ]]; then
    echo 'Installer self-test passed (GUI intentionally not launched).'
    exit 0
fi

echo 'Starting the four-factor experiment GUI...'
exec "$PYTHON" "$RUNNER"
