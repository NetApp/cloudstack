#!/usr/bin/env bash
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

# Run ONTAP Marvin integration tests by tag or protocol batch.
# Each test file within a protocol runs sequentially so shared class/igroup
# state is preserved; across protocols (both / all), iSCSI and NFS3 run
# concurrently by default (disable with --serial or PARALLEL_PROTOCOLS=false).
#
# Usage (from cloudstack repo root):
#   bash test/integration/plugins/ontap/run_tests.sh                 # setup + (iscsi || nfs3)
#   bash test/integration/plugins/ontap/run_tests.sh iscsi           # all iSCSI suites
#   bash test/integration/plugins/ontap/run_tests.sh nfs3            # all NFS3 suites
#   bash test/integration/plugins/ontap/run_tests.sh both            # iscsi || nfs3 concurrently
#   bash test/integration/plugins/ontap/run_tests.sh --serial both   # iscsi then nfs3 serially
#   bash test/integration/plugins/ontap/run_tests.sh migration       # setup + ordered migration suites
#   bash test/integration/plugins/ontap/run_tests.sh asup            # ASUP telemetry (nightly; not presubmit)
#   bash test/integration/plugins/ontap/run_tests.sh nfs3_workflow   # single suite

SCRIPT_PATH="${BASH_SOURCE[0]}"
ONTAP_DIR=test/integration/plugins/ontap
CFG=${ONTAP_DIR}/ontap.cfg
RESULTS_BASE=${ONTAP_DIR}/results
AGGREGATE=${ONTAP_DIR}/aggregate_results.py
NOSE_RUNNER=${ONTAP_DIR}/nose_compat.py
ONTAP_PREREQS=${ONTAP_DIR}/check_ontap_prereqs.py
export PYTHONPATH=${ONTAP_DIR}:${PYTHONPATH:-}
export PYTHONUNBUFFERED=1

PARALLEL_PROTOCOLS="${PARALLEL_PROTOCOLS:-true}"
RESULTS_PARENT_DIR="${RESULTS_PARENT_DIR:-}"
FILTER="all"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --parallel)
            PARALLEL_PROTOCOLS="true"
            shift
            ;;
        --serial)
            PARALLEL_PROTOCOLS="false"
            shift
            ;;
        --parent-dir)
            RESULTS_PARENT_DIR="${2:?--parent-dir requires a path}"
            shift 2
            ;;
        *)
            FILTER="$1"
            shift
            ;;
    esac
done

if [[ -x ${ONTAP_DIR}/.venv/bin/python ]]; then
    PYTHON=${ONTAP_DIR}/.venv/bin/python
else
    PYTHON=python3
fi

PASS=0
FAIL=0
SKIP=0
SUMMARY_FILE=$(mktemp)
BATCH_SUMMARY=""
BATCH_FAIL=0
GLOBAL_BATCH_FAIL=0
RUN_DIR=""
BATCH_PROTOCOL=""
BATCH_START=""
SUITE_RC_FILE=$(mktemp)

trap 'rm -f "$SUMMARY_FILE" "$SUITE_RC_FILE"; [[ -n "$BATCH_SUMMARY" && -f "$BATCH_SUMMARY" ]] && rm -f "$BATCH_SUMMARY"' EXIT

# ---------------------------------------------------------------------------
# Protocol suite definitions (label|tag|file)
# Order: pool lifecycle → with volumes → volume lifecycle → zone → VM last
# ---------------------------------------------------------------------------

ISCSI_SUITES=(
    "iSCSI pool lifecycle|iscsi_workflow|${ONTAP_DIR}/iscsi/pool/test_pool_lifecycle.py"
    "iSCSI pool with volumes|iscsi_with_volumes|${ONTAP_DIR}/iscsi/pool/test_pool_with_volumes.py"
    "iSCSI volume lifecycle|iscsi_volume|${ONTAP_DIR}/iscsi/volume/test_volume_lifecycle.py"
    "iSCSI QoS offerings|iscsi_qos|${ONTAP_DIR}/iscsi/qos/test_qos_offerings.py"
    "iSCSI zone-scoped pool|iscsi_zone_pool|${ONTAP_DIR}/iscsi/pool/test_zone_scoped_pool.py"
    "iSCSI VM volume workflow|iscsi_vm_workflow|${ONTAP_DIR}/iscsi/instance/test_vm_volume_attach.py"
    "iSCSI snapshot to volume|iscsi_snapshot_to_volume|${ONTAP_DIR}/iscsi/volume/test_snapshot_to_volume.py"
    "iSCSI snapshot to template|iscsi_snapshot_to_template|${ONTAP_DIR}/iscsi/template/test_snapshot_to_template.py"
    "iSCSI template cache negative|iscsi_template_cache_negative|${ONTAP_DIR}/iscsi/template/test_template_cache_negative.py"
)

NFS3_SUITES=(
    "NFS3 pool lifecycle|nfs3_workflow|${ONTAP_DIR}/nfs3/pool/test_pool_lifecycle.py"
    "NFS3 pool with volumes|nfs3_with_volumes|${ONTAP_DIR}/nfs3/pool/test_pool_with_volumes.py"
    "NFS3 volume lifecycle|nfs3_volume|${ONTAP_DIR}/nfs3/volume/test_volume_lifecycle.py"
    "NFS3 QoS offerings|nfs3_qos|${ONTAP_DIR}/nfs3/qos/test_qos_offerings.py"
    "NFS3 zone-scoped pool|zone_pool|${ONTAP_DIR}/nfs3/pool/test_zone_scoped_pool.py"
    "NFS3 VM volume attach|vm_volume_workflow|${ONTAP_DIR}/nfs3/instance/test_vm_volume_attach.py"
    "NFS3 snapshot to volume|nfs3_snapshot_to_volume|${ONTAP_DIR}/nfs3/volume/test_snapshot_to_volume.py"
    "NFS3 snapshot to template|nfs3_snapshot_to_template|${ONTAP_DIR}/nfs3/template/test_snapshot_to_template.py"
    "NFS3 template cache negative|nfs3_template_cache_negative|${ONTAP_DIR}/nfs3/template/test_template_cache_negative.py"
)

MIGRATION_SUITES=(
    "Live VM with storage migration|live_storage|${ONTAP_DIR}/migration/test_01_live_vm_with_storage_migration.py"
    "Stopped VM storage migration|stopped_vm|${ONTAP_DIR}/migration/test_02_stopped_vm_storage_migration.py"
    "Volume migration|volume_migration|${ONTAP_DIR}/migration/test_03_volume_migration.py"
    "Compute-only live migration|compute_only|${ONTAP_DIR}/migration/test_04_compute_only_migration.py"
)

ASUP_SUITES=(
    "ONTAP ASUP telemetry|asup|${ONTAP_DIR}/asup/test_asup_telemetry.py"
)

record_results() {
    local tag="$1"
    local label="$2"
    local results_file="$3"
    local dest="${4:-$SUMMARY_FILE}"
    $PYTHON -c "
import re, sys
tag, label, path = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, encoding='utf-8') as fh:
    for line in fh:
        line = line.rstrip('\n')
        m = re.search(r'TestName: (\S+) \| Status : (\S+)', line)
        if m:
            print('%s\t%s\t%s\t%s\t' % (tag, label, m.group(1), m.group(2)))
            continue
        m = re.match(r'(.+?) \.\.\. SKIP: (.+)$', line)
        if m:
            name = m.group(1).strip()
            if len(name) > 72:
                name = name[:69] + '...'
            detail = m.group(2).strip()
            if len(detail) > 120:
                detail = detail[:117] + '...'
            print('%s\t%s\t%s\tSKIP\t%s' % (tag, label, name, detail))
" "$tag" "$label" "$results_file" >> "$dest"
}

print_final_summary() {
    echo ""
    echo "================================================================"
    echo "  TEST SUMMARY"
    echo "================================================================"
    $PYTHON "$AGGREGATE" --out-dir "$(mktemp -d)" --summary-tsv "$SUMMARY_FILE" --print 2>/dev/null \
        | sed -n '/TEST SUMMARY/,$p' | tail -n +2
}

init_batch() {
    local protocol="$1"
    local parent_dir="${2:-${RESULTS_PARENT_DIR:-}}"

    BATCH_PROTOCOL="$protocol"
    BATCH_START=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
    BATCH_FAIL=0
    local stamp
    stamp=$(date +"%Y%m%d-%H%M%S")

    if [[ -n "$parent_dir" ]]; then
        RUN_DIR="${parent_dir}/${protocol}"
    else
        RUN_DIR="${RESULTS_BASE}/${stamp}-${protocol}"
    fi

    mkdir -p "${RUN_DIR}/suites"
    : > "$SUITE_RC_FILE"
    BATCH_SUMMARY=$(mktemp)

    if [[ -z "$parent_dir" ]]; then
        ln -sfn "$(basename "$RUN_DIR")" "${RESULTS_BASE}/latest-${protocol}"
    fi

    echo ""
    echo "################################################################"
    echo "  Protocol batch: $(echo "$protocol" | tr '[:lower:]' '[:upper:]')"
    echo "  Results: ${RUN_DIR}"
    echo "################################################################"
}

finalize_batch() {
    local batch_meta batch_summary
    batch_summary=$(mktemp)
    $PYTHON -c "
import json, sys
from datetime import datetime, timezone
run_dir, protocol, start, rc_file = sys.argv[1:5]
suites = []
try:
    with open(rc_file) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            tag, label, rc = line.split('\t', 2)
            suites.append({'tag': tag, 'label': label, 'exitCode': int(rc)})
except (IOError, OSError):
    pass
meta = {
    'protocol': protocol,
    'startedAt': start,
    'finishedAt': datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
    'resultsDir': run_dir,
    'suites': suites,
}
with open(run_dir + '/run.meta.json', 'w') as fh:
    json.dump(meta, fh, indent=2)
    fh.write('\n')
print(json.dumps(meta))
" "$RUN_DIR" "$BATCH_PROTOCOL" "$BATCH_START" "$SUITE_RC_FILE" > "$batch_summary"

    $PYTHON "$AGGREGATE" \
        --out-dir "$RUN_DIR" \
        --summary-tsv "$BATCH_SUMMARY" \
        --meta-json "$batch_summary" \
        --print

    cat "$BATCH_SUMMARY" >> "$SUMMARY_FILE"

    if [[ "$BATCH_FAIL" -ne 0 ]]; then
        echo "  Batch ${BATCH_PROTOCOL}: FAILED (see ${RUN_DIR}/summary.txt)"
    else
        echo "  Batch ${BATCH_PROTOCOL}: all suites passed"
    fi
    echo "  Artifacts: ${RUN_DIR}/summary.json"

    rm -f "$batch_summary" "$BATCH_SUMMARY"
    BATCH_SUMMARY=""
}

copy_suite_logs() {
    local tag="$1"
    local log_folder="$2"
    local stdout_file="$3"

    local dest="${RUN_DIR}/suites/${tag}"
    mkdir -p "$dest"

    if [[ -f "$stdout_file" ]]; then
        cp "$stdout_file" "${dest}/stdout.log"
    fi
    if [[ -n "$log_folder" && -d "$log_folder" ]]; then
        [[ -f "${log_folder}/results.txt" ]] && cp "${log_folder}/results.txt" "${dest}/"
        [[ -f "${log_folder}/runinfo.txt" ]] && cp "${log_folder}/runinfo.txt" "${dest}/"
    fi
}

should_run_tag() {
    local tag="$1"

    case "$FILTER" in
        all)
            [[ "$tag" != "cleanup_zone" ]]
            ;;
        both)
            [[ "$tag" != "setup_zone" && "$tag" != "cleanup_zone" ]]
            ;;
        iscsi)
            [[ "$tag" == iscsi_* ]]
            ;;
        nfs3)
            [[ "$tag" == nfs3_* || "$tag" == "zone_pool" || "$tag" == "vm_volume_workflow" ]]
            ;;
        migration)
            [[ "$tag" == "setup_zone" || "$tag" == "live_storage" ||
                "$tag" == "stopped_vm" || "$tag" == "volume_migration" ||
                "$tag" == "compute_only" ]]
            ;;
        asup)
            [[ "$tag" == "asup" ]]
            ;;
        *)
            [[ "$FILTER" == "$tag" ]]
            ;;
    esac
}

run_group() {
    local label="$1"
    local tag="$2"
    local file="$3"

    if ! should_run_tag "$tag"; then
        return 0
    fi

    echo ""
    echo "================================================================"
    echo "  ${label}  (tag: ${tag})"
    echo "================================================================"

    local out tmpout rc log_folder record_dest
    tmpout=$(mktemp)
    if [[ -n "$BATCH_SUMMARY" ]]; then
        record_dest="$BATCH_SUMMARY"
    else
        record_dest="$SUMMARY_FILE"
    fi

    set +e
    local attempt
    for attempt in 1 2 3; do
        : > "$tmpout"
        $PYTHON "$NOSE_RUNNER" --with-marvin --marvin-config="$CFG" "$file" -a "tags=${tag}" -v -s 2>&1 | tee "$tmpout"
        rc=${PIPESTATUS[0]}
        if grep -q "Marvin Init Failed" "$tmpout" && [[ "$attempt" -lt 3 ]]; then
            echo "  Marvin init failed on attempt ${attempt}; retrying in 5s..."
            sleep 5
            continue
        fi
        break
    done
    set -e
    out=$(cat "$tmpout")

    log_folder=$(echo "$out" | grep "Final results are now copied to" | sed 's/.*copied to: //; s/ ===.*//' | tr -d '[:space:]')
    log_folder=$($PYTHON -c "import os; print(os.path.realpath('$log_folder'))" 2>/dev/null || echo "")

    if [[ -n "$RUN_DIR" ]]; then
        copy_suite_logs "$tag" "$log_folder" "$tmpout"
        printf '%s\t%s\t%d\n' "$tag" "$label" "$rc" >> "$SUITE_RC_FILE"
    fi

    if [[ -n "$log_folder" && -f "${log_folder}/results.txt" ]]; then
        local suite_pass suite_fail suite_skip
        record_results "$tag" "$label" "${log_folder}/results.txt" "$record_dest"
        while IFS= read -r line; do
            echo "  $line"
        done < <(grep "TestName.*Status" "${log_folder}/results.txt" | grep -v "^===")
        suite_pass=$(grep -c "Status : SUCCESS" "${log_folder}/results.txt" 2>/dev/null | tr -d '[:space:]' || echo 0)
        suite_fail=$(grep -E "Status : FAIL|Status : EXCEPTION" "${log_folder}/results.txt" 2>/dev/null | wc -l | tr -d '[:space:]' || echo 0)
        suite_skip=$(grep -c "\.\.\. SKIP:" "${log_folder}/results.txt" 2>/dev/null | tr -d '[:space:]' || echo 0)
        PASS=$((PASS + suite_pass))
        FAIL=$((FAIL + suite_fail))
        SKIP=$((SKIP + suite_skip))
        echo "  -> ${suite_pass} passed, ${suite_fail} failed, ${suite_skip} skipped"
    else
        echo "$out" | grep -E "ERROR|Exception|failed" | head -5
        echo "  [could not read results — log folder: ${log_folder:-not found}]"
        printf '%s\t%s\t%s\tFAIL\t%s\n' "$tag" "$label" "(suite)" "results not found" >> "$record_dest"
        FAIL=$((FAIL + 1))
    fi

    rm -f "$tmpout"

    if [[ "$rc" -ne 0 ]]; then
        BATCH_FAIL=$((BATCH_FAIL + 1))
        GLOBAL_BATCH_FAIL=$((GLOBAL_BATCH_FAIL + 1))
    fi
    return 0
}

run_iscsi_suites() {
    local entry label tag file
    for entry in "${ISCSI_SUITES[@]}"; do
        IFS='|' read -r label tag file <<< "$entry"
        run_group "$label" "$tag" "$file"
    done
}

run_nfs3_suites() {
    local entry label tag file
    for entry in "${NFS3_SUITES[@]}"; do
        IFS='|' read -r label tag file <<< "$entry"
        run_group "$label" "$tag" "$file"
    done
}

check_ontap_prereqs() {
    local protocol="$1"
    echo "==> Checking ONTAP ${protocol} prerequisites"
    $PYTHON "$ONTAP_PREREQS" "$CFG" "$protocol"
}

run_migration_suites() {
    local entry label tag file index
    for index in "${!MIGRATION_SUITES[@]}"; do
        entry="${MIGRATION_SUITES[$index]}"
        IFS='|' read -r label tag file <<< "$entry"
        # Every suite removes what it created when its last case ends, so
        # nothing is carried over to the next suite.
        run_group "$label" "$tag" "$file"
    done
}

run_protocol_batch() {
    local protocol="$1"
    local parent_dir="${2:-}"

    check_ontap_prereqs "$protocol"
    init_batch "$protocol" "$parent_dir"

    case "$protocol" in
        iscsi) run_iscsi_suites ;;
        nfs3)  run_nfs3_suites ;;
        *)
            echo "Unknown protocol: $protocol" >&2
            return 1
            ;;
    esac

    finalize_batch
}

run_migration_batch() {
    local parent_dir="${1:-}"
    init_batch "migration" "$parent_dir"
    run_migration_suites
    finalize_batch
}

run_asup_suites() {
    local entry label tag file
    for entry in "${ASUP_SUITES[@]}"; do
        IFS='|' read -r label tag file <<< "$entry"
        run_group "$label" "$tag" "$file"
    done
}

run_asup_batch() {
    local parent_dir="${1:-}"
    init_batch "asup" "$parent_dir"
    run_asup_suites
    finalize_batch
}

run_single_suite_by_tag() {
    local want_tag="$1"
    local entry label tag file
    for entry in "${ISCSI_SUITES[@]}" "${NFS3_SUITES[@]}" "${MIGRATION_SUITES[@]}" "${ASUP_SUITES[@]}"; do
        IFS='|' read -r label tag file <<< "$entry"
        if [[ "$tag" == "$want_tag" ]]; then
            if [[ "$want_tag" == iscsi_* ]]; then
                check_ontap_prereqs iscsi
            elif [[ "$want_tag" == "asup" ]]; then
                check_ontap_prereqs both
            else
                check_ontap_prereqs nfs3
            fi
            run_group "$label" "$tag" "$file"
            return 0
        fi
    done
    return 1
}

write_combined_both_summary() {
    local both_dir="$1"
    local mode="${2:-serial}"
    $PYTHON "$AGGREGATE" \
        --out-dir "$both_dir" \
        --summary-tsv "$SUMMARY_FILE" \
        --meta-json "{\"filter\":\"both\",\"mode\":\"${mode}\",\"resultsDir\":\"${both_dir}\"}" \
        --print
}

run_child_protocol_lane() {
    local protocol="$1"
    local both_dir="$2"
    local lane_log="${both_dir}/${protocol}.log"

    set +e
    RESULTS_PARENT_DIR="$both_dir" bash "$SCRIPT_PATH" "$protocol" \
        2>&1 | tee "$lane_log" \
        | awk -v prefix="[${protocol}]" '{ print prefix " " $0; fflush() }'
    local rc="${PIPESTATUS[0]}"
    set -e
    return "$rc"
}

merge_child_protocol_results() {
    local protocol="$1"
    local both_dir="$2"
    local child_rc="$3"
    local proto_dir="${both_dir}/${protocol}"
    local proto_tsv="${proto_dir}/summary.tsv"
    local proto_json="${proto_dir}/summary.json"

    if [[ -f "$proto_tsv" ]]; then
        cat "$proto_tsv" >> "$SUMMARY_FILE"
    fi

    if [[ -f "$proto_json" ]]; then
        local counts p_cnt f_cnt s_cnt
        counts=$($PYTHON -c "
import json, sys
with open(sys.argv[1], encoding='utf-8') as fh:
    totals = json.load(fh).get('totals', {})
print('%d %d %d' % (
    int(totals.get('passed', 0)),
    int(totals.get('failed', 0)),
    int(totals.get('skipped', 0)),
))
" "$proto_json")
        read -r p_cnt f_cnt s_cnt <<< "$counts"
        PASS=$((PASS + p_cnt))
        FAIL=$((FAIL + f_cnt))
        SKIP=$((SKIP + s_cnt))
    elif [[ "$child_rc" -ne 0 ]]; then
        printf '%s\t%s\t%s\tFAIL\t%s\n' \
            "$protocol" "${protocol} batch" "(prereqs/init)" \
            "protocol lane exited with code ${child_rc}" >> "$SUMMARY_FILE"
        FAIL=$((FAIL + 1))
    fi

    if [[ "$child_rc" -ne 0 ]]; then
        GLOBAL_BATCH_FAIL=$((GLOBAL_BATCH_FAIL + 1))
    fi
}

run_both_batches() {
    local both_dir="$1"
    local include_migration="${2:-false}"
    local include_asup="${3:-false}"
    local mode

    if [[ "${PARALLEL_PROTOCOLS}" == "true" ]]; then
        mode="parallel"
        echo ""
        echo "================================================================"
        echo "  Running iSCSI and NFS3 protocol batches CONCURRENTLY"
        echo "  Combined results: ${both_dir}"
        echo "================================================================"

        run_child_protocol_lane iscsi "$both_dir" &
        local iscsi_pid=$!
        sleep 1
        run_child_protocol_lane nfs3 "$both_dir" &
        local nfs3_pid=$!

        local iscsi_rc=0 nfs3_rc=0
        set +e
        wait "$iscsi_pid" || iscsi_rc=$?
        wait "$nfs3_pid" || nfs3_rc=$?
        set -e

        merge_child_protocol_results iscsi "$both_dir" "$iscsi_rc"
        merge_child_protocol_results nfs3 "$both_dir" "$nfs3_rc"
    else
        mode="serial"
        run_protocol_batch iscsi "$both_dir"
        run_protocol_batch nfs3 "$both_dir"
    fi

    # Migration suites run after both protocol lanes (as on main), and before
    # the combined summary so they are included in it.
    if [[ "$include_migration" == "true" ]]; then
        run_migration_batch "$both_dir"
    fi
    if [[ "$include_asup" == "true" ]]; then
        run_asup_batch "$both_dir"
    fi
    write_combined_both_summary "$both_dir" "$mode"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

mkdir -p "$RESULTS_BASE"

case "$FILTER" in
    all)
        run_group "Advanced zone setup" "setup_zone" \
            "${ONTAP_DIR}/zone_setup/test_setup_zone.py"
        if [[ "$FAIL" -ne 0 || "$GLOBAL_BATCH_FAIL" -ne 0 ]]; then
            print_final_summary
            echo "Zone setup failed; protocol suites cannot run" >&2
            exit 1
        fi

        BOTH_DIR="${RESULTS_BASE}/$(date +"%Y%m%d-%H%M%S")-both"
        mkdir -p "$BOTH_DIR"
        ln -sfn "$(basename "$BOTH_DIR")" "${RESULTS_BASE}/latest-both"

        run_both_batches "$BOTH_DIR" true true
        ;;
    both)
        BOTH_DIR="${RESULTS_BASE}/$(date +"%Y%m%d-%H%M%S")-both"
        mkdir -p "$BOTH_DIR"
        ln -sfn "$(basename "$BOTH_DIR")" "${RESULTS_BASE}/latest-both"

        run_both_batches "$BOTH_DIR"
        ;;
    iscsi)
        run_protocol_batch iscsi "${RESULTS_PARENT_DIR:-}"
        ;;
    nfs3)
        run_protocol_batch nfs3 "${RESULTS_PARENT_DIR:-}"
        ;;
    migration)
        run_group "Advanced zone setup" "setup_zone" \
            "${ONTAP_DIR}/zone_setup/test_setup_zone.py"
        run_migration_batch
        ;;
    asup)
        check_ontap_prereqs both
        run_asup_batch
        ;;
    setup_zone)
        run_group "Advanced zone setup" "setup_zone" \
            "${ONTAP_DIR}/zone_setup/test_setup_zone.py"
        print_final_summary
        ;;
    cleanup_zone)
        run_group "Advanced zone cleanup" "cleanup_zone" \
            "${ONTAP_DIR}/zone_setup/test_cleanup_zone.py"
        print_final_summary
        ;;
    *)
        if run_single_suite_by_tag "$FILTER"; then
            print_final_summary
        else
            echo "Unknown filter: $FILTER" >&2
            echo "Use: all | both | iscsi | nfs3 | migration | asup | setup_zone | cleanup_zone | <suite_tag>" >&2
            exit 1
        fi
        ;;
esac

echo ""
echo "================================================================"
echo "  GRAND TOTAL: ${PASS} passed, ${FAIL} failed, ${SKIP} skipped"
echo "================================================================"

[[ "$FAIL" -eq 0 && "$GLOBAL_BATCH_FAIL" -eq 0 ]]
