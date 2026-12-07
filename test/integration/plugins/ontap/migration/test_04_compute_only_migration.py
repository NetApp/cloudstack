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

"""Compute-only live VM migration for ONTAP NFS3 and iSCSI.

Compute-only migration (migrateVirtualMachine with a hostid) moves a Running
VM to another KVM host and does not touch its volumes. Every volume must stay
on the same pool, with the same path, on the same ONTAP object. The ONTAP
plugin takes part only through access control: iSCSI grants the destination
igroup and then revokes the source; NFS needs no per-VM change.

Every test checks that the storage is intact and still reachable:
  * CloudStack: same volume ids, pool ids and paths, volume state unchanged.
  * No copies: no new volume appears on any pool the VM uses.
  * ONTAP: the file or LUN still exists; iSCSI LUN maps are exactly the
    destination host's igroup; NFS export clients match the pool scope; a LUN
    is enabled and online; sizes match CloudStack.
  * KVM host: the domain runs on the destination and not on the source; the
    disks are in dumpxml; NFS is mounted with the file present and QCOW2;
    iSCSI has a session and the LUN is visible on the destination, and not on
    the source; libvirt reports no block errors and the size QEMU sees equals
    the size CloudStack reports.
A rejected migration must leave the VM, the volumes, the ONTAP access state and
every host's domain, dumpxml and iSCSI sessions exactly as they were.

A Stopped VM cannot be compute-only migrated: migrateVirtualMachine requires
the VM to be Running (UserVmManagerImpl), so there is no cold positive case.
test_21 asserts that rejection.

Spec: https://netapp.atlassian.net/wiki/spaces/OSSG/pages/727388029
Test design: https://netapp.atlassian.net/wiki/spaces/OSSG/pages/763368557

Order matters. The suite runs in three environment phases, as the
compute+storage suites do, so the host split happens exactly once:

  Phase 1 - same cluster, both hosts in Cluster1
    test_01..06  CLUSTER pools: iSCSI/NFS single, multi-volume, two pools,
                 mixed iSCSI root + NFS data
    test_07..10  default primary combined with an ONTAP pool
    test_11..12  ZONE-scoped pool, same cluster
    test_13..14  volumes with QoS policies
    test_15..16  round trip A -> B -> A
    test_17..18  guest data survives (marker files; skipped if guest SSH is
                 unreachable)
  Phase 2 - same-cluster rejections (need a second Cluster1 host)
    test_19..21  destination in Maintenance, Disabled, VM Stopped
  Phase 3 - one host moves to Cluster2 (first cross-cluster test)
  Phase 4 - cross-cluster positives, ZONE-scoped pools
    test_22..26
  Phase 5 - cross-cluster rejections
    test_27..32  CLUSTER-scoped pool, or default primary in the VM
"""

import json
import re
import shlex
import unittest

from nose.plugins.attrib import attr

from marvin.cloudstackAPI import (
    cancelHostMaintenance as cancelMaintAPI,
    destroyVirtualMachine as destroyVirtualMachineAPI,
    listRouters as listRoutersAPI,
    migrateVirtualMachine as migrateVirtualMachineAPI,
    startVirtualMachine as startVirtualMachineAPI,
    updateHost as updateHostAPI,
)

from guest_ssh import (
    GuestSsh,
    GuestSshError,
    close_ssh_port,
    guest_credentials,
    new_token,
    open_ssh_port,
)
from migration.migration_test_base import OntapMigrationTestBase, logger

# Exact reasons the product gives for refusing a compute-only migration.
REJECT_HOST_STATE = (
    r"destination host is not in correct state.*state:\s*%s"
)
REJECT_NOT_RUNNING = r"VM is not Running, unable to migrate"
REJECT_CROSS_CLUSTER = (
    r"not in same cluster and all volumes are not on zone wide primary "
    r"store"
)

# Python mistakes inside a test must never pass as "the migration was
# rejected", so these are not accepted as a rejection.
_PROGRAMMING_ERRORS = (
    AssertionError, AttributeError, NameError, TypeError, KeyError,
    ImportError, IndexError, SyntaxError,
)


class TestOntapComputeOnlyMigration(OntapMigrationTestBase):
    """migrateVirtualMachine (hostid only) coverage for ONTAP."""

    cross_cluster_ready = False

    _vol_name_prefix = "compute_only"

    @classmethod
    def _host_requirements(cls):
        return {
            "minimum_hosts": 2,
            "same_primary_cluster": True,
            "multiple_clusters": False,
            "live_migration": True,
        }

    @classmethod
    def _pool_requirements(cls):
        # Phase 1 and 2 use CLUSTER pools (two iSCSI for the two-pool case).
        # Phase 4 and 5 use ZONE pools. Phase 5 also needs the CLUSTER pools.
        return {
            "NFS3": [
                ("CLUSTER", cls.cluster.id, 1),
                ("ZONE", None, 1),
            ],
            "ISCSI": [
                ("CLUSTER", cls.cluster.id, 2),
                ("ZONE", None, 2),
            ],
        }

    @classmethod
    def tearDownClass(cls):
        """Put both hosts back in Cluster1 if the suite split them."""
        try:
            if cls.cross_cluster_ready:
                cls._ensure_hosts_in_primary_cluster(2)
                cls._refresh_host_inventory()
                cls.cross_cluster_ready = False
        except Exception as exc:
            logger.warning("Could not restore the host topology: %s", exc)
        finally:
            super(TestOntapComputeOnlyMigration, cls).tearDownClass()

    # ------------------------------------------------------------------
    # Pool shortcuts
    # ------------------------------------------------------------------

    def _c(self, protocol, index=0):
        return self._migration_pool(protocol, index)

    def _z(self, protocol, index=0):
        return self._migration_pool(protocol, index, scope="ZONE")

    def _default(self):
        return self.__class__.default_pool

    def _is_ontap_pool(self, pool):
        return pool.id != self._default().id

    # ------------------------------------------------------------------
    # Environment phases
    # ------------------------------------------------------------------

    def _require_same_cluster_topology(self):
        """Both hosts in Cluster1. A no-op unless the hosts were split."""
        cls = self.__class__
        if not cls.cross_cluster_ready:
            return
        cls._ensure_hosts_in_primary_cluster(2)
        cls._refresh_host_inventory()
        cls._validate_host_topology(cls._host_requirements())
        cls._prepare_live_migration_hosts()
        cls._recreate_test_network()
        cls.cross_cluster_ready = False

    def _enter_cross_cluster_phase(self):
        """Move one host to Cluster2, once. Earlier VMs are already gone."""
        cls = self.__class__
        if cls.cross_cluster_ready:
            return
        cls._ensure_hosts_across_clusters()
        cls._refresh_host_inventory()
        cls._validate_host_topology({
            "same_primary_cluster": False,
            "multiple_clusters": True,
        })
        cls._validate_host_credentials()
        cls._prepare_live_migration_hosts()
        cls._recreate_test_network()
        cls.cross_cluster_ready = True

    def _source_host(self):
        return self._host_for_cluster(self.__class__.cluster.id)

    def _destination_host(self, vm, cross_cluster):
        if cross_cluster:
            return self._host_for_cluster(self._require_secondary_cluster())
        return self._migration_target(vm, self.__class__.cluster.id)

    # ------------------------------------------------------------------
    # VM provisioning
    # ------------------------------------------------------------------

    def _start_on_host(self, vm, host):
        cmd = startVirtualMachineAPI.startVirtualMachineCmd()
        cmd.id = vm.id
        cmd.hostid = host.id
        self.apiClient.startVirtualMachine(cmd)
        return self._poll_vm(vm.id, "Running")

    def _expunge_vm(self, vm):
        """Best-effort. Leftover VMs would block the later host split."""
        if vm is None:
            return
        try:
            current = self._get_vm(vm.id)
            if str(current.state).lower() not in ("stopped", "destroyed"):
                self._stop_vm(vm, forced=True)
        except Exception:
            pass
        try:
            cmd = destroyVirtualMachineAPI.destroyVirtualMachineCmd()
            cmd.id = vm.id
            cmd.expunge = True
            self.apiClient.destroyVirtualMachine(cmd)
        except Exception:
            pass

    def _provision_vm(self, root_pool, data_pools=(), host=None):
        """A Running VM on `host` with its root on root_pool.

        Data disks are created on each pool in data_pools and attached.
        root_pool and the data pools may be ONTAP pools or default primary.
        """
        host = host or self._source_host()
        if root_pool.id == self._default().id:
            tag = self._default_storage_tag()
        else:
            tag = self._storage_tag(self._pool_protocol(root_pool))
        vm = self._deploy_vm(tag, host.id)
        self.addCleanup(self._expunge_vm, vm)
        for data_pool in data_pools:
            self._attach_volume(vm, self._create_data_volume(data_pool))
        volumes = self._vm_volumes(vm.id)
        root = next(
            (v for v in volumes
             if str(getattr(v, "type", "")).upper() == "ROOT"),
            volumes[0],
        )
        if root.storageid != root_pool.id:
            self._stop_vm(vm)
            self._migrate_volume_offline(root, root_pool)
            vm = self._start_on_host(vm, host)
        vm = self._get_vm(vm.id)
        self.assertEqual(
            vm.hostid, host.id,
            "VM %s did not start on the intended source host" % vm.id,
        )
        expected = {root_pool.id}
        expected.update(pool.id for pool in data_pools)
        actual = {v.storageid for v in self._vm_volumes(vm.id)}
        self.assertEqual(
            actual, expected,
            "VM volumes are on pools %s, expected %s" % (actual, expected),
        )
        return vm

    # ------------------------------------------------------------------
    # Migration call and basic state
    # ------------------------------------------------------------------

    def _compute_only_migrate(self, vm, dest_host):
        """Plain migrateVirtualMachine with a hostid and no storage."""
        cmd = migrateVirtualMachineAPI.migrateVirtualMachineCmd()
        cmd.virtualmachineid = vm.id
        cmd.hostid = dest_host.id
        return self.apiClient.migrateVirtualMachine(cmd)

    def _volume_snapshot(self, vm):
        return [
            (volume.id, volume.storageid, getattr(volume, "path", None))
            for volume in self._vm_volumes(vm.id)
        ]

    def _assert_volumes_unchanged(self, vm, snapshot_before):
        """Every volume stays on the same pool with the same path."""
        after = {vol.id: vol for vol in self._vm_volumes(vm.id)}
        self.assertEqual(
            len(snapshot_before), len(after),
            "Volume count changed across compute-only migration",
        )
        for vol_id, storage_id, path in snapshot_before:
            self.assertIn(
                vol_id, after,
                "Volume %s disappeared after migration" % vol_id,
            )
            current = after[vol_id]
            self.assertEqual(
                current.storageid, storage_id,
                "Volume %s moved pool (%s -> %s); compute-only must not "
                "touch storage" % (vol_id, storage_id, current.storageid),
            )
            self.assertEqual(
                getattr(current, "path", None), path,
                "Volume %s path changed (%s -> %s)"
                % (vol_id, path, getattr(current, "path", None)),
            )

    def _pools_of(self, volumes):
        pools = {}
        for volume in volumes:
            if volume.storageid not in pools:
                pools[volume.storageid] = self._pool_by_id(volume.storageid)
        return pools

    def _pool_volume_ids(self, volumes):
        return {
            pool_id: set(self._volume_ids_on_pool(pool))
            for pool_id, pool in self._pools_of(volumes).items()
        }

    def _assert_no_new_volumes(self, ids_before):
        """No copy: no new volume may appear on a pool the VM uses."""
        for pool_id, before in ids_before.items():
            pool = self._pool_by_id(pool_id)
            created = set(self._volume_ids_on_pool(pool)) - before
            self.assertEqual(
                created, set(),
                "Compute-only migration created volumes %s on pool %s"
                % (sorted(created), pool.name),
            )

    # ------------------------------------------------------------------
    # Per-volume storage checks (each volume against its own pool)
    # ------------------------------------------------------------------

    def _assert_volume_usable_on_destination(
            self, dest_host, source_host, volume):
        pool = self._pool_by_id(volume.storageid)
        protocol = self._pool_protocol(pool)
        ontap = self._is_ontap_pool(pool)
        if protocol == "NFS3":
            _, file_path = self._assert_nfs_mount_and_file(
                dest_host, pool, volume
            )
            info = self.__class__._ssh_output(
                dest_host,
                "qemu-img info -U --output=json %s" % shlex.quote(file_path),
            )
            try:
                parsed = json.loads(info)
            except ValueError:
                self.fail(
                    "qemu-img info for %s returned no JSON: %s"
                    % (file_path, info)
                )
            self.assertEqual(
                parsed.get("format"), "qcow2",
                "%s is not qcow2: %s" % (file_path, info),
            )
            size = getattr(volume, "size", None)
            if size:
                self.assertEqual(
                    int(parsed.get("virtual-size", -1)), int(size),
                    "%s virtual size %s differs from CloudStack size %s"
                    % (file_path, parsed.get("virtual-size"), size),
                )
        else:
            self._assert_iscsi_sessions(
                pool, [volume],
                dest_host=dest_host,
                source_host=source_host,
                expect_dest_session=True,
            )
            self._assert_iscsi_lun_visible(dest_host, pool, [volume])
        if not ontap:
            return
        self._assert_backend_object(protocol, pool, volume)
        self._assert_destination_access(
            protocol, pool, volume, host=dest_host, is_running=True
        )
        if protocol == "ISCSI":
            # LUN enabled and online, and not smaller than CloudStack says.
            self._assert_volume_image_usable("ISCSI", pool, volume)

    def _assert_storage_intact(
            self, vm, source_host_id, dest_host, volumes):
        """The VM runs on dest_host and every disk is intact and usable."""
        current_volumes = [self._get_volume(v.id) for v in volumes]
        domain = self._vm_instance_name(vm)
        dest_state = self.__class__._ssh_output(
            dest_host,
            "virsh domstate %s 2>/dev/null || echo ABSENT"
            % shlex.quote(domain),
        )
        self.assertIn(
            "running", dest_state.lower(),
            "VM %s is not running on destination host %s"
            % (vm.id, dest_host.id),
        )
        source_host = None
        if source_host_id:
            source_host = self.__class__._host_by_id(source_host_id)
            source_state = self.__class__._ssh_output(
                source_host,
                "virsh domstate %s 2>/dev/null || echo ABSENT"
                % shlex.quote(domain),
            )
            self.assertNotIn(
                "running", source_state.lower(),
                "VM %s remains active on source host %s"
                % (vm.id, source_host_id),
            )
        self._assert_dumpxml_contains_volumes(dest_host, vm, current_volumes)
        for volume in current_volumes:
            self._assert_volume_usable_on_destination(
                dest_host, source_host, volume
            )
        # No pause on a disk error, no block errors, one QEMU disk per
        # volume, and QEMU sees the size CloudStack reports.
        self._assert_domain_healthy(dest_host, vm, current_volumes)

    def _migrate_and_verify(self, vm, dest_host, cross_cluster=False):
        """Compute-only migrate vm to dest_host and prove storage is intact."""
        volumes_before = self._vm_volumes(vm.id)
        snapshot = self._volume_snapshot(vm)
        ids_before = self._pool_volume_ids(volumes_before)
        old_host_id = self._get_vm(vm.id).hostid
        old_cluster = self._host_cluster_id(old_host_id)
        self._compute_only_migrate(vm, dest_host)
        refreshed = self._poll_vm(vm.id, "Running")
        self.assertEqual(
            refreshed.hostid, dest_host.id,
            "VM %s did not land on the requested destination host" % vm.id,
        )
        self.assertNotEqual(refreshed.hostid, old_host_id)
        dest_cluster = self._host_cluster_id(refreshed.hostid)
        self.assertEqual(dest_cluster, dest_host.clusterid)
        if cross_cluster:
            self.assertNotEqual(dest_cluster, old_cluster)
        else:
            self.assertEqual(dest_cluster, old_cluster)
        self._assert_volumes_unchanged(vm, snapshot)
        self._assert_no_new_volumes(ids_before)
        self._assert_storage_intact(
            vm, old_host_id, dest_host, volumes_before
        )
        return self._get_vm(vm.id)

    # ------------------------------------------------------------------
    # Rejections: the VM and the storage must be exactly as they were
    # ------------------------------------------------------------------

    def _access_state(self, volume):
        """What ONTAP currently grants for this volume's pool."""
        pool = self._pool_by_id(volume.storageid)
        if not self._is_ontap_pool(pool):
            return None
        protocol = self._pool_protocol(pool)
        name = self._backend_name(protocol, pool, volume)
        exists = self._backend_object_exists(protocol, pool, name)
        if protocol == "ISCSI":
            access = tuple(sorted(
                item.get("igroup", {}).get("name", "")
                for item in self._lun_maps(pool, volume)
            ))
        else:
            access = tuple(sorted(self._export_policy_clients(pool)))
        return (name, exists, access)

    def _compute_snapshot(self, vm):
        volumes = [self._get_volume(v.id) for v in self._vm_volumes(vm.id)]
        current = self._get_vm(vm.id)
        return {
            "vm": (
                current.state,
                current.hostid,
                self._host_cluster_id(current.hostid),
            ),
            "volumes": {
                v.id: (
                    v.storageid,
                    v.path,
                    getattr(v, "virtualmachineid", None),
                    str(v.state),
                )
                for v in volumes
            },
            "backend": {v.id: self._access_state(v) for v in volumes},
            "pool_ids": self._pool_volume_ids(volumes),
            "hosts": self.__class__._host_vm_snapshot(vm),
        }

    def _assert_compute_state_unchanged(self, before, vm):
        after = self._compute_snapshot(vm)
        self.assertEqual(after["vm"], before["vm"], "VM state/host changed")
        self.assertEqual(
            after["volumes"], before["volumes"],
            "Volume pool, path, attachment or state changed",
        )
        self.assertEqual(
            after["backend"], before["backend"],
            "ONTAP object or access list changed (LUN map / export policy)",
        )
        self.assertEqual(
            after["pool_ids"], before["pool_ids"],
            "A volume appeared on or left a pool",
        )
        self.assertEqual(
            after["hosts"], before["hosts"],
            "Rejected migration changed KVM domain, dumpxml, or iSCSI "
            "sessions",
        )

    def _expect_rejected(self, vm, dest_host, pattern=None):
        """The migrate call must fail with an API error. Returns the text.

        A Python mistake in the test (AttributeError, KeyError, ...) is not a
        rejection and fails the test.
        """
        try:
            self._compute_only_migrate(vm, dest_host)
        except _PROGRAMMING_ERRORS:
            raise
        except Exception as exc:
            message = str(exc)
            logger.info("Rejected as expected: %s", message[:400])
            if pattern is not None:
                self.assertTrue(
                    re.search(pattern, message, re.IGNORECASE | re.DOTALL),
                    "Rejection text %r does not match %r"
                    % (message[:400], pattern),
                )
            return message
        self.fail(
            "migrateVirtualMachine of VM %s to host %s was accepted but "
            "must be rejected" % (vm.id, dest_host.id)
        )

    def _assert_rejected_and_intact(self, vm, dest_host, pattern=None):
        """Reject, then prove the VM and its storage did not change."""
        volumes = self._vm_volumes(vm.id)
        host = self.__class__._host_by_id(self._get_vm(vm.id).hostid)
        before = self._compute_snapshot(vm)
        self._expect_rejected(vm, dest_host, pattern)
        self._assert_compute_state_unchanged(before, vm)
        self.assertEqual(self._get_vm(vm.id).hostid, host.id)
        self._assert_domain_healthy(host, vm, volumes)

    # ------------------------------------------------------------------
    # Scenario drivers
    # ------------------------------------------------------------------

    def _live_scenario(self, root_pool, data_pools=(), cross_cluster=False):
        """Provision on host A, then compute-only migrate and verify."""
        if cross_cluster:
            self._enter_cross_cluster_phase()
        else:
            self._require_same_cluster_topology()
        vm = self._provision_vm(root_pool, data_pools)
        dest = self._destination_host(vm, cross_cluster)
        return self._migrate_and_verify(vm, dest, cross_cluster)

    def _reject_scenario(
            self, root_pool, data_pools, pattern=REJECT_CROSS_CLUSTER):
        """Provision on A in Cluster1; a cross-cluster move must fail."""
        self._enter_cross_cluster_phase()
        vm = self._provision_vm(root_pool, data_pools)
        dest = self._host_for_cluster(self._require_secondary_cluster())
        self._assert_rejected_and_intact(vm, dest, pattern)

    def _round_trip(self, pool):
        self._require_same_cluster_topology()
        vm = self._provision_vm(pool, [pool])
        start_host_id = vm.hostid
        vm = self._migrate_and_verify(vm, self._destination_host(vm, False))
        self.assertNotEqual(vm.hostid, start_host_id)
        vm = self._migrate_and_verify(vm, self._destination_host(vm, False))
        self.assertEqual(
            vm.hostid, start_host_id,
            "VM did not return to its original host",
        )

    def _qos_scenario(self, protocol, root_iops, data_iops):
        self._require_same_cluster_topology()
        vm = self._prepare_qos_vm(root_iops, data_iops, protocol=protocol)
        self.addCleanup(self._expunge_vm, vm)
        pool = self._pool_by_id(self._vm_volumes(vm.id)[0].storageid)
        self._assert_vm_qos(vm, protocol, pool, root_iops, data_iops)
        vm = self._migrate_and_verify(vm, self._destination_host(vm, False))
        # The ONTAP QoS policy on each disk must be exactly what it was.
        self._assert_vm_qos(vm, protocol, pool, root_iops, data_iops)

    def _router_host(self):
        """The Cluster1 host that runs the guest network's virtual router.

        Guest traffic does not cross between the two lab hosts, so the guest
        can be reached over SSH only while it runs on the router's host.
        """
        cmd = listRoutersAPI.listRoutersCmd()
        cmd.networkid = self.__class__.network_id
        cmd.listall = True
        routers = [
            router for router in (self.apiClient.listRouters(cmd) or [])
            if str(router.state).lower() == "running"
            and getattr(router, "hostid", None)
        ]
        if not routers:
            raise unittest.SkipTest(
                "No running virtual router, so the guest cannot be reached"
            )
        host = self.__class__._host_by_id(routers[0].hostid)
        if host.clusterid != self.__class__.cluster.id:
            raise unittest.SkipTest(
                "The virtual router is outside Cluster1, so the guest "
                "cannot be reached"
            )
        return host

    def _guest_marker_scenario(self, pool):
        """Data written in the guest survives a move there and back.

        The VM starts on the router's host, moves to the other host (full
        storage checks), and returns (full storage checks again). The
        markers are read only after it is back, because the guest is
        reachable over SSH only on the router's host.
        """
        cls = self.__class__
        self._require_same_cluster_topology()
        vm = self._provision_vm(pool, [pool])
        # The router is created with the first VM in the network, so it can
        # be located only now. Put the VM on the router's host first; that
        # is an extra compute-only move and is fully verified.
        router_host = self._router_host()
        if vm.hostid != router_host.id:
            vm = self._migrate_and_verify(vm, router_host)
        user, password = guest_credentials(cls.config_data)
        ip, port, rule_id = open_ssh_port(
            self.apiClient, vm.id, cls.network_id
        )
        self.addCleanup(close_ssh_port, self.apiClient, rule_id)
        root_token = new_token("compute-root")
        data_token = new_token("compute-data")
        guest = GuestSsh(ip, port, user, password, connect_timeout=180)
        try:
            guest.connect()
        except GuestSshError as exc:
            raise unittest.SkipTest(
                "Guest SSH is unreachable, so guest data cannot be "
                "checked: %s" % exc
            )
        try:
            guest.write_root_marker(root_token)
            guest.write_data_marker(data_token)
        finally:
            guest.close()
        vm = self._migrate_and_verify(vm, self._destination_host(vm, False))
        vm = self._migrate_and_verify(vm, self._destination_host(vm, False))
        self.assertEqual(
            vm.hostid, router_host.id,
            "VM did not return to the router's host",
        )
        guest = GuestSsh(ip, port, user, password, connect_timeout=300)
        try:
            self.assertEqual(
                guest.read_root_marker(), root_token,
                "Root disk data changed across compute-only migration",
            )
            self.assertEqual(
                guest.read_data_marker(), data_token,
                "Data disk content changed across compute-only migration",
            )
            # The disks must still accept writes on the new host.
            new_root = new_token("compute-root-after")
            new_data = new_token("compute-data-after")
            guest.write_root_marker(new_root)
            guest.write_data_marker(new_data)
            self.assertEqual(guest.read_root_marker(), new_root)
            self.assertEqual(guest.read_data_marker(), new_data)
        finally:
            guest.close()

    # ==================================================================
    # Phase 1 - same cluster, CLUSTER-scoped pools
    # ==================================================================

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_01_live_iscsi_single_volume(self):
        """LM-P-001: iSCSI root only, A -> B in Cluster1."""
        self._live_scenario(self._c("ISCSI"))

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_02_live_iscsi_root_and_data_same_pool(self):
        """LM-P-010: iSCSI root + data on one pool."""
        pool = self._c("ISCSI")
        self._live_scenario(pool, [pool])

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_03_live_iscsi_two_pools_same_svm(self):
        """LM-P-011: iSCSI root and data on two pools of one SVM."""
        self._live_scenario(self._c("ISCSI"), [self._c("ISCSI", 1)])

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_04_live_nfs_single_volume(self):
        """NM-LP-001: NFS root only."""
        self._live_scenario(self._c("NFS3"))

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_05_live_nfs_root_and_data_same_pool(self):
        """NM-LP-002: NFS root + data on one pool."""
        pool = self._c("NFS3")
        self._live_scenario(pool, [pool])

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_06_live_iscsi_root_nfs_data(self):
        """LM-P-012: iSCSI root + NFS data, same SVM."""
        self._live_scenario(self._c("ISCSI"), [self._c("NFS3")])

    # ------------------------------------------------------------------
    # Phase 1 - default primary combined with an ONTAP pool
    # ------------------------------------------------------------------

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_07_live_iscsi_root_default_data(self):
        """Row 25: iSCSI root + default-primary data. No ONTAP call for
        the default-primary disk."""
        self._live_scenario(self._c("ISCSI"), [self._default()])

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_08_live_default_root_iscsi_data(self):
        """Row 28: default-primary root + iSCSI data."""
        self._live_scenario(self._default(), [self._c("ISCSI")])

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_09_live_nfs_root_default_data(self):
        """Row 31: NFS root + default-primary data."""
        self._live_scenario(self._c("NFS3"), [self._default()])

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_10_live_default_root_nfs_data(self):
        """Row 34: default-primary root + NFS data."""
        self._live_scenario(self._default(), [self._c("NFS3")])

    # ------------------------------------------------------------------
    # Phase 1 - ZONE-scoped pool inside one cluster
    # ------------------------------------------------------------------

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_11_live_iscsi_zone_pool_same_cluster(self):
        """Spec 3.4: a ZONE pool is also legal inside one cluster."""
        pool = self._z("ISCSI")
        self._live_scenario(pool, [pool])

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_12_live_nfs_zone_pool_same_cluster(self):
        """Spec 3.4: a ZONE NFS pool inside one cluster."""
        pool = self._z("NFS3")
        self._live_scenario(pool, [pool])

    # ------------------------------------------------------------------
    # Phase 1 - QoS policies stay on the volumes
    # ------------------------------------------------------------------

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_13_live_iscsi_qos_same_policy(self):
        """iSCSI root + data with a QoS policy keep it after the move."""
        self._qos_scenario("ISCSI", (100, 500), (100, 500))

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_14_live_nfs_qos_different_policies(self):
        """NFS root and data with different QoS policies keep each."""
        self._qos_scenario("NFS3", (100, 500), (200, 800))

    # ------------------------------------------------------------------
    # Phase 1 - round trip: revoke, then grant again on the first host
    # ------------------------------------------------------------------

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_15_live_iscsi_round_trip(self):
        """A -> B -> A: the source igroup is re-granted, nothing copied."""
        self._round_trip(self._c("ISCSI"))

    @attr(tags=["ontap_migration", "compute_only"], required_hardware=True)
    def test_16_live_nfs_round_trip(self):
        """A -> B -> A on NFS."""
        self._round_trip(self._c("NFS3"))

    # ------------------------------------------------------------------
    # Phase 1 - the guest still has its data
    # ------------------------------------------------------------------

    @attr(tags=["ontap_migration", "compute_only", "guest_data"],
          required_hardware=True)
    def test_17_guest_data_survives_iscsi(self):
        """Files written in the guest before the move read back after it."""
        self._guest_marker_scenario(self._c("ISCSI"))

    @attr(tags=["ontap_migration", "compute_only", "guest_data"],
          required_hardware=True)
    def test_18_guest_data_survives_nfs(self):
        """Same on NFS."""
        self._guest_marker_scenario(self._c("NFS3"))

    # ==================================================================
    # Phase 2 - same-cluster rejections (before the host split)
    # ==================================================================

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_19_reject_destination_in_maintenance(self):
        """LM-N-001: refused before any grant; storage and VM unchanged."""
        self._require_same_cluster_topology()
        vm = self._provision_vm(self._c("ISCSI"), [self._c("ISCSI")])
        dest = self._migration_target(vm, self.__class__.cluster.id)
        try:
            # Puts the host into Maintenance (with retries) and waits for it.
            self._prepare_host_for_relocation(dest.id)
            self._assert_rejected_and_intact(
                vm, dest, REJECT_HOST_STATE % "Maintenance"
            )
        finally:
            try:
                cancel = cancelMaintAPI.cancelHostMaintenanceCmd()
                cancel.id = dest.id
                self.apiClient.cancelHostMaintenance(cancel)
                self._wait_for_host_up(dest.id)
            except Exception as exc:
                logger.warning("Could not restore host %s: %s", dest.id, exc)

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_20_reject_destination_disabled(self):
        """LM-N-002: a Disabled destination is refused; storage unchanged."""
        self._require_same_cluster_topology()
        vm = self._provision_vm(self._c("ISCSI"), [self._c("ISCSI")])
        dest = self._migration_target(vm, self.__class__.cluster.id)
        try:
            disable = updateHostAPI.updateHostCmd()
            disable.id = dest.id
            disable.allocationstate = "Disable"
            self.apiClient.updateHost(disable)
            self._assert_rejected_and_intact(
                vm, dest, REJECT_HOST_STATE % "Disabled"
            )
        finally:
            try:
                enable = updateHostAPI.updateHostCmd()
                enable.id = dest.id
                enable.allocationstate = "Enable"
                self.apiClient.updateHost(enable)
            except Exception as exc:
                logger.warning("Could not enable host %s: %s", dest.id, exc)

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_21_reject_stopped_vm(self):
        """LM-N-040: migrateVirtualMachine needs a Running VM.

        UserVmManagerImpl.migrateVirtualMachine throws "VM is not Running"
        for a Stopped VM, so there is no cold compute-only migration. The
        VM and its volumes must be untouched, and the VM must still boot
        from them afterwards.
        """
        self._require_same_cluster_topology()
        pool = self._c("ISCSI")
        vm = self._provision_vm(pool, [pool])
        source = self.__class__._host_by_id(vm.hostid)
        dest = self._migration_target(vm, self.__class__.cluster.id)
        volumes = self._vm_volumes(vm.id)
        self._stop_vm(vm)
        before = self._compute_snapshot(vm)
        self._expect_rejected(vm, dest, pattern=REJECT_NOT_RUNNING)
        self._assert_compute_state_unchanged(before, vm)
        self.assertEqual(
            str(self._get_vm(vm.id).state).lower(), "stopped",
            "VM state changed after a rejected migrate",
        )
        # Storage still intact and usable: the VM boots from the same disks.
        vm = self._start_on_host(vm, source)
        self._assert_storage_intact(vm, None, source, volumes)
        self._assert_domain_healthy(
            source, vm, self._vm_volumes(vm.id), require_root_reads=True
        )

    # ==================================================================
    # Phase 4 - cross-cluster positives, ZONE-scoped pools
    # (the first test below moves one host into Cluster2)
    # ==================================================================

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_22_live_iscsi_cross_cluster_zone_pool(self):
        """LM-P-020: root + data on a ZONE iSCSI pool, Cluster1 -> Cluster2.

        migrate.vm.across.clusters gates only auto-selection. An explicit
        host, as used here, bypasses it, so the zone setting (false by
        default) must not block this move.
        """
        pool = self._z("ISCSI")
        self._live_scenario(pool, [pool], cross_cluster=True)

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_23_live_iscsi_cross_cluster_two_zone_pools(self):
        """LM-P-023: root and data on two ZONE iSCSI pools."""
        self._live_scenario(
            self._z("ISCSI"), [self._z("ISCSI", 1)], cross_cluster=True
        )

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_24_live_nfs_cross_cluster_zone_pool(self):
        """NM-LP-009: NFS root + data on a ZONE pool."""
        pool = self._z("NFS3")
        self._live_scenario(pool, [pool], cross_cluster=True)

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_25_live_nfs_root_iscsi_data_cross_cluster(self):
        """Row 14: NFS root + iSCSI data, both ZONE pools."""
        self._live_scenario(
            self._z("NFS3"), [self._z("ISCSI")], cross_cluster=True
        )

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_26_live_iscsi_root_nfs_data_cross_cluster(self):
        """Row 20: iSCSI root + NFS data, both ZONE pools."""
        self._live_scenario(
            self._z("ISCSI"), [self._z("NFS3")], cross_cluster=True
        )

    # ==================================================================
    # Phase 5 - cross-cluster rejections
    # ==================================================================

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_27_reject_cross_cluster_iscsi_cluster_pool(self):
        """Pool-scope guard: a CLUSTER iSCSI pool blocks the move."""
        pool = self._c("ISCSI")
        self._reject_scenario(pool, [pool])

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_28_reject_cross_cluster_nfs_cluster_pool(self):
        """Pool-scope guard: a CLUSTER NFS pool blocks the move."""
        pool = self._c("NFS3")
        self._reject_scenario(pool, [pool])

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_29_reject_cross_cluster_iscsi_root_default_data(self):
        """Row 26: default primary is CLUSTER scoped, so the VM cannot go."""
        self._reject_scenario(self._z("ISCSI"), [self._default()])

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_30_reject_cross_cluster_default_root_iscsi_data(self):
        """Row 29: default-primary root blocks the move."""
        self._reject_scenario(self._default(), [self._z("ISCSI")])

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_31_reject_cross_cluster_nfs_root_default_data(self):
        """Row 32: NFS root + default-primary data. The spec says Pass but
        the default pool is CLUSTER scoped, so it is written as a reject."""
        self._reject_scenario(self._z("NFS3"), [self._default()])

    @attr(tags=["ontap_migration", "compute_only", "later_phases"],
          required_hardware=True)
    def test_32_reject_cross_cluster_default_root_nfs_data(self):
        """Row 35: default-primary root + NFS data, written as a reject."""
        self._reject_scenario(self._default(), [self._z("NFS3")])
