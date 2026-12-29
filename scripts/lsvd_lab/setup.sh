#!/bin/bash
# Run only in a disposable Boat Ubuntu 24.04 VM after archive verification.
set -euo pipefail
umask 077
test "$(uname -sm)" = 'Linux x86_64' && test "$(id -u)" != 0 || exit 1
sudo -n apt-get -o Dir::Etc::sourcelist=sources.list.d/ubuntu.sources \
  -o Dir::Etc::sourceparts=- -o Acquire::Retries=2 update
sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y \
  libaio-dev librados-dev libboost-dev libfmt-dev liburing-dev uuid-dev zlib1g-dev \
  fuse3 libfuse3-dev gcc g++ python3-venv curl ca-certificates clang
bash baseline/scripts/boat-test.sh --probe

archive=blood-0.0.25-linux-x86_64.tar.gz
digest=0c5e90877eda2a174500dbe02f37b35b0c5e771a7e60919b3eb42cb517fd7e84
mkdir tool
curl -fLsS --retry 2 --max-time 180 --proto '=https' --proto-redir '=https' \
  "https://github.com/anomalyco/blood/releases/download/v0.0.25/$archive" -o "$archive"
printf '%s  %s\n' "$digest" "$archive" | sha256sum -c -
tar -xzf "$archive" -C tool
export PATH="$PWD/tool:$PATH"
python3 -m venv env
env/bin/python -m pip install --disable-pip-version-check --quiet 'mfusepy==3.2.0'
g++ --version
blood --version
for engine in "$@"; do
  (cd "$engine" && BLOOD_CPU=generic BLOOD_HOME="$PWD/../$engine-home" blood build --release -o drift)
  sha256sum "$engine/drift"
done
(cd lsvd && bash ../lsvd_lab/build-lsvd.sh)
