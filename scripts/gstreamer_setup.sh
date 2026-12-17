#!/usr/bin/env bash
# Set up the packet simulator's RTSP video (GStreamer) on Ubuntu/Debian,
# including Ubuntu in WSL.
#
#   bash scripts/gstreamer_setup.sh               # everything (uses sudo for apt)
#   bash scripts/gstreamer_setup.sh --packages    # only the apt packages (run as root)
#   bash scripts/gstreamer_setup.sh --python-env  # only uv + the simulator's virtualenv
#
# The apt packages are the ones the Pi's camera server uses
# (team-bath-rov-controls: Laptop_Communication/Setup/provision_pi_camera.sh),
# plus the headers uv needs to build PyGObject.
#
# Set UV_PROJECT_ENVIRONMENT to choose the virtualenv folder. Windows setup
# uses .venv-wsl so WSL doesn't overwrite the Windows .venv.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

PACKAGES=(
    gstreamer1.0-tools
    gstreamer1.0-plugins-base
    gstreamer1.0-plugins-good
    gstreamer1.0-plugins-ugly
    gir1.2-gstreamer-1.0
    gir1.2-gst-rtsp-server-1.0
    python3-gi
    libgirepository-2.0-dev
    libcairo2-dev
    pkg-config
    python3-dev
    build-essential
    curl
)

install_packages() {
    local sudo=""
    if [[ $EUID -ne 0 ]]; then
        sudo="sudo"
    fi
    echo "Installing GStreamer and build packages..."
    $sudo apt-get update
    DEBIAN_FRONTEND=noninteractive $sudo apt-get install -y "${PACKAGES[@]}"
}

setup_python_env() {
    export PATH="$HOME/.local/bin:$PATH"
    if ! command -v uv >/dev/null 2>&1; then
        echo "Installing uv..."
        curl -LsSf https://astral.sh/uv/install.sh | sh
    fi
    echo "Creating the packet simulator's virtualenv${UV_PROJECT_ENVIRONMENT:+ ($UV_PROJECT_ENVIRONMENT)}..."
    cd "$REPO_ROOT/packet-simulator"
    uv sync --python 3.11

    echo "Checking GStreamer..."
    for element in videotestsrc clockoverlay x264enc rtph264pay; do
        gst-inspect-1.0 "$element" >/dev/null || {
            echo "GStreamer element '$element' is missing." >&2
            exit 1
        }
    done
    uv run --python 3.11 python -c "from simulators.rtsp_video_simulator import load_gstreamer; load_gstreamer(); print('GStreamer RTSP server OK')"
}

case "${1:-all}" in
    --packages) install_packages ;;
    --python-env) setup_python_env ;;
    all)
        install_packages
        setup_python_env
        ;;
    *)
        echo "Usage: $0 [--packages | --python-env]" >&2
        exit 2
        ;;
esac
