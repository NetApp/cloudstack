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

"""Unit tests for residue_cleanup. They use fakes and touch nothing real.

Run:  python3 -m unittest helpers.test_residue_cleanup
      (from test/integration/plugins/ontap)
"""

import unittest

from helpers import residue_cleanup as rc

SVM = "vs0"
MY_HOSTS = {"10.0.0.1", "10.0.0.2"}


class FakeOntap:
    def __init__(self, volumes, luns=None, policies=None, igroups=None,
                 lun_maps=None):
        self.volumes = list(volumes)            # [{"name","create_time"}]
        self.luns = luns or {}                  # volume -> [lun paths]
        self.policies = policies or {}          # name -> set(clients)
        self.igroups = list(igroups or [])
        self.lun_maps = lun_maps or {}          # igroup -> count
        self.deleted = {"volumes": [], "luns": [], "policies": [],
                        "igroups": []}

    def list_volumes(self, svm, glob):
        assert svm == SVM
        return self.volumes

    def list_lun_paths_in_volume(self, svm, name):
        return self.luns.get(name, [])

    def delete_lun(self, svm, path):
        self.deleted["luns"].append(path)

    def delete_flexvol_in_svm(self, svm, name):
        assert svm == SVM
        self.deleted["volumes"].append(name)

    def list_export_policy_names(self, svm, glob):
        return list(self.policies)

    def export_policy_clients(self, svm, name):
        return self.policies.get(name)

    def delete_export_policy_in_svm(self, svm, name):
        self.deleted["policies"].append(name)

    def list_igroup_names(self, svm):
        return list(self.igroups)

    def igroup_lun_map_count(self, svm, name):
        return self.lun_maps.get(name, 0)

    def delete_igroup(self, svm, name):
        self.deleted["igroups"].append(name)


def igroup_name(uuid):
    return "cs_%s_%s" % (uuid, SVM)


# Our pool existed from 10:00 to 11:00 UTC.
OWNED = {"OntapMigrationNFS3_1": [("2026-12-01 10:00:00",
                                   "2026-12-01 11:00:00")],
         "OntapMigrationISCSI_2": [("2026-12-01 10:00:00", None)]}


def sweep(ontap, owned=OWNED, host_uuids=("h1",), ips=MY_HOSTS):
    return rc.sweep_ontap(ontap, SVM, owned, host_uuids, ips, igroup_name)


class SweepOntapTest(unittest.TestCase):

    def test_volume_created_inside_pool_lifetime_is_deleted(self):
        ontap = FakeOntap([{"name": "OntapMigrationNFS3_1",
                            "create_time": "2026-12-01T15:30:00+05:30"}])
        report = sweep(ontap)   # 10:00 UTC, the pool's start
        self.assertEqual(ontap.deleted["volumes"], ["OntapMigrationNFS3_1"])
        self.assertEqual(report["skipped"], [])

    def test_same_name_created_by_another_machine_is_left_alone(self):
        # Same name, created a day later than any of our pools.
        ontap = FakeOntap([{"name": "OntapMigrationNFS3_1",
                            "create_time": "2026-12-02T10:30:00+00:00"}])
        sweep(ontap)
        self.assertEqual(ontap.deleted["volumes"], [])

    def test_name_we_never_had_is_left_alone(self):
        ontap = FakeOntap([{"name": "OntapMigrationNFS3_999",
                            "create_time": "2026-12-01T10:30:00+00:00"}])
        report = sweep(ontap)
        self.assertEqual(ontap.deleted["volumes"], [])
        self.assertIn(("volume", "OntapMigrationNFS3_999"), report["skipped"])

    def test_pool_still_live_has_open_ended_window(self):
        ontap = FakeOntap([{"name": "OntapMigrationISCSI_2",
                            "create_time": "2026-12-05T00:00:00+00:00"}])
        sweep(ontap)
        self.assertEqual(ontap.deleted["volumes"], ["OntapMigrationISCSI_2"])

    def test_luns_are_deleted_before_their_flexvol(self):
        ontap = FakeOntap(
            [{"name": "OntapMigrationISCSI_2",
              "create_time": "2026-12-01T10:30:00+00:00"}],
            luns={"OntapMigrationISCSI_2": ["/vol/OntapMigrationISCSI_2/a"]})
        sweep(ontap)
        self.assertEqual(ontap.deleted["luns"],
                         ["/vol/OntapMigrationISCSI_2/a"])
        self.assertEqual(ontap.deleted["volumes"], ["OntapMigrationISCSI_2"])

    def test_unparseable_create_time_is_not_deleted(self):
        ontap = FakeOntap([{"name": "OntapMigrationNFS3_1",
                            "create_time": None}])
        sweep(ontap)
        self.assertEqual(ontap.deleted["volumes"], [])

    def test_export_policy_of_deleted_volume_is_deleted(self):
        ontap = FakeOntap(
            [{"name": "OntapMigrationNFS3_1",
              "create_time": "2026-12-01T10:30:00+00:00"}],
            policies={"cs-vs0-OntapMigrationNFS3_1": {"10.9.9.9"}})
        sweep(ontap)
        self.assertEqual(ontap.deleted["policies"],
                         ["cs-vs0-OntapMigrationNFS3_1"])

    def test_orphan_policy_with_only_our_hosts_is_deleted(self):
        ontap = FakeOntap(
            [], policies={"cs-vs0-OntapMigrationNFS3_1":
                          {"10.0.0.1", "10.0.0.2/32"}})
        sweep(ontap)
        self.assertEqual(ontap.deleted["policies"],
                         ["cs-vs0-OntapMigrationNFS3_1"])

    def test_orphan_policy_with_a_foreign_client_is_kept(self):
        ontap = FakeOntap(
            [], policies={"cs-vs0-OntapMigrationNFS3_1":
                          {"10.0.0.1", "10.7.7.7"}})
        sweep(ontap)
        self.assertEqual(ontap.deleted["policies"], [])

    def test_orphan_policy_without_rules_is_kept(self):
        ontap = FakeOntap([], policies={"cs-vs0-OntapMigrationNFS3_1": set()})
        sweep(ontap)
        self.assertEqual(ontap.deleted["policies"], [])

    def test_policy_for_a_name_we_never_had_is_kept(self):
        ontap = FakeOntap(
            [], policies={"cs-vs0-OntapMigrationNFS3_777": {"10.0.0.1"}})
        sweep(ontap)
        self.assertEqual(ontap.deleted["policies"], [])

    def test_only_empty_igroups_of_our_hosts_are_deleted(self):
        ontap = FakeOntap(
            [], igroups=["cs_h1_vs0", "cs_h2_vs0", "cs_other_vs0"],
            lun_maps={"cs_h2_vs0": 3})
        report = sweep(ontap, host_uuids=("h1", "h2"))
        self.assertEqual(ontap.deleted["igroups"], ["cs_h1_vs0"])
        self.assertIn(("igroup-in-use", "cs_h2_vs0"), report["skipped"])
        self.assertIn(("igroup", "cs_other_vs0"), report["skipped"])

    def test_a_failing_step_does_not_stop_the_next(self):
        class Boom(FakeOntap):
            def delete_flexvol_in_svm(self, svm, name):
                raise RuntimeError("busy")
        ontap = Boom(
            [{"name": "OntapMigrationNFS3_1",
              "create_time": "2026-12-01T10:30:00+00:00"}],
            igroups=["cs_h1_vs0"])
        sweep(ontap)
        self.assertEqual(ontap.deleted["igroups"], ["cs_h1_vs0"])

    def test_listing_failure_is_survived(self):
        class Boom(FakeOntap):
            def list_volumes(self, svm, glob):
                raise RuntimeError("down")
        ontap = Boom([], igroups=["cs_h1_vs0"])
        sweep(ontap)
        self.assertEqual(ontap.deleted["igroups"], ["cs_h1_vs0"])


class FakeHost:
    """Answers the host commands that sweep_host runs."""

    def __init__(self, pools=(), mounts=(), domains=(), disks=()):
        self.pools, self.mounts = list(pools), list(mounts)
        self.domains, self.disks = list(domains), list(disks)
        self.commands = []

    def run(self, host, command):
        self.commands.append(command)
        if command.startswith("virsh pool-list"):
            return "\n".join(self.pools)
        if "/proc/mounts" in command:
            return "\n".join(self.mounts)
        if command.startswith("virsh list --all"):
            return "\n".join(self.domains)
        if "/sys/block/sd" in command and "for d in" in command:
            return "\n".join(self.disks)
        return ""

    def ran(self, text):
        return any(text in c for c in self.commands)


U_OLD = "11111111-1111-1111-1111-111111111111"
U_KEEP = "22222222-2222-2222-2222-222222222222"


class SweepHostTest(unittest.TestCase):

    def sweep(self, fake, wwids=(), names=()):
        return rc.sweep_host(fake.run, "h", {U_KEEP}, set(names), wwids)

    def test_unknown_libvirt_pool_and_mount_are_removed_known_are_kept(self):
        fake = FakeHost(pools=[U_OLD, U_KEEP, "default"],
                        mounts=["/mnt/" + U_OLD, "/mnt/" + U_KEEP])
        report = self.sweep(fake)
        self.assertEqual(report["pools"], [U_OLD])
        self.assertEqual(report["mounts"], ["/mnt/" + U_OLD])
        self.assertFalse(fake.ran("virsh pool-destroy " + U_KEEP))

    def test_only_unknown_instance_domains_are_removed(self):
        fake = FakeHost(domains=["i-2-5-VM", "i-2-6-VM", "not-ours", "r-4-VM"])
        report = self.sweep(fake, names=["i-2-5-VM"])
        self.assertEqual(report["domains"], ["i-2-6-VM"])

    def test_stale_iscsi_disk_is_removed(self):
        fake = FakeHost(disks=["sdd|600a0980aa|blocked|0"])
        report = self.sweep(fake, wwids={"600a0980bb"})
        self.assertEqual(len(report["scsi_disks"]), 1)
        self.assertTrue(fake.ran("echo 1 > /sys/block/sdd/device/delete"))

    def test_iscsi_disk_of_an_existing_lun_is_kept(self):
        fake = FakeHost(disks=["sde|600a0980bb|running|0"])
        report = self.sweep(fake, wwids={"600a0980bb"})
        self.assertEqual(report["scsi_disks"], [])

    def test_iscsi_disk_used_by_a_running_domain_is_kept(self):
        fake = FakeHost(disks=["sdf|600a0980cc|running|1"])
        report = self.sweep(fake, wwids=set())
        self.assertEqual(report["scsi_disks"], [])
        self.assertFalse(fake.ran("device/delete"))

    def test_unknown_lun_list_removes_no_iscsi_disk(self):
        fake = FakeHost(disks=["sdd|600a0980aa|blocked|0"])
        report = self.sweep(fake, wwids=None)
        self.assertEqual(report["scsi_disks"], [])
        self.assertFalse(fake.ran("device/delete"))

    def test_command_failure_is_survived(self):
        class Boom(FakeHost):
            def run(self, host, command):
                raise RuntimeError("ssh down")
        report = self.sweep(Boom())
        self.assertEqual(report, {"pools": [], "mounts": [], "domains": [],
                                  "scsi_disks": []})


class ParseTimeTest(unittest.TestCase):

    def test_formats(self):
        self.assertEqual(rc.parse_time("2026-12-01 10:00:00").hour, 10)
        self.assertEqual(rc.parse_time("2026-12-01T15:30:00+05:30").hour, 10)
        self.assertEqual(rc.parse_time("2026-12-01T10:00:00Z").hour, 10)
        self.assertIsNone(rc.parse_time(None))
        self.assertIsNone(rc.parse_time("garbage"))


if __name__ == "__main__":
    unittest.main()
