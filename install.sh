#!/bin/bash

# ================================================================= #
# Automated Installation Script - TTMediaBot
# Adjusted for execution from within the bot directory
# ================================================================= #

# Navigating to the parent directory to begin installation
echo "--- Exiting bot directory to configure environment in parent folder ---"
cd ..

echo "--- Detecting package manager and installing dependencies ---"
ARCH=$(uname -m)

# Package mappings and installation based on package manager.
# Audio: FFmpeg decodes the media and the bot sends it straight to TeamTalk, so
# no sound server (PulseAudio) or mpv is installed. alsa-lib is only the runtime
# library the TeamTalk SDK links against.
# FFmpeg and 7-Zip are not in the lists below on purpose: one package that a
# distribution does not have (ffmpeg on Fedora without RPM Fusion, p7zip on
# RHEL without EPEL) would abort the whole install. tools/setup_deps.py installs
# them further down, with a fallback per distribution, and says what to do by hand.
if command -v apt-get &> /dev/null; then
    EXTRA_PACKAGES=""
    if [[ "$ARCH" == "aarch64" || "$ARCH" =~ ^arm ]]; then
        EXTRA_PACKAGES="libportaudio2"
    fi
    sudo apt-get update -y
    sudo apt-get install -y libasound2 python3-venv git python3-pip ca-certificates curl gnupg $EXTRA_PACKAGES


elif command -v dnf &> /dev/null; then
    EXTRA_PACKAGES=""
    if [[ "$ARCH" == "aarch64" || "$ARCH" =~ ^arm ]]; then
        EXTRA_PACKAGES="portaudio"
    fi
    sudo dnf install -y alsa-lib python3 git python3-pip ca-certificates curl gnupg2 $EXTRA_PACKAGES

elif command -v yum &> /dev/null; then
    EXTRA_PACKAGES=""
    if [[ "$ARCH" == "aarch64" || "$ARCH" =~ ^arm ]]; then
        EXTRA_PACKAGES="portaudio"
    fi
    sudo yum install -y epel-release || true
    sudo yum install -y alsa-lib python3 git python3-pip ca-certificates curl gnupg2 $EXTRA_PACKAGES

elif command -v pacman &> /dev/null; then
    EXTRA_PACKAGES=""
    if [[ "$ARCH" == "aarch64" || "$ARCH" =~ ^arm ]]; then
        EXTRA_PACKAGES="portaudio"
    fi
    sudo pacman -Sy --noconfirm alsa-lib python git python-pip ca-certificates curl gnupg $EXTRA_PACKAGES

elif command -v zypper &> /dev/null; then
    EXTRA_PACKAGES=""
    if [[ "$ARCH" == "aarch64" || "$ARCH" =~ ^arm ]]; then
        EXTRA_PACKAGES="portaudio"
    fi
    sudo zypper install -y alsa python3 git python3-pip ca-certificates curl gpg2 $EXTRA_PACKAGES

elif command -v apk &> /dev/null; then
    EXTRA_PACKAGES=""
    if [[ "$ARCH" == "aarch64" || "$ARCH" =~ ^arm ]]; then
        EXTRA_PACKAGES="portaudio"
    fi
    sudo apk add --no-cache alsa-lib python3 git py3-pip ca-certificates curl gnupg $EXTRA_PACKAGES

else
    echo "Error: Unsupported package manager. Please install dependencies manually."
    exit 1
fi

# Python Environment Setup in the parent directory.
# yt-dlp needs Python 3.11 or newer: use the newest one that is installed.
PYTHON_BIN=""
for candidate in python3.15 python3.14 python3.13 python3.12 python3.11 python3; do
    if command -v "$candidate" &> /dev/null \
        && "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        PYTHON_BIN="$candidate"
        break
    fi
done
if [ -z "$PYTHON_BIN" ]; then
    echo "Error: Python 3.11 or newer is required (yt-dlp needs it) and was not found."
    echo "       Install it with your distribution's package manager, then run this script again."
    exit 1
fi
echo "--- Using $($PYTHON_BIN --version) ---"
echo "--- Creating and activating virtual environment (venv) ---"
"$PYTHON_BIN" -m venv venv

# Activate venv for the current script session
source venv/bin/activate

# Return to bot directory to install Python requirements
if [ -d "TTMediaBot" ]; then
    cd TTMediaBot
    echo "--- Installing requirements and specific dependencies within venv ---"
    
    # Ensure pip is up to date inside venv
    pip install --upgrade pip

    # Install project libraries
    pip3 install -r requirements.txt


    # No httpx downgrade here: google-genai needs httpx 0.28.1 or newer, and
    # requirements.txt already installs a matching httpx[http2].

    echo "--- Checking Deno (for yt-dlp), FFmpeg and the TeamTalk 5 SDK library ---"
    python tools/setup_deps.py all --bot-dir "$(pwd)" || {
        echo "WARNING: Deno, FFmpeg and/or the TeamTalk library still need attention (see above)."
        echo "         Fix that, then run: python tools/setup_deps.py all"
    }

    # Final permission adjustment
    echo "--- Applying 775 permissions to files ---"
    git config core.fileMode false 2>/dev/null
    chmod -R 775 .

    echo "---------------------------------------------------------------------"
    echo "INSTALLATION COMPLETED SUCCESSFULLY"
    echo "---------------------------------------------------------------------"
    echo "IMPORTANT INSTRUCTIONS:"
    echo "1. Please configure the 'config.json' file with your server details"
    echo "   and the correct path for your cookies."
    echo ""
    echo "2. The virtual environment (venv) is currently ACTIVE in this session."
    echo ""
    echo "3. If you close this terminal and need to reactivate the environment,"
    echo "   run the following command from the parent directory:"
    echo "   source venv/bin/activate"
    echo "---------------------------------------------------------------------"

    # Maintain the shell in the virtual environment
    exec bash --rcfile <(echo "source ~/.bashrc; source ../venv/bin/activate")

else
    echo "--- Error: TTMediaBot directory not found upon return! ---"
    exit 1
fi
