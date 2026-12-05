#!/usr/bin/env bash
set -euo pipefail

TCNG_REPO="${TCNG_REPO:-https://github.com/getoastetar/tidal-connect-ng.git}"
TCNG_BRANCH="${TCNG_BRANCH:-feat/berryaudio-alsa-spkcon}"
BERRYAUDIO_REPO="${BERRYAUDIO_REPO:-https://github.com/getoastetar/berryaudio.git}"
BERRYAUDIO_BRANCH="${BERRYAUDIO_BRANCH:-feat/tidal-connect-ng}"
BERRYAUDIO_DIR="${BERRYAUDIO_DIR:-/home/pi/berryaudio}"
BERRYAUDIO_USER="${BERRYAUDIO_USER:-pi}"

log() {
  echo "[berryaudio-tidal-install] $*"
}

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Please run as root (sudo $0)" >&2
  exit 1
fi

log "Waiting for network connectivity..."
for _ in $(seq 1 60); do
  if getent hosts github.com >/dev/null 2>&1; then
    break
  fi
  sleep 2
done

if ! getent hosts github.com >/dev/null 2>&1; then
  echo "ERROR: Network/DNS unavailable (cannot resolve github.com)." >&2
  exit 1
fi

log "Waiting briefly for NTP clock sync..."
for _ in $(seq 1 15); do
  if [[ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null || echo no)" == "yes" ]]; then
    break
  fi
  sleep 2
done

log "Installing system build dependencies..."
export DEBIAN_FRONTEND=noninteractive
apt-get -o Acquire::Check-Valid-Until=false update
apt-get install -y --no-install-recommends \
  git cmake g++ pkg-config ca-certificates \
  libssl-dev libcurl4-openssl-dev libflac++-dev \
  libavformat-dev libavcodec-dev libavutil-dev libswresample-dev \
  libavahi-compat-libdnssd-dev libasound2-dev libpulse-dev \
  python3-venv python3-pip avahi-daemon

log "Cloning and building tidal-connect-ng ($TCNG_BRANCH)..."
if [[ -d /opt/tidal-connect-ng-src/.git ]]; then
  git -C /opt/tidal-connect-ng-src fetch origin "$TCNG_BRANCH"
  git -C /opt/tidal-connect-ng-src checkout -B "$TCNG_BRANCH" "origin/$TCNG_BRANCH"
else
  rm -rf /opt/tidal-connect-ng-src
  git clone --branch "$TCNG_BRANCH" --depth 1 "$TCNG_REPO" /opt/tidal-connect-ng-src
fi

cmake -S /opt/tidal-connect-ng-src -B /opt/tidal-connect-ng-src/build \
  -DCMAKE_BUILD_TYPE=Release \
  -DTCNG_BUILD_TESTS=OFF
MEM_KB=$(awk '/MemTotal/ {print $2}' /proc/meminfo 2>/dev/null || echo 1048576)
if [[ "$MEM_KB" -lt 1600000 ]]; then
  BUILD_JOBS=1
elif [[ "$MEM_KB" -lt 3200000 ]]; then
  BUILD_JOBS=2
else
  BUILD_JOBS="$(nproc)"
fi
log "Building tidal-connect-ng with -j$BUILD_JOBS (MemTotal=${MEM_KB}kB)..."
cmake --build /opt/tidal-connect-ng-src/build -j"$BUILD_JOBS"
install -m 755 /opt/tidal-connect-ng-src/build/src/tidal-connect-ng /usr/local/bin/tidal-connect-ng

log "Setting up python-tidal for Hi-Res (24-bit/192 kHz)..."
if [[ -d /opt/python-tidal/.git ]]; then
  git -C /opt/python-tidal pull --ff-only || true
else
  rm -rf /opt/python-tidal
  git clone --depth 1 https://github.com/tamland/python-tidal.git /opt/python-tidal
fi

if [[ ! -x /opt/tidal-venv/bin/python ]]; then
  python3 -m venv /opt/tidal-venv
fi
/opt/tidal-venv/bin/pip install --upgrade pip
/opt/tidal-venv/bin/pip install -e /opt/python-tidal

install -d -o "$BERRYAUDIO_USER" -g "$BERRYAUDIO_USER" -m 700 /usr/local/etc/tidal-connect-ng

log "Updating Berryaudio ($BERRYAUDIO_DIR -> $BERRYAUDIO_BRANCH)..."
if [[ ! -d "$BERRYAUDIO_DIR/.git" ]]; then
  mkdir -p "$BERRYAUDIO_DIR"
  git -C "$BERRYAUDIO_DIR" init
fi

CAMILLA_CFG="$BERRYAUDIO_DIR/dsp/camilladsp/configs/camilladsp.yml"
CAMILLA_BAK="/tmp/camilladsp.yml.bak.$$"
if [[ -f "$CAMILLA_CFG" ]]; then
  cp "$CAMILLA_CFG" "$CAMILLA_BAK"
fi

git -C "$BERRYAUDIO_DIR" remote remove tcng-fork 2>/dev/null || true
git -C "$BERRYAUDIO_DIR" remote add tcng-fork "$BERRYAUDIO_REPO"
git -C "$BERRYAUDIO_DIR" fetch tcng-fork "$BERRYAUDIO_BRANCH"
git -C "$BERRYAUDIO_DIR" checkout -f -B "$BERRYAUDIO_BRANCH" "tcng-fork/$BERRYAUDIO_BRANCH"

if [[ -f "$CAMILLA_BAK" ]]; then
  mv "$CAMILLA_BAK" "$CAMILLA_CFG"
fi

python3 "$BERRYAUDIO_DIR/scripts/patch_web_tidal.py" || true
if [[ -x /home/pi/env/bin/pip ]]; then
  /home/pi/env/bin/pip install --no-deps --no-build-isolation -e "$BERRYAUDIO_DIR" >/dev/null 2>&1 || true
fi
chown -R "$BERRYAUDIO_USER:$BERRYAUDIO_USER" "$BERRYAUDIO_DIR" /usr/local/etc/tidal-connect-ng

restarted=0
while IFS= read -r unit; do
  [[ -z "$unit" ]] && continue
  log "Restarting $unit..."
  systemctl restart "$unit" && restarted=1 || true
done < <(systemctl list-unit-files --type=service --no-legend | awk '{print $1}' | grep -i 'berryaudio' || true)

if [[ "$restarted" -eq 0 ]]; then
  log "No berryaudio systemd unit found by name; restarting berryaudio process if running..."
  pkill -f "$BERRYAUDIO_DIR/main.py" || true
fi

log "Installation complete. Open http://$(hostname).local:8080/tidal to upload device.pem, set clientid, and run PKCE login."
