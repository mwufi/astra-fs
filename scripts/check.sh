#!/bin/sh
# Execute from the repository root. Optional suites are enabled explicitly.
set -eu
DRIFT_BIN="${DRIFT_BIN:-$PWD/drift}"
if [ ! -x "$DRIFT_BIN" ]; then
    echo "Build the CLI first with blood build --release -o drift" >&2
    exit 1
fi
export DRIFT_BIN
unset DRIFT_STORE DRIFT_CACHE DRIFT_CACHE_BYTES
sh scripts/demo.sh
python3 scripts/agents_demo.py "$DRIFT_BIN"
python3 tests/test_lab.py
python3 -IB tests/test_lsvd_lab.py
python3 -IB tests/test_lsvd_alternating.py
python3 -IB tests/test_release_version.py
python3 tests/package_linux.py
python3 tests/compat.py
python3 tests/test_agents.py
python3 tests/test_astra_auth.py
python3 tests/test_astra_gateway.py
python3 -IB tests/test_gateway_ranges.py
python3 -IB tests/test_patch_edges.py
python3 -IB tests/test_patch_barriers.py
python3 -IB tests/test_journal_pressure.py
python3 -IB tests/test_patch_receipt.py
python3 -IB tests/test_patch_native.py
python3 -IB tests/test_patch_ranges.py
python3 -IB tests/test_native_package_links.py
python3 -IB tests/test_explicit_mtime.py
python3 -IB tests/test_guarded_import.py
python3 -IB tests/test_verify_folder.py
python3 -IB tests/test_desktop_native_folder.py
python3 -IB tests/test_checkout_portable.py
python3 -IB mac/Local/test_r2_native.py
python3 -IB mac/Local/test_r2_upload.py
python3 -IB tests/test_r2_parallel.py
python3 -IB tests/test_r2_agent.py
python3 -IB tests/test_astra_folder.py
bash tests/import_folder.sh 250
python3 -IB store/test_s3_bridge.py
python3 tests/test_astra_storage_check.py
python3 tests/test_astra_cli.py
python3 -IB tests/test_astra_sync.py
python3 -IB tests/test_astra_live.py
python3 -IB tests/test_astra_mount.py
python3 -IB tests/test_linux_handles.py
python3 -IB tests/test_linux_metadata.py
python3 -IB mac/Drive/test_drive_journal.py
python3 -IB tests/fs_conformance/nfs_retained.py
python3 -IB tests/fs_conformance/nfs_links.py --bin "$DRIFT_BIN"
# Journal recovery and concurrent editors use the same engine on Linux and Mac.
python3 -IB mac/Drive/test_filesystem.py
python3 -IB mac/Drive/test_eject_recovery.py
python3 -IB mac/Drive/test_rename_recovery.py
python3 -IB mac/Local/test_restart.py
python3 -IB tests/test_boat_drives.py
python3 -IB tests/drive_contention.py --bin "$DRIFT_BIN" --clients 3 --rounds 2
ASTRA_BACKUP_MOTO="${DRIFT_TEST_MOTO:-0}" python3 tests/test_astra_backup.py
python3 tests/checkout_plan.py "$DRIFT_BIN"
python3 tests/read_set.py "$DRIFT_BIN"
if [ "${DRIFT_TEST_VIDEO:-0}" = 1 ]; then
    python3 tests/test_astra_video.py
fi
python3 tests/test_promote.py
python3 tests/test_apply.py
python3 tests/test_stream.py
python3 tests/test_selection.py
python3 tests/test_sparse.py
python3 tests/test_cache.py
python3 -IB tests/test_branch_case.py
python3 -m unittest discover -v -s tests -p test_journal.py
python3 -m unittest -v bridges.test_mount
if [ "${DRIFT_TEST_MCP:-0}" = 1 ]; then
    python3 tests/test_mcp.py
fi
if [ "${DRIFT_TEST_DISK:-0}" = 1 ]; then
    sh tests/full_disk.sh
fi
if [ "${DRIFT_TEST_MOTO:-0}" = 1 ]; then
    if [ "${DRIFT_TEST_MCP:-0}" = 1 ]; then
        python3 tests/mcp_s3.py "$DRIFT_BIN"
    fi
    python3 tests/s3_faults.py "$DRIFT_BIN"
    python3 tests/gateway_s3.py "$DRIFT_BIN"
    DRIFT_BIN="$DRIFT_BIN" python3 -IB tests/test_collaborative_edits.py
    if [ "${DRIFT_TEST_FUSE:-0}" = 1 ]; then
        python3 store/s3_test.py "$DRIFT_BIN" --mount
    else
        python3 store/s3_test.py "$DRIFT_BIN"
    fi
fi
if [ "${DRIFT_TEST_FUSE:-0}" = 1 ]; then
    python3 -IB tests/test_fuse_patch_recovery.py
    python3 tests/live_mount.py "$DRIFT_BIN"
    python3 tests/live_recovery.py "$DRIFT_BIN"
    python3 tests/live_posix.py "$DRIFT_BIN"
    python3 tests/live_randomized.py "$DRIFT_BIN"
fi
