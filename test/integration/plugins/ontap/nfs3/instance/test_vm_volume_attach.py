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

"""
Sequential workflow integration tests for NetApp ONTAP data volume lifecycle
with a running virtual machine.

Tests are numbered test_01 ... test_20, plus test_03a and test_03b, and must
run in that order.  Each step builds on the shared state established by the
previous step.

The VM is deployed with a compute offering whose storage tags match the pool,
so its ROOT volume lands on the ONTAP pool and exercises the primary
template cache (seed / reuse / survive VM delete) alongside the data-volume
resize and snapshot workflow.

Workflow:
  01  Create NFS3 primary storage pool on ONTAP (tagged <storagePoolTags>-tmpl-cache)
  02  Create a CloudStack data volume on the ONTAP pool
  03  Deploy a VM — ROOT on ONTAP; seeds template cache (template_spool_ref
      Ready + cache file on the FlexVol)
  03a Deploy a second VM — reuses the cache (still one template_spool_ref)
  03b Expunge the second VM — cache and template_spool_ref survive
  04  Attach the ONTAP data volume to the running VM
  05  Stop the VM — export policy stays; volume remains attached in CS
  06  Grow the attached volume and its qcow2 file while the VM is stopped
  07  Verify shrinking the volume is rejected without changing its size
  08  Start the VM — VM Running; volume still attached; FlexVol online
  09  Open an SSH port forward to the VM; write ROOT and DATA files
  10  Write before-s1; VM snapshot of the running VM (kept for step 12)
  11  Write before-s2, stop, VM snapshot (kept for step 12)
  12  Revert to the step-10 snapshot, then to the step-11 snapshot, then
      delete both while the VM is still running
  13  Two VM snapshot requests for the same VM at once — both succeed
  14  Deploy a second VM whose ROOT disk is on the same pool
  15  VM snapshots of both VMs at the same time
  16  VM snapshot of VM-A while VM-B reverts to its VM snapshot
  17  Detach the ONTAP data volume from the VM
  18  Grow the detached data volume
  19  Expunge the second VM while it still has a VM snapshot
  20  Destroy VM (cache still survives); delete ONTAP volume; enter
      maintenance; force-delete pool

Snapshot steps only create and verify; tearDown deletes every snapshot the
step created and waits for its FlexVol snapshot to go.  Steps 10 and 11 keep
their VM snapshots so step 12 can revert to them and then delete both while
the VM is running.

Guest login for the CentOS 5.5 template comes from ontap.cfg
(cloudstack.templateUsername / templatePassword); see guest_ssh.py.

Prerequisites:
  - CloudStack management server with the NetApp ONTAP plugin deployed
  - KVM cluster registered in CloudStack with at least one executable template
  - ONTAP SVM with NFS3 service enabled and at least one NFS data LIF
  - ontap.cfg populated with real values

Running:
  nosetests --with-marvin \\
      --marvin-config=test/integration/plugins/ontap/ontap.cfg \\
    test/integration/plugins/ontap/nfs3/instance/test_vm_volume_attach.py -v

Note: Tests share class-level state (sequential).  Always run the full suite.
"""

import logging
import random
import threading
import time

from nose.plugins.attrib import attr

from marvin.cloudstackAPI import (
    deployVirtualMachine as deployVirtualMachineAPI,
    destroyVirtualMachine as destroyVirtualMachineAPI,
    detachVolume as detachVolumeAPI,
    listVolumes as listVolumesAPI,
    stopVirtualMachine as stopVirtualMachineAPI,
)
from marvin.lib.base import VmSnapshot

from guest_ssh import new_token
from helpers import template_cache_util as tcu

from helpers.snapshot_base import OntapSnapshotBase
from ontap_test_base import _is_rejected, _list_vols_cmd


logger = logging.getLogger("TestOntapVMVolumeAttach")

TAG = "vm_volume_workflow"


class TestOntapVMVolumeAttach(OntapSnapshotBase):
    """
    Tests ONTAP data volume lifecycle with a running CloudStack VM whose ROOT
    volume is on the ONTAP pool (primary template cache).

    All tests are sequential — state is carried on class attributes.
    """

    PROTOCOL = "NFS3"

    def _delete_vm_snapshot_while_running(self, vm, snap, ontap_names, token):
        """Delete a VM snapshot while that VM is still running."""
        VmSnapshot.deleteVMSnapshot(self.apiClient, snap.id)
        if snap.id in self._vm_snapshot_ids:
            self._vm_snapshot_ids.remove(snap.id)
        names = set(ontap_names)
        self._created_ontap_snaps -= names
        self._wait_until_gone(
            lambda: any(item.id == snap.id for item in self._vm_snapshots_of(vm.id)),
            "VM snapshot %s still listed after delete" % snap.id)
        self._wait_ontap_snaps_gone(names)
        self.assertEqual(self._vm_state(vm.id), "Running")
        self._assert_marker(token, msg="after VM snapshot delete")

    def _ontap_names_for_snap(self, names, snap, kind):
        prefix = "cs" if kind == "volume" else "vm"
        table = "snapshots" if kind == "volume" else "vm_snapshots"
        db_id = tcu.get_db_id(self.dbConnection, table, snap.id)
        suffix = "_%s%s" % (prefix, db_id)
        return {name for name in names if str(name).endswith(suffix)}

    def _keep_vm_snapshot(self, snap, ontap_names, which):
        """Leave this VM snapshot in place for step 12."""
        if snap.id in self._vm_snapshot_ids:
            self._vm_snapshot_ids.remove(snap.id)
        names = set(ontap_names)
        self._created_ontap_snaps -= names
        kept = self.__class__.kept_ontap_snaps
        if kept is None:
            kept = set()
            self.__class__.kept_ontap_snaps = kept
        kept.update(names)
        setattr(self.__class__, which, snap)

    def _adopt_kept_vm_snapshots(self):
        """Hand the step 10 and 11 snapshots to this step's tearDown."""
        s1 = self.__class__.vm_snap_running
        s2 = self.__class__.vm_snap_stopped
        token_a = self.__class__.token_s1
        token_b = self.__class__.token_s2
        if s1 is None or s2 is None or not token_a or not token_b:
            self.skipTest("VM snapshots from test_10 and test_11 are required")
        ontap_names = set(self.__class__.kept_ontap_snaps or [])
        self._vm_snapshot_ids.extend([s1.id, s2.id])
        self._created_ontap_snaps |= ontap_names
        self.__class__.vm_snap_running = None
        self.__class__.vm_snap_stopped = None
        self.__class__.token_s1 = None
        self.__class__.token_s2 = None
        self.__class__.kept_ontap_snaps = set()
        return s1, s2, token_a, token_b, ontap_names

    # ==================================================================
    # Test steps
    # ==================================================================

    # ------------------------------------------------------------------
    # Step 01 - Create NFS3 ONTAP pool
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_01_create_nfs3_pool(self):
        """
        Create an NFS3 ONTAP primary storage pool.
        Verifies:
          - Pool reaches 'Up' state in CloudStack
          - ONTAP: FlexVol is created and online
        """
        self.step_01_create_pool()

    # ------------------------------------------------------------------
    # Step 02 - Create CloudStack data volume on ONTAP pool
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_02_create_ontap_data_volume(self):
        """
        Allocate a CloudStack data volume on the ONTAP NFS3 pool.
        Verifies:
          - Volume is created and in 'Allocated' or 'Ready' state
          - ONTAP: FlexVol remains online
        """
        self.step_02_create_ontap_data_volume()

    # ------------------------------------------------------------------
    # Step 03 - Deploy a VM
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_03_deploy_vm(self):
        """
        Deploy a VM using the first available KVM template and the compute
        offering tagged to match the ONTAP pool.
        Verifies:
          - VM reaches 'Running' state in CloudStack
          - ROOT volume is placed on the ONTAP pool
          - template_spool_ref for pool + template is Ready / DOWNLOADED
          - ONTAP: template cache file exists at the spool install_path
        """
        self.step_03_deploy_vm()

    # ------------------------------------------------------------------
    # Step 03a - Deploy a second VM — reuses the template cache
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_03a_deploy_second_vm_reuses_template_cache(self):
        """
        Deploy a second VM from the same template and offering.
        Verifies:
          - VM reaches 'Running'; its ROOT volume is on the ONTAP pool
          - Still exactly one template_spool_ref (cache reused, not re-seeded)
          - ONTAP: the same template cache file is still present
        """
        self.assertIsNotNone(self.__class__.vm,
                             "VM absent — test_03 must pass first")

        cmd = deployVirtualMachineAPI.deployVirtualMachineCmd()
        cmd.zoneid = self.zone.id
        cmd.templateid = self.__class__.template_id
        cmd.serviceofferingid = self.__class__.service_offering_id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        if self.__class__.network_id:
            cmd.networkids = self.__class__.network_id

        vm2 = self._deploy_vm(cmd)
        self.assertIsNotNone(vm2, "deployVirtualMachine returned None")
        self.__class__.vm2 = vm2
        self._poll_vm_state(vm2.id, "Running")

        pool = self.__class__.pool
        self._assert_root_on_pool(vm2.id, pool)
        spool = self._assert_single_ready_spool_ref(self.__class__.pool_db_id)
        self._assert_cache_on_ontap(pool, spool)

    # ------------------------------------------------------------------
    # Step 03b - Expunge the second VM — template cache survives
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_03b_expunge_second_vm_template_cache_survives(self):
        """
        Destroy (expunge) the second VM. The primary template cache is only
        removed by storage GC / pool deletion, never by VM lifecycle.
        Verifies:
          - template_spool_ref is still Ready / DOWNLOADED
          - ONTAP: template cache file is still present
        """
        self.assertIsNotNone(self.__class__.vm2,
                             "Second VM absent — test_03a must pass first")

        self._stop_and_expunge_vm(self.__class__.vm2.id)
        self.__class__.vm2 = None

        pool = self.__class__.pool
        spool = self._assert_single_ready_spool_ref(self.__class__.pool_db_id)
        self._assert_cache_on_ontap(pool, spool)

    # ------------------------------------------------------------------
    # Step 04 - Attach ONTAP data volume to the running VM
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_04_attach_volume_to_vm(self):
        """
        Attach the ONTAP data volume to the running VM.
        Verifies:
          - Volume virtualmachineid is set to the VM's ID in CloudStack
            (Note: on ONTAP/NFS shared storage the volume state remains 'Ready';
            attachment is signalled by virtualmachineid being populated)
          - ONTAP: FlexVol remains online
          - ONTAP: NFS3 volume data file created in FlexVol after attach (lazy creation)
          - VM remains 'Running'
        """
        self.step_04_attach_volume_to_vm()

    # ------------------------------------------------------------------
    # Step 05 - Stop VM — export policy must be retained
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_05_stop_vm_export_retained(self):
        """
        Stop the running VM while the NFS3 data volume is still attached.
        Unlike iSCSI (where LUN-maps are removed on VM stop), NFS3 export
        policies are not torn down when a VM stops — the FlexVol stays
        accessible on the same mount.
        Verifies:
          - VM reaches Stopped state
          - ONTAP: FlexVol still online
          - CloudStack: volume virtualmachineid still set (volume stays attached)
        """
        if self.__class__.vm is None:
            self.skipTest("VM not deployed — test_03 was skipped (no ready template)")
        self.assertIsNotNone(self.__class__.volume,
                             "Volume absent — test_02 must pass first")

        vm = self.__class__.vm
        vol = self.__class__.volume

        cmd = stopVirtualMachineAPI.stopVirtualMachineCmd()
        cmd.id = vm.id
        self.apiClient.stopVirtualMachine(cmd)

        result = self._poll_vm_state(vm.id, "Stopped", timeout=300)
        self.assertEqual(
            result.state, "Stopped",
            "VM should be 'Stopped', got '%s'" % result.state
        )

        # ONTAP: FlexVol must remain online — NFS export is not torn down on VM stop
        pool = self.__class__.pool
        ontap_vol = self.ontap.get_volume(pool.name)
        self.assertIsNotNone(
            ontap_vol,
            "ONTAP FlexVol '%s' disappeared after VM stop" % pool.name
        )
        self.assertEqual(
            ontap_vol.get("state"), "online",
            "ONTAP FlexVol should remain 'online' after VM stop, "
            "got '%s'" % ontap_vol.get("state")
        )

        # CloudStack: volume must still be attached (virtualmachineid set)
        cmd_list = listVolumesAPI.listVolumesCmd()
        cmd_list.id = vol.id
        vols = self.apiClient.listVolumes(cmd_list)
        vol_vmid = getattr(vols[0], "virtualmachineid", None) if vols else None
        self.assertEqual(
            vol_vmid, vm.id,
            "Volume should still be attached to VM %s after stop, "
            "got virtualmachineid=%s" % (vm.id, vol_vmid)
        )

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Step 06 - Grow attached volume while VM is stopped
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_06_grow_stopped_vm_volume(self):
        """
        Grow the attached NFS3 volume while its managed KVM VM is stopped.
        Verifies:
          - CloudStack reports the target size and Ready state
          - KVM reports the target qcow2 virtual size
          - The backing file remains present in the ONTAP FlexVol
        """
        if self.__class__.vm is None:
            self.skipTest("VM not deployed — test_03 was skipped")
        self.assertIsNotNone(self.__class__.volume,
                             "Volume absent — test_02 must pass first")

        target_size = self.__class__.target_volume_size
        self._resize_volume(
            self.__class__.volume.id, target_size // (1024 ** 3))

        volume = self._poll_volume_size(
            self.__class__.volume.id, target_size)
        self.assertIsNotNone(
            volume, "CloudStack did not report the grown volume size")

        # KVM: qcow2 virtual size must reflect the new allocation
        backend_size = self._get_qcow2_virtual_size(
            self.__class__.pool.id, self.__class__.volume_path)
        self.assertEqual(
            backend_size, target_size,
            "KVM qcow2 virtual size does not match the requested size")

        # DB: cloud.volumes.size must be updated by the driver's volumeDao call
        db_size = self._get_db_volume_size(self.__class__.volume.id)
        self.assertEqual(
            db_size, target_size,
            "cloud DB volumes.size (%s) does not match target (%s) after grow"
            % (db_size, target_size))

        # ONTAP REST: backing file must still be present in the FlexVol.
        # Note: ONTAP's file-API returns bytes_used (actual disk blocks), NOT
        # the qcow2 virtual size, so the host-side qemu-img check above is the
        # correct NFS3 backend verification for virtual size.
        files = self.ontap.list_files_in_volume(self.__class__.pool.name)
        self.assertIn(
            self.__class__.volume_path, files,
            "NFS3 backing file disappeared from ONTAP after resize")

    # ------------------------------------------------------------------
    # Step 07 - Shrink must fail
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_07_shrink_rejected(self):
        """
        Attempt to shrink the grown NFS3 volume back to its initial size.
        Verifies:
          - CloudStack rejects qcow2 shrink even with shrinkok=true
          - CloudStack and qcow2 sizes remain at the grown value
        """
        if self.__class__.vm is None:
            self.skipTest("VM not deployed — test_03 was skipped")
        self.assertIsNotNone(self.__class__.volume,
                             "Volume absent — test_02 must pass first")
        self.assertEqual(
            self._get_db_volume_size(self.__class__.volume.id),
            self.__class__.target_volume_size,
            "Volume was not grown to the target size — test_06 must pass "
            "before the shrink check")

        initial_gib = self.__class__.initial_volume_size // (1024 ** 3)
        with self.assertRaises(Exception) as context:
            self._resize_volume(
                self.__class__.volume.id, initial_gib, shrink_ok=True)
        self.assertIn(
            "Unable to shrink volumes of type QCOW2", str(context.exception),
            "Shrink failed for an unexpected reason")

        volume = self._poll_volume_size(
            self.__class__.volume.id, self.__class__.target_volume_size)
        self.assertIsNotNone(
            volume, "CloudStack volume size changed after rejected shrink")

        # DB: size must remain at grown value after rejected shrink
        db_size = self._get_db_volume_size(self.__class__.volume.id)
        self.assertEqual(
            db_size, self.__class__.target_volume_size,
            "cloud DB volumes.size did not remain at the grown target after "
            "the rejected NFS3 shrink")

        backend_size = self._get_qcow2_virtual_size(
            self.__class__.pool.id, self.__class__.volume_path)
        self.assertEqual(
            backend_size, self.__class__.target_volume_size,
            "qcow2 virtual size changed after rejected shrink")

    # Step 08 - Start VM — volume accessible; FlexVol online
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_08_start_vm_volume_accessible(self):
        """
        Start the stopped VM.
        Verifies:
          - VM reaches Running state
          - ONTAP: FlexVol still online
          - CloudStack: volume virtualmachineid still set (volume remains attached)
          - VM remains 'Running' after start
        """
        if self.__class__.vm is None:
            self.skipTest("VM not deployed — test_03 was skipped (no ready template)")
        self.assertIsNotNone(self.__class__.volume,
                             "Volume absent — test_02 must pass first")

        vm = self.__class__.vm
        vol = self.__class__.volume

        self._start_vm(vm.id)

        result = self._poll_vm_state(vm.id, "Running", timeout=300)
        self.assertEqual(
            result.state, "Running",
            "VM should be 'Running' after start, got '%s'" % result.state
        )

        # ONTAP: FlexVol must remain online after VM start
        pool = self.__class__.pool
        ontap_vol = self.ontap.get_volume(pool.name)
        self.assertIsNotNone(
            ontap_vol,
            "ONTAP FlexVol '%s' not found after VM start" % pool.name
        )
        self.assertEqual(
            ontap_vol.get("state"), "online",
            "ONTAP FlexVol should be 'online' after VM start, "
            "got '%s'" % ontap_vol.get("state")
        )

        # CloudStack: volume must still be attached to the VM
        cmd_list = listVolumesAPI.listVolumesCmd()
        cmd_list.id = vol.id
        vols = self.apiClient.listVolumes(cmd_list)
        vol_vmid = getattr(vols[0], "virtualmachineid", None) if vols else None
        self.assertEqual(
            vol_vmid, vm.id,
            "Volume should still be attached to VM %s after start, "
            "got virtualmachineid=%s" % (vm.id, vol_vmid)
        )

        instance_name = getattr(result, "instancename", None)
        self.assertIsNotNone(
            instance_name, "Running VM response did not include instancename")
        self.assertEqual(
            self._get_vm_data_disk_capacity(instance_name),
            self.__class__.target_volume_size,
            "KVM data-disk capacity does not reflect the NFS3 resize")

    # ------------------------------------------------------------------
    # Step 09 - Guest SSH access for snapshot checks
    # ------------------------------------------------------------------

    @attr(tags=[TAG], required_hardware=True)
    def test_09_open_ssh_and_write_root_data_files(self):
        """
        Prepare the running VM for snapshot checks.
        Verifies:
          - ROOT and DATA volumes are both on the ONTAP test pool
          - SSH login (ontap.cfg templateUsername/templatePassword) works
            through a port forward on the network's source-NAT IP
          - The DATA disk can be formatted, mounted and written
        """
        self.step_09_open_ssh_and_write_root_data_files()

    # ------------------------------------------------------------------
    # Steps 10-13 - VM snapshots
    # ------------------------------------------------------------------

    @attr(tags=[TAG], required_hardware=True)
    def test_10_vm_snapshot_create_running(self):
        """
        VMS-01: VM snapshot of the running VM (ROOT + DATA on one FlexVol).
        Writes before-s1, then snapshots. The snapshot is kept for step 12.
        Verifies: state Ready; VM stays Running; one new FlexVol snapshot.
        """
        vm = self._require_snapshot_vm()
        self.__class__.token_s1 = new_token("before-s1")
        self._write_marker(self.__class__.token_s1, disks=("ROOT", "DATA"))
        before = self._ontap_snap_names()
        snap = self._take_vm_snapshot(vm.id)
        self.assertEqual(self._vm_state(vm.id), "Running")
        new = self._assert_new_ontap_snaps(before, [snap], "vm", "VM snapshot")
        self._keep_vm_snapshot(snap, new, "vm_snap_running")

    @attr(tags=[TAG], required_hardware=True)
    def test_11_vm_snapshot_create_stopped(self):
        """
        VMS-03: VM snapshot of the stopped VM.
        Writes before-s2 while Running, then stops and snapshots.
        The snapshot is kept for step 12.
        Verifies: state Ready; VM stays Stopped; one new FlexVol snapshot.
        """
        vm = self._require_snapshot_vm()
        self.__class__.token_s2 = new_token("before-s2")
        self._write_marker(self.__class__.token_s2, disks=("ROOT", "DATA"))
        self._stop_vm(vm.id)
        before = self._ontap_snap_names()
        snap = self._take_vm_snapshot(vm.id)
        self.assertEqual(self._vm_state(vm.id), "Stopped")
        new = self._assert_new_ontap_snaps(before, [snap], "vm", "VM snapshot (Stopped)")
        self._keep_vm_snapshot(snap, new, "vm_snap_stopped")

    @attr(tags=[TAG], required_hardware=True)
    def test_12_vm_snapshot_s1_running_s2_stopped_revert(self):
        """
        VMS-09 (NFS ROOT + NFS DATA on the same pool): revert to the running
        snapshot from step 10, then to the stopped snapshot from step 11.
        Verifies:
          - After revert to S1: ROOT and DATA hold before-s1
          - After revert to S2: ROOT and DATA hold before-s2
          - Both FlexVol snapshots survive the reverts
          - Both VM snapshots are then deleted while the VM is still running
        """
        if self.__class__.vm is None:
            self.skipTest("VM not deployed — test_03 was skipped (no ready template)")
        if self.__class__.vm_ssh is None:
            self.skipTest("Guest SSH not set up — test_09 must pass first")
        s1, s2, token_a, token_b, ontap_names = self._adopt_kept_vm_snapshots()
        vm = self.__class__.vm

        self._stop_vm(vm.id)
        VmSnapshot.revertToSnapshot(self.apiClient, s1.id)
        self._start_vm(vm.id)
        self._assert_marker(token_a, disk="ROOT", msg="after revert to S1")
        self._assert_marker(token_a, disk="DATA", msg="after revert to S1")
        self.assertEqual(len(self._vm_snapshots_of(vm.id)), 2, "S2 should still be listed")

        self._stop_vm(vm.id)
        VmSnapshot.revertToSnapshot(self.apiClient, s2.id)
        self._start_vm(vm.id)
        self._assert_marker(token_b, disk="ROOT", msg="after revert to S2")
        self._assert_marker(token_b, disk="DATA", msg="after revert to S2")
        self._assert_ontap_snaps_present(ontap_names, "after both reverts")

        self._delete_vm_snapshot_while_running(
            vm, s1, self._ontap_names_for_snap(ontap_names, s1, "vm"), token_b)
        self._delete_vm_snapshot_while_running(
            vm, s2, self._ontap_names_for_snap(ontap_names, s2, "vm"), token_b)

    @attr(tags=[TAG], required_hardware=True)
    def test_13_vm_snapshot_duplicate_requests(self):
        """
        VMS-53: two VM snapshot requests for the same VM at the same time.
        A rejected request is retried on its own; one that already succeeded
        is not repeated.
        Verifies: both succeed and are Ready; two new FlexVol snapshots.
        """
        vm = self._require_snapshot_vm()
        before = self._ontap_snap_names()
        pending = [
            lambda: VmSnapshot.create(self.apiClient, vm.id, snapshotmemory="false",
                                      name="ontap_dup_a_%d" % random.randint(0, 99999)),
            lambda: VmSnapshot.create(self.apiClient, vm.id, snapshotmemory="false",
                                      name="ontap_dup_b_%d" % random.randint(0, 99999)),
        ]
        ok = []
        last_errors = []
        attempts = 3
        for attempt in range(1, attempts + 1):
            results = _run_concurrent(*pending)
            last_errors = []
            still_pending = []
            retryable = True
            for fn, (result, exc) in zip(pending, results):
                if exc is None and result is not None:
                    ok.append(result)
                    self._vm_snapshot_ids.append(result.id)
                    continue
                last_errors.append(exc)
                if exc is None or not _is_rejected(exc):
                    retryable = False
                still_pending.append(fn)
            pending = still_pending
            if not pending:
                break
            if not retryable or attempt == attempts:
                break
            logger.warning("duplicate VM snapshot rejected, retry %d/%d: %s",
                           attempt, attempts, last_errors)
            time.sleep(15)
        self.assertFalse(pending,
                         "Duplicate VM snapshot requests failed: %s" % last_errors)
        self.assertEqual(len(ok), 2, "Expected both VM snapshots to succeed; "
                         "got %d" % len(ok))
        for snap in ok:
            self.assertEqual(snap.state, "Ready")
            self.assertEqual(snap.virtualmachineid, vm.id)
        self._assert_new_ontap_snaps(before, ok, "vm", "duplicate VM snapshot requests")

    # ------------------------------------------------------------------
    # Steps 14-16 - Second VM on the same pool: isolation and concurrency
    # ------------------------------------------------------------------

    @attr(tags=[TAG], required_hardware=True)
    def test_14_deploy_second_vm(self):
        """
        Deploy a second VM whose ROOT disk is on the same ONTAP pool.
        Verifies: VM Running; ROOT on the test pool; SSH works.
        """
        self.step_19_deploy_second_vm()

    @attr(tags=[TAG], required_hardware=True)
    def test_15_concurrent_vm_snapshots_two_vms(self):
        """
        VMS-54: VM snapshots on two VMs of the same NFS pool at the same time.
        Verifies: both Ready and owned by their VMs; two distinct new FlexVol
        snapshots.
        """
        vm = self._require_snapshot_vm()
        vm2 = self._require_second_vm()
        before = self._ontap_snap_names()
        results = _run_concurrent(
            lambda: VmSnapshot.create(self.apiClient, vm.id, snapshotmemory="false",
                                      name="ontap_cc_a_%d" % random.randint(0, 99999)),
            lambda: VmSnapshot.create(self.apiClient, vm2.id, snapshotmemory="false",
                                      name="ontap_cc_b_%d" % random.randint(0, 99999)),
        )
        self._vm_snapshot_ids.extend(s.id for s, _ in results if s is not None)
        errors = [e for _, e in results if e is not None]
        self.assertFalse(errors, "Concurrent VM snapshots failed: %s" % errors)
        snap_a, snap_b = results[0][0], results[1][0]
        self.assertEqual(snap_a.state, "Ready")
        self.assertEqual(snap_b.state, "Ready")
        self.assertEqual(snap_a.virtualmachineid, vm.id)
        self.assertEqual(snap_b.virtualmachineid, vm2.id)
        self._assert_new_ontap_snaps(before, [snap_a, snap_b], "vm", "concurrent VM snapshots")

    @attr(tags=[TAG], required_hardware=True)
    def test_16_concurrent_vm_snapshot_and_revert(self):
        """
        VM snapshot of VM-A while VM-B reverts to its VM snapshot, at the same time.
        A rejected snapshot or revert is retried on its own.
        Verifies: VM-A snapshot Ready with its own FlexVol snapshot; VM-B is
        back at its snapshot; VM-A data unchanged.
        """
        vm = self._require_snapshot_vm()
        vm2 = self._require_second_vm()
        a1 = new_token("vm-a-current-data")
        b1 = new_token("vm-b-before-snapshot")
        b2 = new_token("vm-b-after-snapshot")
        self._write_marker(a1)
        self._write_marker(b1, which="vm2")
        snap_b = self._take_vm_snapshot(vm2.id)
        self._write_marker(b2, which="vm2")
        self._stop_vm(vm2.id)
        before = self._ontap_snap_names()

        snap_a = _snapshot_and_revert_with_retry(
            lambda: VmSnapshot.create(self.apiClient, vm.id, snapshotmemory="false",
                                      name="ontap_ccr_%d" % random.randint(0, 99999)),
            lambda: VmSnapshot.revertToSnapshot(self.apiClient, snap_b.id),
        )
        self._vm_snapshot_ids.append(snap_a.id)
        self.assertEqual(snap_a.state, "Ready")
        self._assert_new_ontap_snaps(before, [snap_a], "vm", "VM-A snapshot during VM-B revert")

        self._start_vm(vm2.id)
        self._assert_marker(b1, which="vm2", msg="VM-B after revert")
        self._assert_marker(a1, msg="VM-A during VM-B revert")

    # ------------------------------------------------------------------
    # Step 17 - Detach ONTAP data volume from the VM
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_17_detach_volume_from_vm(self):
        """
        Detach the ONTAP data volume from the running VM.
        Verifies:
          - Volume state returns to 'Ready' in CloudStack
          - Volume no longer lists the VM's ID
          - VM remains 'Running'
          - ONTAP: FlexVol remains online
          - ONTAP: NFS3 volume data file persists in FlexVol after detach
        """
        if self.__class__.vm is None:
            self.skipTest("VM not deployed — test_03 was skipped (no ready template)")
        self.assertIsNotNone(self.__class__.volume,
                             "Volume absent — test_02 must pass first")

        vm = self.__class__.vm
        vol = self.__class__.volume

        cmd = detachVolumeAPI.detachVolumeCmd()
        cmd.id = vol.id

        max_timeout = 180
        interval = 10
        deadline = time.time() + max_timeout
        last_exc = None
        while True:
            try:
                self.apiClient.detachVolume(cmd)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                time.sleep(min(interval, remaining))
                interval = min(interval * 2, max_timeout)
        if last_exc is not None:
            raise last_exc

        # On ONTAP/NFS shared storage the volume state stays 'Ready' throughout.
        # Poll until virtualmachineid is cleared instead.
        deadline = time.time() + 120
        vol_vmid = "pending"
        while time.time() < deadline:
            vols = self.apiClient.listVolumes(_list_vols_cmd(vol.id))
            vol_vmid = getattr(vols[0], "virtualmachineid", None) if vols else None
            if not vol_vmid:
                break
            time.sleep(5)

        self.assertIsNone(
            vol_vmid,
            "Volume should have no virtualmachineid after detach, got '%s'"
            % vol_vmid
        )

        # VM must still be Running
        vm_obj = self._poll_vm_state(vm.id, "Running", timeout=30)
        self.assertEqual(vm_obj.state, "Running",
                         "VM should still be 'Running' after volume detach")

        # ONTAP FlexVol must remain online
        pool = self.__class__.pool
        ontap_vol = self.ontap.get_volume(pool.name)
        self.assertIsNotNone(
            ontap_vol, "ONTAP FlexVol not found after detach")
        self.assertEqual(
            ontap_vol.get("state"), "online",
            "ONTAP FlexVol should be 'online' after detach"
        )

        # ONTAP: NFS3 volume data file must still exist after detach — the file
        # is only removed when deleteVolume is called, not on detach.
        files = self.ontap.list_files_in_volume(pool.name)
        vol_file = next((f for f in files if vol.id in f), None)
        self.assertIsNotNone(
            vol_file,
            "Volume data file for '%s' should persist in FlexVol '%s' after "
            "detach; files present: %s" % (vol.id, pool.name, files)
        )

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Step 18 - Grow detached data volume
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_18_grow_detached_volume(self):
        """Grow the materialized qcow2 after it has been detached."""
        self.assertIsNotNone(self.__class__.volume,
                             "Volume absent — test_02 must pass first")
        detached_target = self.__class__.target_volume_size + (1024 ** 3)
        self._resize_volume(
            self.__class__.volume.id, detached_target // (1024 ** 3))

        self._poll_volume_size(self.__class__.volume.id, detached_target)
        self.assertEqual(
            self._get_db_volume_size(self.__class__.volume.id),
            detached_target,
            "DB size does not match detached NFS3 grow target")
        self.assertEqual(
            self._get_qcow2_virtual_size(
                self.__class__.pool.id, self.__class__.volume_path),
            detached_target,
            "qcow2 virtual size does not match detached grow target")
        self.__class__.target_volume_size = detached_target

    # ------------------------------------------------------------------
    # Step 19 - Destroy the second VM while it still has a VM snapshot
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_19_destroy_vm_with_vm_snapshot(self):
        """
        VMS-38: destroy (expunge) the second VM while it still has a VM snapshot.
        Verifies: destroy succeeds; the VM snapshot is no longer listed; its
        FlexVol snapshot is removed from ONTAP.
        """
        self._require_snapshot_vm()
        vm2 = self._require_second_vm()
        before = self._ontap_snap_names()
        snap = self._take_vm_snapshot(vm2.id)
        new = self._assert_new_ontap_snaps(before, [snap], "vm", "second VM snapshot")

        cmd = destroyVirtualMachineAPI.destroyVirtualMachineCmd()
        cmd.id = vm2.id
        cmd.expunge = True
        self.apiClient.destroyVirtualMachine(cmd)
        self.__class__.vm2 = None
        self.__class__.vm2_ssh = None
        self._vm_snapshot_ids.remove(snap.id)

        deadline = time.time() + 300
        while time.time() < deadline and self._vm_snapshots_of(vm2.id):
            time.sleep(10)
        self.assertFalse(self._vm_snapshots_of(vm2.id),
                         "VM snapshot still listed after destroying its VM")
        self._wait_ontap_snaps_gone(new)

    # ------------------------------------------------------------------
    # Step 20 - Destroy VM, delete volume, delete pool
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_20_destroy_vm_and_cleanup(self):
        """
        Destroy the VM, delete the ONTAP data volume, enter maintenance,
        then force-delete the pool.
        Verifies:
          - VM is destroyed/expunged from CloudStack
          - Template cache survives VM delete: template_spool_ref still Ready
            and the cache file is still on the FlexVol
          - Volume is deleted from CloudStack
          - ONTAP: NFS3 volume data file removed from FlexVol after deleteVolume
          - Pool (still holding the template cache) is removed from CloudStack
          - ONTAP: FlexVol is deleted after pool removal
          - ONTAP: Export policy is removed after pool removal
        """
        self.step_27_destroy_vm_and_cleanup()


def _run_concurrent(*callables):
    """Start all callables at the same moment; return [(result, exception)]."""
    results = [(None, None)] * len(callables)
    barrier = threading.Barrier(len(callables))

    def worker(index, fn):
        try:
            barrier.wait(timeout=60)
            results[index] = (fn(), None)
        except Exception as exc:
            results[index] = (None, exc)

    threads = [threading.Thread(target=worker, args=(i, fn))
               for i, fn in enumerate(callables)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def _snapshot_and_revert_with_retry(snapshot_fn, revert_fn, attempts=3, pause=15):
    """Run a snapshot and a revert together.

    A call that is rejected is retried on its own. A call that already
    succeeded is not repeated. Returns the snapshot from snapshot_fn.
    """
    snap = None
    reverted = False
    last_errors = []
    for attempt in range(1, attempts + 1):
        jobs = []
        if snap is None:
            jobs.append(("snapshot", snapshot_fn))
        if not reverted:
            jobs.append(("revert", revert_fn))
        results = _run_concurrent(*(fn for _, fn in jobs))
        last_errors = []
        retryable = True
        for (kind, _), (result, exc) in zip(jobs, results):
            if exc is None:
                if kind == "snapshot":
                    snap = result
                else:
                    reverted = True
                continue
            last_errors.append("%s: %s" % (kind, exc))
            if not _is_rejected(exc):
                retryable = False
        if snap is not None and reverted:
            return snap
        if not retryable or attempt == attempts:
            break
        logger.warning("snapshot/revert rejected, retry %d/%d: %s",
                       attempt, attempts, last_errors)
        time.sleep(pause)
    raise AssertionError(
        "Snapshot-while-revert failed after %d attempt(s): %s"
        % (attempt, last_errors))
