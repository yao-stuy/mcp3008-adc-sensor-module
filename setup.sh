#!/bin/sh
# setup.sh — install build/runtime dependencies into a virtualenv.
# Run automatically by `viam module build` / `viam module reload` (meta.json -> build.setup)
# and again as the first step of build.sh.
cd `dirname $0`

# Create a virtual environment to run our code
VENV_NAME="venv"
PYTHON="$VENV_NAME/bin/python"
ENV_ERROR="This module requires Python >=3.10, pip, and virtualenv to be installed."

if ! python3 -m venv $VENV_NAME >/dev/null 2>&1; then
    echo "Failed to create virtualenv."
    if command -v apt-get >/dev/null; then
        echo "Detected Debian/Ubuntu, attempting to install python3-venv automatically."
        SUDO="sudo"
        if ! command -v $SUDO >/dev/null; then
            SUDO=""
        fi
        if ! apt info python3-venv >/dev/null 2>&1; then
            echo "Package info not found, trying apt update"
            $SUDO apt -qq update >/dev/null
        fi
        $SUDO apt install -qqy python3-venv >/dev/null 2>&1
        if ! python3 -m venv $VENV_NAME >/dev/null 2>&1; then
            echo $ENV_ERROR >&2
            exit 1
        fi
    else
        echo $ENV_ERROR >&2
        exit 1
    fi
fi

# remove -U if viam-sdk should not be upgraded whenever possible
# -qq suppresses extraneous output from pip
echo "Virtualenv found/created. Installing/upgrading Python packages..."
if ! [ -f .installed ]; then
    if ! $PYTHON -m pip install -r requirements.txt -Uqq; then
        exit 1
    fi

    # Best-effort: software-SPI backend (lgpio) builds a C extension that needs
    # swig + Python headers. Install them and lgpio if we can, but NEVER fail the
    # build over it — hardware SPI (the default) doesn't use lgpio at all.
    if command -v apt-get >/dev/null 2>&1; then
        SUDO="sudo"
        command -v sudo >/dev/null 2>&1 || SUDO=""
        $SUDO apt-get install -qqy swig python3-dev gcc >/dev/null 2>&1 || true
    fi
    if $PYTHON -m pip install "lgpio>=0.2.2.0" -qq 2>/dev/null; then
        echo "lgpio installed — software SPI available."
    else
        echo "[setup.sh] lgpio unavailable (no swig/toolchain); hardware SPI still works."
    fi

    touch .installed
fi
