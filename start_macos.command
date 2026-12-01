#!/bin/bash
# ININ 6005 -- macOS bootstrap for the four-factor experiment.
# Reuse an existing Python 3.12 + Tkinter when possible; otherwise install
# Homebrew Python/Tkinter. Verify a local copy of official 7-Zip 26.00.
# Never overwrite existing Python symlinks or change the user's default Python.
set -euo pipefail

cd -- "$(dirname -- "$0")"
RUNNER="$(pwd)/ININ6005_runner_commented.py"
if [[ ! -f "$RUNNER" ]]; then
    echo "ERROR: runner missing beside launcher: $RUNNER" >&2
    exit 1
fi

DEPS="$(pwd)/.inin_deps"
mkdir -p "$DEPS"

# Test Tkinter without opening a window (works on headless CI too).
python_is_usable() {
    local candidate="$1"
    [[ -x "$candidate" ]] || return 1
    "$candidate" -c 'import sys, tkinter, _tkinter; assert sys.version_info[:2] == (3, 12)' \
        >/dev/null 2>&1
}

# Locate an already working Python. macOS Intel GitHub runners can contain a
# python.org installation that already owns /usr/local/bin/python3.12. Reuse it
# rather than asking Homebrew to replace its symlinks.
find_usable_python() {
    local candidate
    local candidates=(
        /opt/homebrew/opt/python@3.12/bin/python3.12
        /usr/local/opt/python@3.12/bin/python3.12
        /Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12
        /opt/homebrew/bin/python3.12
        /usr/local/bin/python3.12
    )
    if command -v python3.12 >/dev/null 2>&1; then
        candidates+=("$(command -v python3.12)")
    fi
    for candidate in "${candidates[@]}"; do
        if python_is_usable "$candidate"; then
            PYTHON="$candidate"
            return 0
        fi
    done
    return 1
}

# Set up Homebrew only if there is no suitable Python already installed.
ensure_homebrew() {
    if [[ -x /opt/homebrew/bin/brew ]]; then
        eval "$(/opt/homebrew/bin/brew shellenv)"
    elif [[ -x /usr/local/bin/brew ]]; then
        eval "$(/usr/local/bin/brew shellenv)"
    fi
    if command -v brew >/dev/null 2>&1; then
        return 0
    fi

    echo 'Installing Homebrew. It may request permission, a password, or Command Line Tools.'
    local temporary_installer
    temporary_installer="$(mktemp "${TMPDIR:-/tmp}/inin-brew.XXXXXX")"
    # Remove the installer even if the installation fails.
    if ! curl --fail --location --show-error --retry 3 \
        'https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh' \
        --output "$temporary_installer"; then
        rm -f "$temporary_installer"
        echo 'ERROR: Could not download the Homebrew installer.' >&2
        exit 1
    fi
    if ! /bin/bash "$temporary_installer"; then
        rm -f "$temporary_installer"
        echo 'ERROR: Homebrew installation failed.' >&2
        exit 1
    fi
    rm -f "$temporary_installer"

    if [[ -x /opt/homebrew/bin/brew ]]; then
        eval "$(/opt/homebrew/bin/brew shellenv)"
    elif [[ -x /usr/local/bin/brew ]]; then
        eval "$(/usr/local/bin/brew shellenv)"
    else
        echo 'ERROR: Homebrew installation could not be verified.' >&2
        exit 1
    fi
}

PYTHON=""
echo 'Checking for Python 3.12 with Tkinter...'
if find_usable_python; then
    echo "Using existing Python/Tkinter: $PYTHON"
else
    echo 'No working Python 3.12 + Tkinter found; installing with Homebrew...'
    ensure_homebrew

    # Homebrew's Tkinter is a separate formula. Installing this package also
    # ensures that the corresponding Python 3.12 dependency is installed.
    # Do not run `brew link --overwrite`: the user's existing Python belongs
    # to them, and our launcher can use absolute interpreter paths instead.
    if ! brew install python@3.12 python-tk@3.12; then
        echo 'WARNING: Homebrew reported an installation/linking problem.' >&2
        echo 'Checking whether a usable Python was installed anyway...' >&2
    fi
    if ! find_usable_python; then
        echo 'ERROR: No working Python 3.12 + Tkinter is available.' >&2
        echo 'An existing Python installation may conflict with Homebrew linking.' >&2
        echo 'No Python symlinks were overwritten. See the Homebrew output above.' >&2
        exit 1
    fi
fi

# Save the exact interpreter for GitHub Actions; never assume `brew --prefix`
# is the selected Python because it could instead be a python.org installation.
printf '%s\n' "$PYTHON" > "$DEPS/python_path"
"$PYTHON" -c 'import sys, tkinter; print("Python", sys.version.split()[0], "/ Tkinter OK")'

# Use the pinned macOS binary, not an automatically upgraded Homebrew version.
ZIP="$DEPS/7zz"
if [[ ! -f "$ZIP" ]]; then
    echo 'Downloading official 7-Zip 26.00 for macOS...'
    TMP_ARCHIVE="$(mktemp "${TMPDIR:-/tmp}/inin-7zip.XXXXXX")"
    trap 'rm -f "$TMP_ARCHIVE"' EXIT
    curl --fail --location --show-error --retry 3 \
        'https://github.com/ip7z/7zip/releases/download/26.00/7z2600-mac.tar.xz' \
        --output "$TMP_ARCHIVE"

    # Pinned SHA-256 of the official 7-Zip 26.00 macOS release archive.
    EXPECTED='8a2ea734b52b2cb7d568f5f13e0a137bea3004b221bdbee53197728a9051c849'
    ACTUAL="$(shasum -a 256 "$TMP_ARCHIVE" | awk '{print $1}')"
    if [[ "$ACTUAL" != "$EXPECTED" ]]; then
        echo 'ERROR: 7-Zip download checksum did not match the pinned release.' >&2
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

# In CI, validate dependencies without opening a graphical Tk window.
if [[ "${ININ_SETUP_ONLY:-0}" == "1" ]]; then
    echo 'Installer self-test passed (GUI intentionally not launched).'
    exit 0
fi

echo 'Starting the four-factor experiment GUI...'
exec "$PYTHON" "$RUNNER"
