#!/bin/bash
# Build the library target in CCI-MOC/lsvd-rbd. No SPDK target or kernel module.
set -euo pipefail
if [[ $(uname -sm) != 'Linux x86_64' || $(id -u) = 0 ]]; then
    echo 'Run inside an unprivileged x86-64 Linux test guest.' >&2
    exit 1
fi
test -f src/meson.build && test -f src/file_backend.cc
sources=(config file_backend image img_reader liblsvd mkcache nvme objects
         rados_backend shared_read_cache spdk_wrap translate write_cache lsvd_debug)
printf '%s\n' "${sources[@]}" | xargs -P 3 -n 1 bash -ec '
    g++ -std=gnu++23 -O2 -g0 -fPIC -pthread -DLOGLV=3 -include set -c "src/$1.cc" -o "$1.o"
' _
g++ -shared -Wl,-z,defs -pthread -o liblsvd.so "${sources[@]/%/.o}" \
    -lz -lfmt -luring -lrados -luuid -laio
sha256sum liblsvd.so
