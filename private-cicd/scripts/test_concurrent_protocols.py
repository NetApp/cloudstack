#!/usr/bin/env python3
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

"""Regression tests for concurrent iSCSI || NFS3 execution and protocol isolation."""

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parents[1]
ONTAP_DIR = REPO_ROOT / "test" / "integration" / "plugins" / "ontap"


def load_script_module(module_name, filename):
    spec = importlib.util.spec_from_file_location(
        module_name, SCRIPTS_DIR / filename
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


report_mod = load_script_module(
    "generate_presubmit_report", "generate-presubmit-report.py"
)


def _install_fake_marvin_modules():
    """Build lightweight stub modules so ONTAP test helpers import without Marvin."""
    stubs = {}

    def make_pkg(name):
        mod = types.ModuleType(name)
        mod.__path__ = []
        stubs[name] = mod
        return mod

    make_pkg("marvin")
    api_pkg = make_pkg("marvin.cloudstackAPI")
    for sub in (
        "cancelStorageMaintenance",
        "createNetwork",
        "createServiceOffering",
        "createStoragePool",
        "createVolume",
        "deleteNetwork",
        "deleteServiceOffering",
        "deleteStoragePool",
        "deleteVolume",
        "deployVirtualMachine",
        "destroyRouter",
        "destroyVirtualMachine",
        "destroyVolume",
        "detachVolume",
        "enableStorageMaintenance",
        "listDiskOfferings",
        "listHosts",
        "listNetworkOfferings",
        "listNetworks",
        "listRouters",
        "listServiceOfferings",
        "listStoragePools",
        "listTemplates",
        "listVirtualMachines",
        "listVolumes",
        "resizeVolume",
        "startRouter",
        "startVirtualMachine",
        "stopVirtualMachine",
        "updateServiceOffering",
        "updateStoragePool",
    ):
        sub_mod = types.ModuleType(f"marvin.cloudstackAPI.{sub}")
        cmd_cls = type(f"{sub}Cmd", (), {})
        setattr(sub_mod, f"{sub}Cmd", cmd_cls)
        setattr(api_pkg, sub, sub_mod)
        stubs[f"marvin.cloudstackAPI.{sub}"] = sub_mod

    exc_mod = types.ModuleType("marvin.cloudstackException")
    exc_mod.CloudstackAPIException = type("CloudstackAPIException", (Exception,), {})
    stubs["marvin.cloudstackException"] = exc_mod

    tc_mod = types.ModuleType("marvin.cloudstackTestCase")
    tc_mod.cloudstackTestCase = type("cloudstackTestCase", (unittest.TestCase,), {})
    stubs["marvin.cloudstackTestCase"] = tc_mod

    jh_mod = types.ModuleType("marvin.jsonHelper")
    jh_mod.jsonDump = types.SimpleNamespace(dump=lambda x: x)
    stubs["marvin.jsonHelper"] = jh_mod

    make_pkg("marvin.lib")
    base_mod = types.ModuleType("marvin.lib.base")
    for cls_name in ("Account", "DiskOffering", "ServiceOffering", "StoragePool"):
        setattr(base_mod, cls_name, type(cls_name, (), {}))
    stubs["marvin.lib.base"] = base_mod

    common_mod = types.ModuleType("marvin.lib.common")
    for fn_name in ("get_domain", "get_zone", "list_clusters", "list_storage_pools"):
        setattr(common_mod, fn_name, lambda *a, **kw: [])
    stubs["marvin.lib.common"] = common_mod

    utils_mod = types.ModuleType("marvin.lib.utils")
    utils_mod.cleanup_resources = lambda *a, **kw: None
    stubs["marvin.lib.utils"] = utils_mod

    ssh_mod = types.ModuleType("marvin.sshClient")
    ssh_mod.SshClient = type("SshClient", (), {})
    stubs["marvin.sshClient"] = ssh_mod

    nose_pkg = make_pkg("nose")
    nose_plugins = make_pkg("nose.plugins")
    attrib_mod = types.ModuleType("nose.plugins.attrib")
    attrib_mod.attr = lambda *a, **kw: (lambda f: f)
    nose_pkg.plugins = nose_plugins
    nose_plugins.attrib = attrib_mod
    stubs["nose.plugins.attrib"] = attrib_mod

    for opt in ("requests", "urllib3"):
        if opt not in sys.modules:
            opt_mod = types.ModuleType(opt)
            opt_mod.disable_warnings = lambda *a, **kw: None
            opt_mod.exceptions = types.SimpleNamespace(
                InsecureRequestWarning=Warning
            )
            stubs[opt] = opt_mod

    return stubs


class ProtocolIsolationHelpersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stubs = _install_fake_marvin_modules()
        cls._patcher = mock.patch.dict(sys.modules, stubs)
        cls._patcher.start()
        sys.path.insert(0, str(ONTAP_DIR))
        import ontap_test_base
        from helpers import template_cache_negative_workflow as neg_wf

        cls.ontap_base = ontap_test_base
        cls.neg_wf = neg_wf

    @classmethod
    def tearDownClass(cls):
        if str(ONTAP_DIR) in sys.path:
            sys.path.remove(str(ONTAP_DIR))
        cls._patcher.stop()

    def test_negative_pool_prefixes_are_strictly_scoped_by_protocol(self):
        iscsi_prefixes = self.neg_wf.stale_negative_pool_prefixes(
            "ISCSI", "OntapIscsiTmplNeg"
        )
        nfs_prefixes = self.neg_wf.stale_negative_pool_prefixes(
            "NFS3", "OntapNfsTmplNeg"
        )
        self.assertEqual(iscsi_prefixes, ("OntapIscsiTmplNeg",))
        self.assertEqual(
            nfs_prefixes, ("OntapNfsTmplNeg", "OntapNfs3TmplNeg")
        )
        self.assertFalse(
            any("OntapNfsTmplNeg_123".startswith(p) for p in iscsi_prefixes)
        )
        self.assertFalse(
            any("OntapIscsiTmplNeg_456".startswith(p) for p in nfs_prefixes)
        )

    def test_template_cache_network_reclaim_never_matches_sibling_protocol(self):
        fn = self.neg_wf.is_same_protocol_stale_template_cache_network
        # iSCSI matches stale iSCSI and legacy un-namespaced, never NFS3 or own network
        self.assertTrue(fn("ontap-iscsi-tmpl-cache-net-111", "iscsi", "net-1", "net-2"))
        self.assertTrue(fn("ontap-tmpl-cache-net-222", "iscsi", "net-1", "net-2"))
        self.assertFalse(fn("ontap-nfs3-tmpl-cache-net-333", "iscsi", "net-1", "net-2"))
        self.assertFalse(fn("ontap-iscsi-tmpl-cache-net-111", "iscsi", "net-1", "net-1"))

        # NFS3 matches stale NFS3 and legacy un-namespaced, never iSCSI or own network
        self.assertTrue(fn("ontap-nfs3-tmpl-cache-net-333", "nfs3", "net-9", "net-2"))
        self.assertTrue(fn("ontap-tmpl-cache-net-444", "nfs3", "net-9", "net-2"))
        self.assertFalse(fn("ontap-iscsi-tmpl-cache-net-111", "nfs3", "net-9", "net-2"))
        self.assertFalse(fn("ontap-nfs3-tmpl-cache-net-333", "nfs3", "net-9", "net-9"))

    def test_pool_matches_protocol_ignores_nfs3_when_checking_iscsi_igroups(self):
        fn = self.ontap_base._pool_matches_protocol
        nfs_pool = types.SimpleNamespace(id="p1", type="NetworkFilesystem")
        iscsi_pool = types.SimpleNamespace(id="p2", type="OntapiSCSI")

        self.assertFalse(
            fn(nfs_pool, {"svmName": "vs0", "protocol": "NFS3"}, "ISCSI")
        )
        self.assertFalse(fn(nfs_pool, {}, "ISCSI"))
        self.assertTrue(
            fn(iscsi_pool, {"svmName": "vs0", "protocol": "ISCSI"}, "ISCSI")
        )
        self.assertTrue(fn(iscsi_pool, {}, "ISCSI"))
        # None preserves legacy all-protocol behavior
        self.assertTrue(
            fn(nfs_pool, {"svmName": "vs0", "protocol": "NFS3"}, None)
        )

    def test_pin_shared_system_offerings_only_updates_untagged_shared_offerings(self):
        so_untagged = types.SimpleNamespace(
            id="sys-1", name="System Offering For Software Router",
            storagetype="shared", storagetags="",
        )
        so_already_tagged = types.SimpleNamespace(
            id="sys-2", name="System Offering Tagged",
            storagetype="shared", storagetags="defaultPrim",
        )
        so_local = types.SimpleNamespace(
            id="sys-3", name="System Offering Local",
            storagetype="local", storagetags="",
        )
        updated = []

        class FakeApi:
            def listServiceOfferings(self, cmd):
                return [so_untagged, so_already_tagged, so_local]

            def updateServiceOffering(self, cmd):
                updated.append((cmd.id, cmd.storagetags))

        self.ontap_base.pin_shared_system_offerings_to_tag(
            FakeApi(), "defaultPrim"
        )
        self.assertEqual(updated, [("sys-1", "defaultPrim")])


class RenderPhase2ConfigCapacityTest(unittest.TestCase):
    def test_template_cache_capacity_defaults_to_3_gib_when_yaml_available(self):
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest("PyYAML not installed in host python3")

        render_mod = load_script_module(
            "render_phase2_config", "render-phase2-config.py"
        )
        vm = {
            "dedicated_ips": {
                "management_server": "10.0.0.10",
                "kvm_host": "10.0.0.10",
                "public": {
                    "gateway": "10.0.0.1",
                    "netmask": "255.255.255.0",
                    "start": "10.0.0.100",
                    "end": "10.0.0.109",
                },
                "pod": {
                    "gateway": "10.0.0.1",
                    "netmask": "255.255.255.0",
                    "start": "10.0.0.80",
                    "end": "10.0.0.89",
                },
            },
            "zone": {
                "name": "Zone1",
                "dns1": "8.8.8.8",
                "internal_dns1": "10.0.0.250",
                "guest_vlan_range": "100-200",
                "primary_storage_url": "nfs://10.0.0.10/export/primary",
                "secondary_storage_url": "nfs://10.0.0.10/export/secondary",
                "template_name": "CentOS 5.5(64-bit) no GUI (KVM)",
                "systemvm_template_url": "http://10.0.0.1/systemvm.qcow2.bz2",
            },
            "ontap": {"storage_ip": "10.0.1.20", "svm_name": "vs0"},
        }
        env = {
            "KVM_HOST_USER": "root",
            "KVM_HOST_PASSWORD": "pw",
            "CLOUD_DB_PASSWORD": "pw",
            "CLOUD_DB_USER": "cloud",
            "CLOUDSTACK_ADMIN_USER": "admin",
            "CLOUDSTACK_ADMIN_PASSWORD": "pw",
            "ONTAP_USER": "admin",
            "ONTAP_PASSWORD": "pw",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            cfg = render_mod.build_config(vm)
        self.assertEqual(
            cfg["storagePool"]["templateCacheCapacitybytes"],
            3 * 1024 * 1024 * 1024,
        )


class MarvinRunAndRunTestsConcurrencyTest(unittest.TestCase):
    def _write_executable(self, path: Path, content: str):
        path.write_text(content, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def test_marvin_run_parallel_and_presubmit_report_integration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cs_dir = root / "cs"
            ontap = cs_dir / "test" / "integration" / "plugins" / "ontap"
            ontap.mkdir(parents=True)
            results_root = root / "presubmit-results"
            phase2_marvin = results_root / "phase2" / "marvin"
            archive = root / "Marvin-4.20.tar.gz"
            archive.write_text("stub", encoding="utf-8")
            events_log = root / "events.log"

            self._write_executable(
                ontap / "setup_env.sh",
                "#!/usr/bin/env bash\necho 'setup_env ok'\n",
            )
            self._write_executable(
                ontap / "run_tests.sh",
                f"""#!/usr/bin/env bash
set -euo pipefail
filter="$1"
python3 -c 'import sys, time; open(sys.argv[1], "a").write(f"{{sys.argv[2]}} start {{time.time():.3f}}\\n")' "{events_log}" "$filter"
if [[ "$filter" == "setup_zone" ]]; then
    echo "zone ready"
    python3 -c 'import sys, time; open(sys.argv[1], "a").write(f"{{sys.argv[2]}} end {{time.time():.3f}}\\n")' "{events_log}" "$filter"
    exit 0
fi
sleep 1.5
out="test/integration/plugins/ontap/results/20261207-150000-${{filter}}"
mkdir -p "$out/suites/${{filter}}_workflow"
echo "=== TestName: test_01_${{filter}} | Status : SUCCESS ===" > "$out/suites/${{filter}}_workflow/stdout.log"
echo "test_01_${{filter}} ... === TestName: test_01_${{filter}} | Status : SUCCESS ===" > "$out/suites/${{filter}}_workflow/results.txt"
printf '%s_workflow\\t%s suite\\ttest_01_%s\\tSUCCESS\\t\\n' "$filter" "$filter" "$filter" > "$out/summary.tsv"
cat > "$out/summary.json" <<EOF
{{
  "run": {{"protocol": "$filter"}},
  "totals": {{"passed": 1, "failed": 0, "skipped": 0, "total": 1}},
  "tests": [{{"tag": "${{filter}}_workflow", "label": "$filter suite", "name": "test_01_${{filter}}", "status": "SUCCESS", "detail": ""}}]
}}
EOF
echo "Batch $filter: all suites passed"
python3 -c 'import sys, time; open(sys.argv[1], "a").write(f"{{sys.argv[2]}} end {{time.time():.3f}}\\n")' "{events_log}" "$filter"
""",
            )

            env = os.environ.copy()
            env.update({
                "CLOUDSTACK_DIR": str(cs_dir),
                "PHASE2_RESULT_DIR": str(phase2_marvin),
                "MARVIN_ARCHIVE": str(archive),
                "PARALLEL_PROTOCOLS": "true",
            })
            proc = subprocess.run(
                ["bash", str(SCRIPTS_DIR / "marvin-run.sh")],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            # Console stdout has [iscsi] and [nfs3] prefixes, while raw log files stay clean
            self.assertIn("[iscsi] Batch iscsi: all suites passed", proc.stdout)
            self.assertIn("[nfs3] Batch nfs3: all suites passed", proc.stdout)
            self.assertEqual(
                (phase2_marvin / "iscsi.log").read_text(encoding="utf-8").strip(),
                "Batch iscsi: all suites passed",
            )
            self.assertEqual(
                (phase2_marvin / "nfs3.log").read_text(encoding="utf-8").strip(),
                "Batch nfs3: all suites passed",
            )

            # Verify setup_zone ended before protocols started AND iscsi/nfs3 overlapped!
            parsed = {}
            for line in events_log.read_text(encoding="utf-8").splitlines():
                name, kind, ts = line.split()
                parsed[(name, kind)] = float(ts)
            self.assertLessEqual(
                parsed[("setup_zone", "end")], parsed[("iscsi", "start")]
            )
            self.assertLessEqual(
                parsed[("setup_zone", "end")], parsed[("nfs3", "start")]
            )
            # Overlap: nfs3 starts before iscsi ends!
            self.assertLess(
                parsed[("nfs3", "start")], parsed[("iscsi", "end")]
            )

            # Verify generate-presubmit-report.py loads exactly 2 tests (no double count!)
            report_mod.generate_log_artifacts(results_root, None)
            loaded = report_mod.load_tests(results_root)
            self.assertEqual(len(loaded), 2)
            self.assertEqual(
                sorted(t["name"] for t in loaded),
                ["test_01_iscsi", "test_01_nfs3"],
            )

    def test_marvin_run_propagates_failure_while_letting_sibling_lane_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cs_dir = root / "cs"
            ontap = cs_dir / "test" / "integration" / "plugins" / "ontap"
            ontap.mkdir(parents=True)
            phase2_marvin = root / "phase2" / "marvin"
            archive = root / "Marvin.tar.gz"
            archive.write_text("stub", encoding="utf-8")

            self._write_executable(
                ontap / "setup_env.sh", "#!/usr/bin/env bash\nexit 0\n"
            )
            self._write_executable(
                ontap / "run_tests.sh",
                """#!/usr/bin/env bash
filter="$1"
if [[ "$filter" == "setup_zone" ]]; then exit 0; fi
if [[ "$filter" == "iscsi" ]]; then
    echo "iscsi failed"
    exit 1
fi
sleep 0.5
echo "nfs3 completed cleanly"
exit 0
""",
            )
            env = os.environ.copy()
            env.update({
                "CLOUDSTACK_DIR": str(cs_dir),
                "PHASE2_RESULT_DIR": str(phase2_marvin),
                "MARVIN_ARCHIVE": str(archive),
                "PARALLEL_PROTOCOLS": "true",
            })
            proc = subprocess.run(
                ["bash", str(SCRIPTS_DIR / "marvin-run.sh")],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn(
                "nfs3 completed cleanly",
                (phase2_marvin / "nfs3.log").read_text(encoding="utf-8"),
            )

    def test_run_tests_sh_both_parallel_and_serial_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ontap = root / "test" / "integration" / "plugins" / "ontap"
            ontap.mkdir(parents=True)
            shutil.copyfile(ONTAP_DIR / "run_tests.sh", ontap / "run_tests.sh")
            shutil.copyfile(
                ONTAP_DIR / "aggregate_results.py", ontap / "aggregate_results.py"
            )
            (ontap / "ontap.cfg").write_text("{}\n", encoding="utf-8")
            self._write_executable(
                ontap / "check_ontap_prereqs.py",
                "#!/usr/bin/env python3\nimport sys\nprint('prereqs ok:', sys.argv[2])\n",
            )
            self._write_executable(
                ontap / "nose_compat.py",
                f"""#!/usr/bin/env python3
import os, sys, tempfile
tag = "suite"
for arg in sys.argv:
    if arg.startswith("tags="):
        tag = arg.split("=", 1)[1]
log_dir = tempfile.mkdtemp(dir="{root}")
with open(os.path.join(log_dir, "results.txt"), "w") as fh:
    fh.write(f"step ... === TestName: test_01_{{tag}} | Status : SUCCESS ===\\nok\\n")
with open(os.path.join(log_dir, "runinfo.txt"), "w") as fh:
    fh.write("runinfo\\n")
print(f"=== Final results are now copied to: {{log_dir}} ===")
""",
            )

            # 1. Parallel 'both' mode (default)
            proc_par = subprocess.run(
                ["bash", "test/integration/plugins/ontap/run_tests.sh", "both"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                proc_par.returncode, 0, proc_par.stdout + proc_par.stderr
            )
            self.assertIn("GRAND TOTAL: 14 passed, 0 failed, 0 skipped", proc_par.stdout)
            latest_both = (ontap / "results" / "latest-both").resolve()
            both_summary = json.loads(
                (latest_both / "summary.json").read_text(encoding="utf-8")
            )
            self.assertEqual(both_summary["run"]["mode"], "parallel")
            self.assertEqual(both_summary["totals"]["passed"], 14)
            self.assertEqual(both_summary["totals"]["failed"], 0)
            self.assertTrue((latest_both / "iscsi" / "summary.json").is_file())
            self.assertTrue((latest_both / "nfs3" / "summary.json").is_file())

            # 2. Serial '--serial both' fallback mode
            proc_ser = subprocess.run(
                [
                    "bash",
                    "test/integration/plugins/ontap/run_tests.sh",
                    "--serial",
                    "both",
                ],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                proc_ser.returncode, 0, proc_ser.stdout + proc_ser.stderr
            )
            self.assertIn("GRAND TOTAL: 14 passed, 0 failed, 0 skipped", proc_ser.stdout)
            latest_serial = (ontap / "results" / "latest-both").resolve()
            serial_summary = json.loads(
                (latest_serial / "summary.json").read_text(encoding="utf-8")
            )
            self.assertEqual(serial_summary["run"]["mode"], "serial")
            self.assertEqual(serial_summary["totals"]["passed"], 14)


    def test_run_tests_sh_all_runs_setup_both_lanes_then_migration(self):
        """`all` = setup_zone, then iSCSI || NFS3, then migration, one summary."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ontap = root / "test" / "integration" / "plugins" / "ontap"
            ontap.mkdir(parents=True)
            shutil.copyfile(ONTAP_DIR / "run_tests.sh", ontap / "run_tests.sh")
            shutil.copyfile(
                ONTAP_DIR / "aggregate_results.py", ontap / "aggregate_results.py"
            )
            (ontap / "ontap.cfg").write_text("{}\n", encoding="utf-8")
            (ontap / "zone_setup").mkdir()
            (ontap / "zone_setup" / "test_setup_zone.py").write_text(
                "# stub\n", encoding="utf-8"
            )
            self._write_executable(
                ontap / "check_ontap_prereqs.py",
                "#!/usr/bin/env python3\nimport sys\nprint('prereqs ok:', sys.argv[2])\n",
            )
            self._write_executable(
                ontap / "nose_compat.py",
                f"""#!/usr/bin/env python3
import os, sys, tempfile
tag = "suite"
for arg in sys.argv:
    if arg.startswith("tags="):
        tag = arg.split("=", 1)[1]
log_dir = tempfile.mkdtemp(dir="{root}")
with open(os.path.join(log_dir, "results.txt"), "w") as fh:
    fh.write(f"step ... === TestName: test_01_{{tag}} | Status : SUCCESS ===\\nok\\n")
with open(os.path.join(log_dir, "runinfo.txt"), "w") as fh:
    fh.write("runinfo\\n")
print(f"=== Final results are now copied to: {{log_dir}} ===")
""",
            )

            # Migration suite count is read from run_tests.sh so this test
            # follows suite additions instead of hardcoding a total.
            run_tests_text = (ONTAP_DIR / "run_tests.sh").read_text(encoding="utf-8")
            block = re.search(
                r"^MIGRATION_SUITES=\((.*?)^\)", run_tests_text, re.S | re.M
            ).group(1)
            migration_count = sum(1 for line in block.splitlines() if "|" in line)
            self.assertGreater(migration_count, 0)

            proc = subprocess.run(
                ["bash", "test/integration/plugins/ontap/run_tests.sh", "all"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Advanced zone setup", proc.stdout)
            latest_both = (ontap / "results" / "latest-both").resolve()
            self.assertTrue((latest_both / "iscsi" / "summary.json").is_file())
            self.assertTrue((latest_both / "nfs3" / "summary.json").is_file())
            self.assertTrue((latest_both / "migration").is_dir())

            both_summary = json.loads(
                (latest_both / "summary.json").read_text(encoding="utf-8")
            )
            self.assertEqual(both_summary["run"]["mode"], "parallel")
            self.assertEqual(both_summary["totals"]["failed"], 0)
            # setup_zone (1) + 7 iSCSI + 7 NFS3 + migration suites, all in the
            # combined summary.
            self.assertEqual(
                both_summary["totals"]["passed"], 1 + 14 + migration_count
            )


if __name__ == "__main__":
    unittest.main()
