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
Snapshot-to-volume integration tests for ONTAP NFS3 primary storage (Marvin).

Create volumes from ROOT and DATA volume snapshots of a running VM, attach them to
VMs, and check each new volume in CloudStack and in ONTAP.

Tests are numbered test_01 ... test_32 and must run in that order.  Each step
builds on the shared state established by the previous step.

Workflow:
  01  Create the NFS3 primary storage pool on ONTAP
  02  Create and attach the data volume, deploy VM-A, and write ROOT and DATA files
  03  Deploy VM-B on the same pool
  04  Create a DATADISK (QCOW2) volume from a ROOT snapshot of VM-A
  05  Create a volume from a DATA snapshot; attach it and verify its marker
  06  Move a clone from VM-A to VM-B and verify its data
  07  Verify a clone is independent of its source
  08  Reject createVolume from a VM snapshot ID
  09  Reject a ROOT-snapshot clone with a smaller offering
  10  Reject attaching one clone to two VMs
  11  Delete a DATA snapshot while createVolume is in flight; no orphaned file
  12  Create a DATA-snapshot volume with the source offering and size
  13  Reject createVolume from a DATA snapshot with a disk offering
  14  Create three volumes concurrently from one snapshot
  15  Create a volume after its source volume is deleted
  16  Create a volume from a snapshot of a clone
  17  Reject createVolume when its FlexVol snapshot is missing
  18  Reject createVolume while the pool is Disabled; succeed once Up
  19  Reject createVolume with a nonexistent snapshot ID
  20  Reject createVolume when only another pool is available
  21  Reject createVolume when required snapshot metadata is missing
  22  Create a ROOT-snapshot volume with a larger disk offering
  23  Deploy VM-Q with a QoS ROOT disk, create a QoS DATA volume, attach it to VM-Q and write a marker
  24  Create a DATADISK (QCOW2) volume from a ROOT snapshot of VM-Q; it gets the ROOT QoS policy
  25  Create a volume from a snapshot of the QoS DATA volume; attach it to VM-Q and verify its marker and QoS policy
  26  Reject a ROOT-snapshot clone of VM-Q with a smaller QoS offering; no ONTAP policy is left behind
  27  Create a ROOT-snapshot volume of VM-Q with a larger QoS disk offering
  28  Create a volume from a snapshot of a QoS clone; it gets the QoS policy
  29  Create a ROOT-snapshot clone with a unique QoS offering and delete it; its QoS policy is removed
  30  Clone a ROOT snapshot with min and max IOPS (applied on AFF, rejected on FAS)
  31  Reject a clone exceeding the storage pool's IOPS capacity
  32  Destroy the VMs, delete the QoS and data volumes and the pool
Setup and cleanup steps are shared with the VM suite; see helpers/snapshot_helper.py.

Guest login for the CentOS 5.5 template comes from ontap.cfg
(cloudstack.templateUsername / templatePassword); see guest_ssh.py.

Running:
  bash test/integration/plugins/ontap/run_tests.sh nfs3_snapshot_to_volume

Note: Tests share class-level state (sequential).  Always run the full suite.
"""

import logging
import random
import uuid
from concurrent.futures import ThreadPoolExecutor

from nose.plugins.attrib import attr

from marvin.cloudstackAPI import (
    attachVolume as attachVolumeAPI,
    createVolume as createVolumeAPI,
    deleteVolume as deleteVolumeAPI,
    listVolumes as listVolumesAPI,
)
from marvin.lib.base import DiskOffering, Snapshot
from marvin.codes import JOB_SUCCEEDED

from guest_ssh import new_token

from helpers.snapshot_helper import (
    REQUIRED_SNAPSHOT_DETAILS,
    FAILED_VOLUME_STATES,
    ROOT_QOS_MAX_IOPS,
    SNAPSHOT_QOS_MAX_IOPS,
    OntapSnapshotBase,
    _guest_disk_names,
)
from ontap_test_base import _list_vols_cmd


logger = logging.getLogger("TestOntapNfs3SnapshotToVolume")

TAG = "nfs3_snapshot_to_volume"



# Size of the seeded source file for a volume that is never attached.
SOURCE_FILE_BYTES = 4 * 1024 * 1024

class TestOntapNfs3SnapshotToVolume(OntapSnapshotBase):
    """
    Create volumes from snapshots on the ONTAP NFS3 pool and attach them to VMs.

    All tests are sequential; state is carried on class attributes.
    """

    PROTOCOL = "NFS3"
    WITH_QOS = True

    def _clone_object_exists(self, clone):
        """The clone's file is named after the volume UUID, inside the pool's FlexVol."""
        return any(clone.id in name for name in self._pool_objects_of(self.__class__.pool))

    def _pool_objects_of(self, pool):
        """Names of the files in the pool's FlexVol."""
        return set(self.ontap.list_files_in_volume(pool.name))

    def _seed_volume_file(self, vol):
        """Write a file named after the volume UUID, as attach would create it.

        A data volume gets its FlexVol file only when it is attached.  A volume
        created here and never attached has nothing for ONTAP to snapshot or
        clone, so its file is written directly.
        """
        self.ontap.write_file_in_volume(self.__class__.pool.name, vol.id,
                                        SOURCE_FILE_BYTES)
        self.assertTrue(self._clone_object_exists(vol),
                        "Seeded file for volume %s not found in the FlexVol" % vol.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_01_create_nfs3_pool(self):
        """Create the NFS3 primary storage pool on ONTAP."""
        self.step_01_create_pool()

    @attr(tags=[TAG], required_hardware=True)
    def test_02_prepare_vm_with_data_volume(self):
        """Create the data volume, deploy the VM, attach it, and write ROOT and DATA files."""
        self.step_02_create_ontap_data_volume()
        self.step_03_deploy_vm()
        self.step_04_attach_volume_to_vm()
        self.step_09_open_ssh_and_write_root_data_files()

    @attr(tags=[TAG], required_hardware=True)
    def test_03_deploy_second_vm(self):
        """Deploy a second VM on the same ONTAP pool."""
        self.step_19_deploy_second_vm()

    @attr(tags=[TAG], required_hardware=True)
    def test_04_create_volume_from_root_snapshot(self):
        """
        Create a volume from a ROOT volume snapshot of the running VM.
        Verifies:
          - the new volume reaches Ready on the ONTAP test pool
          - CloudStack records it as DATADISK (not ROOT) with format QCOW2
          - ONTAP has a file for it inside the pool's FlexVol
        """
        vm = self._require_snapshot_vm()
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(self._root_volume_for_vm(vm.id).id)
        self._assert_new_ontap_snaps(before, [snap], "volume", "ROOT snapshot for clone")

        clone = self._create_clone(snap.id)
        try:
            self.assertEqual(getattr(clone, "type", None), "DATADISK",
                             "Clone of a ROOT snapshot is %r, expected DATADISK"
                             % getattr(clone, "type", None))
            self.assertEqual(getattr(clone, "storageid", None), self.__class__.pool.id,
                             "Clone of a ROOT snapshot is not on the ONTAP test pool")
            self.assertEqual(self._db_volume_format(clone.id), "QCOW2",
                             "Clone of a ROOT snapshot is not QCOW2 in the volumes table")
            self.assertTrue(self._clone_object_exists(clone),
                            "ONTAP file for the clone of a ROOT snapshot is missing")
        finally:
            self._remove_clone(clone)
        self._wait_clone_object_gone(clone)

    @attr(tags=[TAG], required_hardware=True)
    def test_05_create_volume_from_data_snapshot(self):
        """
        Create a volume from a DATA volume snapshot, attach it to the running VM
        and read the snapshot-time marker from it.
        Verifies:
          - the clone reaches Ready and has its own file in ONTAP
          - the clone holds the token written before the snapshot, not the one
            written after it
          - the clone detaches and is deleted, and its file is removed
        """
        vm = self._require_snapshot_vm()
        self._require_data_attached(vm)
        token_snap = new_token("clone-snapshot-time")
        token_after = new_token("clone-after-snapshot")
        self._write_marker(token_snap, disks=("DATA",))
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(self.__class__.volume.id)
        self._assert_new_ontap_snaps(before, [snap], "volume", "DATA snapshot for clone")
        self._write_marker(token_after, disks=("DATA",))

        clone = self._create_clone(snap.id)
        try:
            self.assertTrue(self._clone_object_exists(clone),
                            "ONTAP file for the data clone is missing")
            dev = self._attach_clone(clone, vm.id, "vm")
            found = self._clone_marker("vm", dev)
            self.assertEqual(
                found, token_snap,
                "Clone marker is %r, expected snapshot-time %r (post-snapshot token was %r)"
                % (found, token_snap, token_after))
            self._detach_clone(clone)
        finally:
            self._remove_clone(clone)
        self._wait_clone_object_gone(clone)

    @attr(tags=[TAG], required_hardware=True)
    def test_06_detach_and_reattach_clone_on_second_vm(self):
        """
        Write to a clone attached to VM-A, detach it, attach it to VM-B and read
        the data back.
        Verifies:
          - the write made on VM-A is read back on VM-A
          - the clone's file stays in ONTAP while the clone is detached
          - the same data is read on VM-B after the reattach
        """
        vm = self._require_snapshot_vm()
        vm2 = self._require_second_vm()
        self._require_data_attached(vm)
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(self.__class__.volume.id)
        self._assert_new_ontap_snaps(before, [snap], "volume", "DATA snapshot for reattach")

        token = new_token("clone-written-on-vm-a")
        clone = self._create_clone(snap.id)
        try:
            dev = self._attach_clone(clone, vm.id, "vm")
            found = self._clone_marker("vm", dev, write=token)
            self.assertEqual(found, token, "Write on VM-A read back as %r, expected %r"
                             % (found, token))
            self._detach_clone(clone)
            self.assertTrue(self._clone_object_exists(clone),
                            "Clone file disappeared while the clone was detached")
            dev2 = self._attach_clone(clone, vm2.id, "vm2")
            found = self._clone_marker("vm2", dev2)
            self.assertEqual(found, token, "Data read on VM-B is %r, expected %r"
                             % (found, token))
        finally:
            self._remove_clone(clone)
        self._wait_clone_object_gone(clone)

    @attr(tags=[TAG], required_hardware=True)
    def test_07_clone_is_independent_of_source(self):
        """
        Write to a clone, then to its source, and check each side keeps its own data.
        Verifies:
          - the clone holds the snapshot-time token, not the one written after it
          - a write to the clone does not change the source DATA marker
          - a write to the source does not change the clone marker
        """
        vm = self._require_snapshot_vm()
        self._require_data_attached(vm)
        token_snap = new_token("independence-snapshot")
        token_src = new_token("independence-source-after")
        token_clone = new_token("independence-clone-write")
        token_src_final = new_token("independence-source-final")
        self._write_marker(token_snap, disks=("DATA",))
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(self.__class__.volume.id)
        self._assert_new_ontap_snaps(before, [snap], "volume", "DATA snapshot for independence")
        self._write_marker(token_src, disks=("DATA",))

        clone = self._create_clone(snap.id)
        try:
            dev = self._attach_clone(clone, vm.id, "vm")
            found = self._clone_marker("vm", dev)
            self.assertEqual(found, token_snap,
                             "Clone marker is %r, expected snapshot-time %r"
                             % (found, token_snap))
            self._clone_marker("vm", dev, write=token_clone)
            self._assert_marker(token_src, disk="DATA", msg="after write to the clone")
            self._write_marker(token_src_final, disks=("DATA",))
            found = self._clone_marker("vm", dev)
            self.assertEqual(found, token_clone,
                             "Clone marker changed after a source write: %r, expected %r"
                             % (found, token_clone))
            self._detach_clone(clone)
        finally:
            self._remove_clone(clone)
        self._wait_clone_object_gone(clone)

    @attr(tags=[TAG], required_hardware=True)
    def test_08_reject_clone_from_vm_snapshot(self):
        """
        Pass a VM snapshot ID to createVolume.
        Verifies:
          - the request is rejected
          - no volume record is left behind and no file is added to the FlexVol
          - the VM snapshot is still Ready
        """
        vm = self._require_snapshot_vm()
        before = self._ontap_snap_names()
        vm_snap = self._take_vm_snapshot_when_accepted(vm.id)
        self._assert_new_ontap_snaps(before, [vm_snap], "vm",
                                     "VM snapshot for rejected clone")

        message = self._expect_clone_rejected(vm_snap.id)
        logger.info("test_08: createVolume from a VM snapshot rejected: %s" % message)
        # CloudStack looks the ID up as a volume snapshot and does not find it.
        # The error must name snapshotid, so a storage-side failure cannot pass here.
        self.assertIn("snapshotid", message.lower(),
                      "Rejection does not name snapshotid: %s" % message)
        self.assertIn("does not exist", message.lower(),
                      "Rejection is not an unknown-snapshot error: %s" % message)

        listed = [s for s in self._vm_snapshots_of(vm.id) if s.id == vm_snap.id]
        self.assertTrue(listed and listed[0].state == "Ready",
                        "VM snapshot %s is not Ready after the rejected create" % vm_snap.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_09_reject_smaller_offering_for_root_snapshot(self):
        """
        Create a volume from a ROOT snapshot with a disk offering smaller than
        the ROOT disk.
        Verifies:
          - the request is rejected
          - no volume record is left behind and no file is added to the FlexVol
        """
        vm = self._require_snapshot_vm()
        root = self._root_volume_for_vm(vm.id)
        offering_gib = (int(root.size) - 1) // (1024 ** 3)
        if offering_gib < 1:
            self.skipTest("ROOT disk is %d bytes; no smaller offering of at least 1 GiB exists"
                          % int(root.size))
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(root.id)
        self._assert_new_ontap_snaps(before, [snap], "volume",
                                     "ROOT snapshot for rejected clone")

        small = DiskOffering.create(
            self.apiClient,
            {
                "name": "OntapNFS3VMSmallDO_%d" % random.randint(0, 99999),
                "displaytext": "Disk offering smaller than the ROOT disk",
                "disksize": offering_gib,
                "storagetype": "shared",
                "tags": self.__class__.pool_tags,
            },
        )
        self.__class__._cleanup.append(small)
        try:
            message = self._expect_clone_rejected(snap.id, disk_offering_id=small.id)
            logger.info("test_09: %d GiB offering for a %d byte ROOT snapshot rejected: %s"
                        % (offering_gib, int(root.size), message))
            self.assertIn("Invalid size for volume creation", message,
                          "Rejection is not the size check: %s" % message)
        finally:
            try:
                small.delete(self.apiClient)
                self.__class__._cleanup.remove(small)
            except Exception as exc:
                logger.warning("test_09: could not delete disk offering %s, "
                               "tearDownClass will retry: %s" % (small.id, exc))

    @attr(tags=[TAG], required_hardware=True)
    def test_10_reject_attach_of_attached_clone_to_second_vm(self):
        """
        Attach a clone to VM-A, then try to attach it to VM-B without detaching.
        Verifies:
          - the second attach is rejected as already attached
          - the clone still references VM-A
          - VM-A still reads the clone marker
          - the clone file stays in the FlexVol and no file is added
          - VM-B sees no new disk
        """
        vm = self._require_snapshot_vm()
        vm2 = self._require_second_vm()
        self._require_data_attached(vm)
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(self.__class__.volume.id)
        self._assert_new_ontap_snaps(before, [snap], "volume", "DATA snapshot for double attach")

        token = new_token("clone-attached-to-vm-a")
        clone = self._create_clone(snap.id)
        try:
            dev = self._attach_clone(clone, vm.id, "vm")
            found = self._clone_marker("vm", dev, write=token)
            self.assertEqual(found, token, "Write on VM-A read back as %r, expected %r"
                             % (found, token))
            files_before = self._pool_objects_of(self.__class__.pool)
            self.assertTrue(any(clone.id in name for name in files_before),
                            "Clone file is missing while attached to VM-A")
            with self._guest("vm2") as guest:
                vm2_disks_before = _guest_disk_names(guest)

            cmd = attachVolumeAPI.attachVolumeCmd()
            cmd.id = clone.id
            cmd.virtualmachineid = vm2.id
            try:
                self.apiClient.attachVolume(cmd)
            except Exception as exc:
                message = str(exc)
            else:
                self.fail("attachVolume of clone %s to VM-B was accepted while attached to VM-A"
                          % clone.id)
            logger.info("test_10: second attach rejected: %s" % message)
            # The admin attach path says "not attached to any VM"; the user path says "already attached".
            lowered = message.lower()
            self.assertTrue("not attached to any vm" in lowered or "already attached" in lowered,
                            "Rejection is not the attached-volume check: %s" % message)

            cmd = listVolumesAPI.listVolumesCmd()
            cmd.id = clone.id
            cmd.listall = True
            listed = self.apiClient.listVolumes(cmd) or []
            self.assertTrue(listed, "Clone %s is no longer listed" % clone.id)
            self.assertEqual(getattr(listed[0], "virtualmachineid", None), vm.id,
                             "Clone no longer references VM-A after the rejected attach")
            self.assertTrue(self._clone_object_exists(clone),
                            "Clone file disappeared after the rejected attach")
            added = self._pool_objects_of(self.__class__.pool) - files_before
            self.assertFalse(added, "File(s) added to the FlexVol by the rejected attach: %s"
                             % sorted(added))
            with self._guest("vm2") as guest:
                self.assertEqual(_guest_disk_names(guest), vm2_disks_before,
                                 "VM-B gained a disk after the rejected attach")
            found = self._clone_marker("vm", dev)
            self.assertEqual(found, token, "VM-A reads %r after the rejected attach, expected %r"
                             % (found, token))
            self._detach_clone(clone)
        finally:
            self._remove_clone(clone)
        self._wait_clone_object_gone(clone)

    @attr(tags=[TAG], required_hardware=True)
    def test_11_delete_snapshot_during_create(self):
        """
        Submit createVolume(snapshotid) without waiting for it, then delete the
        DATA snapshot while the create is still in progress.
        Verifies a deterministic outcome with no orphaned file:
          - if createVolume succeeds: the volume is Ready as QCOW2 and exactly
            one new file for it appears in the FlexVol; the clone and the
            snapshot are then removed in this step
          - if createVolume fails: no usable volume record is left behind, no
            file is added to the FlexVol, and the snapshot is removed from both
            CloudStack and ONTAP
          - the VM stays Running and the FlexVol file set returns to its baseline
        """
        vm = self._require_snapshot_vm()
        self._require_data_attached(vm)
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(self.__class__.volume.id)
        ontap_names = self._assert_new_ontap_snaps(before, [snap], "volume",
                                                   "DATA snapshot for delete race")

        files_before = self._pool_objects_of(self.__class__.pool)
        volumes_before = self._account_volume_ids()

        create_cmd = createVolumeAPI.createVolumeCmd()
        create_cmd.isAsync = "false"
        create_cmd.name = "%s_race_%d" % (self._vol_name_prefix, random.randint(0, 999999))
        create_cmd.zoneid = self.zone.id
        create_cmd.account = self.account.name
        create_cmd.domainid = self.domain.id
        create_cmd.snapshotid = snap.id
        submitted = self.apiClient.createVolume(create_cmd)
        self._extra_volume_ids.append(submitted.id)

        delete_rejected = False
        delete_err = None
        try:
            Snapshot({"id": snap.id}).delete(self.apiClient)
        except Exception as exc:
            delete_rejected = True
            delete_err = exc
            logger.info("test_11: deleteSnapshot during in-flight create refused: %s" % exc)

        job = self._wait_async_job(submitted.jobid)
        create_succeeded = (job.jobstatus == JOB_SUCCEEDED)
        logger.info("test_11: race finished (create_succeeded=%s, delete_rejected=%s)",
                    create_succeeded, delete_rejected)
        self.assertFalse(
            (not create_succeeded) and delete_rejected,
            "Both createVolume (jobstatus=%s) and deleteSnapshot (%s) failed"
            % (job.jobstatus, delete_err))

        if create_succeeded:
            clone = self._poll_volume_field(submitted.id, "state", "Ready", timeout=600)
            self.assertIsNotNone(
                clone, "Completed createVolume left volume %s not Ready" % submitted.id)
            self.assertEqual(self._db_volume_format(clone.id), "QCOW2",
                             "Race clone is not QCOW2 in the volumes table")
            self.assertEqual(self._account_volume_ids() - volumes_before, {clone.id},
                             "Account volume set does not match the single created clone")
            new_files = self._pool_objects_of(self.__class__.pool) - files_before
            self.assertEqual(
                len(new_files), 1,
                "Expected 1 new file for the clone, found %s (orphaned or missing file)"
                % sorted(new_files))
            self.assertIn(clone.id, next(iter(new_files)),
                          "New file %s does not match the clone %s"
                          % (sorted(new_files), clone.id))
            self._remove_clone(clone)
            self._wait_clone_object_gone(clone)
        else:
            vols = self.apiClient.listVolumes(_list_vols_cmd(submitted.id)) or []
            state = getattr(vols[0], "state", None) if vols else None
            self.assertTrue(state is None or state in FAILED_VOLUME_STATES,
                            "Failed createVolume left volume %s in state %s"
                            % (submitted.id, state))
            self.assertEqual(self._account_volume_ids(), volumes_before,
                             "Failed createVolume left a usable volume record behind")
            self.assertEqual(self._pool_objects_of(self.__class__.pool), files_before,
                             "Failed createVolume left a file in the FlexVol")
            if submitted.id in self._extra_volume_ids:
                self._extra_volume_ids.remove(submitted.id)

        # Remove the snapshot. The delete may already have been accepted during
        # the race, so only retry it while CloudStack still lists it.
        if self._volume_snapshot_listed(snap.id):
            self._delete_volume_snapshot_with_retry(snap.id)
        self._wait_until_gone(
            lambda: self._volume_snapshot_listed(snap.id),
            "Volume snapshot %s still listed after the race" % snap.id)
        if snap.id in self._volume_snapshot_ids:
            self._volume_snapshot_ids.remove(snap.id)
        self._created_ontap_snaps -= ontap_names
        self._wait_ontap_snaps_gone(ontap_names)

        self.assertEqual(self._pool_objects_of(self.__class__.pool), files_before,
                         "FlexVol file set after test_11 differs from baseline")
        self.assertEqual(self._vm_state(vm.id), "Running",
                         "VM is not Running after the delete race")

    @attr(tags=[TAG], required_hardware=True)
    def test_12_create_volume_keeps_offering_and_size(self):
        """
        createVolume(snapshotid) with no disk offering; the clone takes the source's.
        Verifies:
          - the clone is Ready as DATADISK and QCOW2 on the ONTAP test pool
          - the clone has the source disk offering and size
          - no cloneOfSnapshot volume detail is left on the clone
          - ONTAP: the clone has its own file; the source file stays
        """
        src = self._cs_volume(self.__class__.volume.id)
        snap = self._take_volume_snapshot_when_accepted(self.__class__.volume.id)
        clone = self._create_clone(snap.id)
        try:
            cloned = self._cs_volume(clone.id)
            self.assertIsNotNone(cloned, "Clone not listed in CloudStack")
            self.assertEqual(getattr(cloned, "type", None), "DATADISK",
                             "Clone type is %r, expected DATADISK" % getattr(cloned, "type", None))
            self.assertEqual(getattr(cloned, "storageid", None), self.__class__.pool.id,
                             "Clone is not on the ONTAP test pool")
            self.assertEqual(cloned.diskofferingid, src.diskofferingid,
                             "Clone disk offering %s, expected source offering %s"
                             % (cloned.diskofferingid, src.diskofferingid))
            self.assertEqual(int(cloned.size), int(src.size),
                             "Clone size %s, expected %s" % (cloned.size, src.size))
            self.assertEqual(self._db_volume_format(clone.id), "QCOW2",
                             "Clone is not QCOW2 in the volumes table")

            rows = self.__class__.dbConnection.execute(
                "SELECT id FROM volumes WHERE uuid = %s", params=(clone.id,))
            self.assertTrue(rows, "No volumes row for uuid %s" % clone.id)
            leftover = self.__class__.dbConnection.execute(
                "SELECT id FROM volume_details WHERE volume_id = %s AND name = %s",
                params=(rows[0][0], "cloneOfSnapshot"))
            self.assertFalse(leftover, "cloneOfSnapshot detail was left on the clone volume")
            self.assertTrue(self._clone_object_exists(self.__class__.volume),
                            "Source file disappeared after the clone was made")
        finally:
            self._remove_clone(clone)
        self._wait_clone_object_gone(clone)
        self._finish_volume_snapshot(snap.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_13_reject_disk_offering_with_snapshot(self):
        """
        Pass both snapshotid and diskofferingid to createVolume.  CloudStack only
        allows a disk offering with a ROOT volume snapshot; this snapshot is of a
        DATA volume.
        Verifies:
          - the request is rejected with the ROOT-only message
          - no volume record is left behind and no file is added to the FlexVol
        """
        snap = self._take_volume_snapshot_when_accepted(self.__class__.volume.id)
        message = self._expect_clone_rejected(
            snap.id, disk_offering_id=self.__class__.disk_offering_id)
        self.assertIn("Disk Offering ID cannot be passed", message,
                      "Rejection is not the ROOT-only disk offering rule: %s" % message)
        self._finish_volume_snapshot(snap.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_14_create_volumes_concurrently_from_snapshot(self):
        """
        Submit three createVolume(snapshotid) requests at the same moment.
        Verifies:
          - every request ends Ready as a DATADISK on the pool, and the three are distinct
          - exactly three new files appear, one per volume (no orphans)
        """
        snap = self._take_volume_snapshot_when_accepted(self.__class__.volume.id)
        before = self._pool_objects_of(self.__class__.pool)
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [executor.submit(self._attempt_clone, snap.id) for _ in range(3)]
            results = [f.result() for f in futures]
        for rejected, _ in results:
            self.assertFalse(rejected, "A concurrent createVolume from snapshot failed")
        volumes = [vol for _, vol in results]
        for vol in volumes:
            self.assertEqual(getattr(vol, "type", None), "DATADISK",
                             "Concurrent clone %s is not DATADISK" % vol.id)
            self.assertEqual(getattr(vol, "storageid", None), self.__class__.pool.id,
                             "Concurrent clone %s is not on the ONTAP test pool" % vol.id)
        self.assertEqual(len({v.id for v in volumes}), 3,
                         "Concurrent createVolume returned duplicate volumes")

        new = self._pool_objects_of(self.__class__.pool) - before
        self.assertEqual(len(new), 3,
                         "Expected 3 new files, found %s (orphans or missing clones)"
                         % sorted(new))
        for vol in volumes:
            matches = [name for name in new if vol.id in name]
            self.assertEqual(len(matches), 1,
                             "Volume %s has %d files, expected 1" % (vol.id, len(matches)))
        for vol in volumes:
            self._remove_clone(vol)
        for vol in volumes:
            self._wait_clone_object_gone(vol)
        self._finish_volume_snapshot(snap.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_15_create_volume_after_source_deleted(self):
        """
        Snapshot a second data volume, delete that volume, then create a volume
        from the kept snapshot.
        Verifies:
          - the deleted volume's file is removed from the FlexVol
          - the new clone is Ready as QCOW2 on the pool and has its own file
        """
        pool = self.__class__.pool
        src2 = self._create_volume(pool.id)
        self._extra_volume_ids.append(src2.id)
        src2 = self._poll_volume_field(src2.id, "state", "Ready", timeout=600)
        self.assertIsNotNone(src2, "Second source volume did not reach Ready")
        self._seed_volume_file(src2)
        snap2 = self._take_volume_snapshot_when_accepted(src2.id)

        cmd = deleteVolumeAPI.deleteVolumeCmd()
        cmd.id = src2.id
        self.apiClient.deleteVolume(cmd)
        self._extra_volume_ids.remove(src2.id)
        self._wait_until_gone(lambda: self._clone_object_exists(src2),
                              "File for deleted source %s still present" % src2.id)

        clone = self._create_clone(snap2.id)
        try:
            self.assertEqual(self._db_volume_format(clone.id), "QCOW2",
                             "Clone is not QCOW2 in the volumes table")
            self.assertTrue(self._clone_object_exists(clone),
                            "ONTAP file for the clone is missing")
        finally:
            self._remove_clone(clone)
        self._wait_clone_object_gone(clone)
        self._finish_volume_snapshot(snap2.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_16_create_volume_from_snapshot_of_clone(self):
        """
        Snapshot a clone of the DATA snapshot, then create a volume from that snapshot.
        Verifies:
          - the snapshot of the clone reaches BackedUp
          - the new volume is Ready as QCOW2 on the pool and has its own file
        """
        snap = self._take_volume_snapshot_when_accepted(self.__class__.volume.id)
        clone = self._create_clone(snap.id)
        clone_snap = self._take_volume_snapshot_when_accepted(clone.id)
        self.assertEqual(clone_snap.state, "BackedUp",
                         "Snapshot of the clone is %s, expected BackedUp" % clone_snap.state)

        new = self._create_clone(clone_snap.id)
        try:
            self.assertEqual(self._db_volume_format(new.id), "QCOW2",
                             "New volume is not QCOW2 in the volumes table")
            self.assertTrue(self._clone_object_exists(new),
                            "ONTAP file for the volume from the clone's snapshot is missing")
        finally:
            self._remove_clone(new)
        self._wait_clone_object_gone(new)
        self._finish_volume_snapshot(clone_snap.id)
        self._remove_clone(clone)
        self._wait_clone_object_gone(clone)
        self._finish_volume_snapshot(snap.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_17_reject_create_when_ontap_snapshot_missing(self):
        """
        CloudStack lists a snapshot as BackedUp, but its FlexVol snapshot was
        deleted directly on ONTAP.
        Verifies:
          - createVolume(snapshotid) fails
          - no volume record is left behind and no file is added to the FlexVol
        """
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot_when_accepted(self.__class__.volume.id)
        new = self._ontap_snap_names() - before
        self.assertEqual(len(new), 1, "Expected one new FlexVol snapshot, found %s" % sorted(new))
        ontap_name = new.pop()

        self.assertTrue(self.ontap.delete_snapshot(self.__class__.pool.name, ontap_name),
                        "FlexVol snapshot %s not found to delete" % ontap_name)
        self._wait_until_gone(lambda: ontap_name in self._ontap_snap_names(),
                              "FlexVol snapshot %s still present" % ontap_name)

        message = self._expect_clone_rejected(snap.id)
        logger.info("test_17: create from a snapshot missing on ONTAP rejected: %s" % message)

    @attr(tags=[TAG], required_hardware=True)
    def test_18_reject_create_on_disabled_pool(self):
        """
        Disable the pool; createVolume from the snapshot is rejected.  Enable the
        pool again; the same snapshot now gives a Ready clone.
        Verifies:
          - no file is added to the FlexVol while the pool is Disabled
          - after the pool is Up again, the clone is Ready as QCOW2 with its own file
        """
        pool = self.__class__.pool
        snap = self._take_volume_snapshot_when_accepted(self.__class__.volume.id)

        self._set_pool_enabled(pool.id, False)
        try:
            self._expect_clone_rejected(snap.id)
        finally:
            self._set_pool_enabled(pool.id, True)

        clone = self._create_clone(snap.id)
        try:
            self.assertEqual(self._db_volume_format(clone.id), "QCOW2",
                             "Clone is not QCOW2 in the volumes table")
            self.assertTrue(self._clone_object_exists(clone),
                            "ONTAP file for the clone is missing")
        finally:
            self._remove_clone(clone)
        self._wait_clone_object_gone(clone)
        self._finish_volume_snapshot(snap.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_19_reject_nonexistent_snapshot(self):
        """
        createVolume with a random snapshot UUID.
        Verifies:
          - the request is rejected as an unknown snapshotid
          - no volume record is left behind and no file is added to the FlexVol
        """
        message = self._expect_clone_rejected(str(uuid.uuid4()))
        logger.info("test_19: createVolume from an unknown snapshot rejected: %s" % message)
        self.assertIn("snapshotid", message.lower(),
                      "Rejection does not name snapshotid: %s" % message)
        self.assertIn("does not exist", message.lower(),
                      "Rejection is not an unknown-snapshot error: %s" % message)

    @attr(tags=[TAG], required_hardware=True)
    def test_20_reject_create_on_different_pool(self):
        """
        Create a second NFS3 pool and disable the suite pool, so the second pool
        is the only one the allocator can choose.  createVolume ignores storageid
        when snapshotid is given.  The suite pool is enabled again and the second
        pool removed at the end of the test.
        Verifies:
          - the request is rejected, because a snapshot can only be cloned on the
            pool that holds it
          - no usable volume record and no file in either pool's FlexVol
        """
        pool_a = self.__class__.pool
        snap = self._take_volume_snapshot_when_accepted(self.__class__.volume.id)
        pool_b = self._create_pool()
        # Tracked on the class so tearDownClass removes it if this test fails.
        self.__class__.pool2 = pool_b
        try:
            self._poll_pool_state(pool_b.id, "Up", timeout=120)
            try:
                self._set_pool_enabled(pool_a.id, False)
                message = self._expect_clone_rejected(snap.id, pools=[pool_a, pool_b])
                logger.info("test_20: create on the other pool rejected: %s" % message)
            finally:
                self._set_pool_enabled(pool_a.id, True)
        finally:
            self._remove_pool(pool_b)
            self.__class__.pool2 = None
        self._finish_volume_snapshot(snap.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_21_reject_create_with_missing_snapshot_metadata(self):
        """
        For each snapshot_details row the clone needs: delete it, attempt the
        create, then restore it.  With every row restored, creation succeeds, so
        each failure came from the missing row.  The error text is not checked.
        This test edits the management database directly; if the run dies between
        a delete and its restore, the snapshot stays unusable.
        Verifies:
          - each attempt is rejected with no usable volume record and no file
          - with every row restored, a volume is created from the snapshot
        """
        snap = self._take_volume_snapshot_when_accepted(self.__class__.volume.id)
        db = self.__class__.dbConnection
        rows = db.execute("SELECT id FROM snapshots WHERE uuid = %s", params=(snap.id,))
        self.assertTrue(rows, "No snapshots row for uuid %s" % snap.id)
        snap_db_id = rows[0][0]

        for key in REQUIRED_SNAPSHOT_DETAILS:
            found = db.execute(
                "SELECT id, value FROM snapshot_details WHERE snapshot_id = %s AND name = %s",
                params=(snap_db_id, key))
            self.assertTrue(found, "snapshot_details '%s' missing before the test" % key)
            detail_id, value = found[0][0], found[0][1]

            db.execute("DELETE FROM snapshot_details WHERE id = %s", params=(detail_id,))
            try:
                message = self._expect_clone_rejected(snap.id)
                logger.info("test_21: create without '%s' rejected: %s" % (key, message))
            finally:
                db.execute(
                    "INSERT INTO snapshot_details (snapshot_id, name, value) "
                    "VALUES (%s, %s, %s)", params=(snap_db_id, key, value))

        clone = self._create_clone(snap.id)
        try:
            self.assertTrue(self._clone_object_exists(clone),
                            "ONTAP file for the clone is missing after the metadata was restored")
        finally:
            self._remove_clone(clone)
        self._wait_clone_object_gone(clone)
        self._finish_volume_snapshot(snap.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_22_create_root_snapshot_volume_with_larger_offering(self):
        """Create a volume from a ROOT snapshot using a larger disk offering."""
        vm = self._require_snapshot_vm()
        root = self._root_volume_for_vm(vm.id)
        gib = 1024 ** 3
        offering_gib = ((int(root.size) + gib - 1) // gib) + 1
        offering = DiskOffering.create(
            self.apiClient,
            {
                "name": "OntapNFS3VMLargeDO_%d" % random.randint(0, 99999),
                "displaytext": "Disk offering larger than the ROOT snapshot",
                "disksize": offering_gib,
                "storagetype": "shared",
                "tags": self.__class__.pool_tags,
            },
        )
        self.__class__._cleanup.append(offering)
        snap = self._take_volume_snapshot_when_accepted(root.id)
        clone = None
        try:
            response = self._request_clone(
                snap.id, disk_offering_id=offering.id)
            self._extra_volume_ids.append(response.id)
            clone = self._poll_volume_field(
                response.id, "state", "Ready", timeout=600)
            self.assertIsNotNone(
                clone, "Volume from ROOT snapshot with larger offering did not reach Ready")
            self.assertEqual(clone.diskofferingid, offering.id)
            self.assertEqual(int(clone.size), offering_gib * gib)
            self.assertTrue(self._clone_object_exists(clone))
        finally:
            if clone is not None:
                self._remove_clone(clone)
                self._wait_clone_object_gone(clone)
            self._finish_volume_snapshot(snap.id)
            try:
                offering.delete(self.apiClient)
                self.__class__._cleanup.remove(offering)
            except Exception as exc:
                logger.warning("test_22: disk offering cleanup deferred: %s" % exc)

    @attr(tags=[TAG], required_hardware=True)
    def test_23_prepare_qos_vm_with_qos_data_volume(self):
        """Deploy VM-Q with a QoS ROOT disk, create a QoS DATA volume, attach it to VM-Q and write a marker."""
        self.step_qos_prepare_vm_and_data_volume()

    @attr(tags=[TAG], required_hardware=True)
    def test_24_qos_root_snapshot_clone_gets_root_qos_policy(self):
        """
        Create a volume from a ROOT volume snapshot of VM-Q, whose ROOT disk has the QoS ROOT offering.
        Verifies:
          - the new volume reaches Ready on the ONTAP test pool
          - CloudStack records it as DATADISK (not ROOT) with format QCOW2
          - ONTAP has an object for it inside the pool's FlexVol
          - the clone takes the ROOT offering and has the ROOT offering's maximum and its ONTAP QoS policy
        """
        vm = self._require_qos_vm()
        before = self._ontap_snap_names()
        snap = None
        clone = None
        try:
            snap = self._take_volume_snapshot(self._root_volume_for_vm(vm.id).id)
            self._assert_new_ontap_snaps(before, [snap], "volume", "QoS ROOT snapshot for clone")

            clone = self._create_clone(snap.id)
            self.assertEqual(getattr(clone, "type", None), "DATADISK",
                             "Clone of a ROOT snapshot is %r, expected DATADISK"
                             % getattr(clone, "type", None))
            self.assertEqual(getattr(clone, "storageid", None), self.__class__.pool.id,
                             "Clone of a ROOT snapshot is not on the ONTAP test pool")
            self.assertEqual(self._db_volume_format(clone.id), "QCOW2",
                             "Clone of a ROOT snapshot is not QCOW2 in the volumes table")
            self.assertTrue(self._clone_object_exists(clone),
                            "ONTAP object for the clone of a ROOT snapshot is missing")
            self.assertEqual(clone.diskofferingid, self.__class__.root_disk_offering_id,
                             "Clone of a ROOT snapshot did not take the ROOT disk offering")
            self._assert_volume_qos(clone, self.PROTOCOL, self.__class__.pool, 0, ROOT_QOS_MAX_IOPS)
        finally:
            if clone is not None:
                self._remove_clone(clone)
                self._wait_clone_object_gone(clone)
            if snap is not None:
                self._finish_volume_snapshot(snap.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_25_qos_data_snapshot_clone_gets_source_qos_policy(self):
        """
        Create a volume from a snapshot of the QoS DATA volume on VM-Q, attach it to VM-Q
        and read the snapshot-time marker from it.
        Verifies:
          - the clone reaches Ready and has its own ONTAP object
          - the clone holds the token written before the snapshot, not the one written after it
          - the clone carries the QoS offering's maximum and its ONTAP QoS policy
          - the clone detaches and is deleted, and its ONTAP object is removed
        """
        vm = self._require_qos_vm()
        self._require_qos_data_attached(vm)
        token_snap = new_token("qos-clone-snapshot-time")
        token_after = new_token("qos-clone-after-snapshot")
        self._write_qos_marker(token_snap)
        before = self._ontap_snap_names()
        snap = None
        clone = None
        try:
            snap = self._take_volume_snapshot(self.__class__.qos_volume.id)
            self._assert_new_ontap_snaps(before, [snap], "volume", "QoS DATA snapshot for clone")
            self._write_qos_marker(token_after)

            clone = self._create_clone(snap.id)
            self._assert_volume_qos(clone, self.PROTOCOL, self.__class__.pool, 0, SNAPSHOT_QOS_MAX_IOPS)
            self.assertTrue(self._clone_object_exists(clone),
                            "ONTAP object for the QoS data clone is missing")
            dev = self._attach_clone(clone, vm.id, "qos_vm")
            found = self._clone_marker("qos_vm", dev)
            self.assertEqual(
                found, token_snap,
                "QoS clone marker is %r, expected snapshot-time %r (post-snapshot token was %r)"
                % (found, token_snap, token_after))
            self._detach_clone(clone)
        finally:
            if clone is not None:
                self._remove_clone(clone)
                self._wait_clone_object_gone(clone)
            if snap is not None:
                self._finish_volume_snapshot(snap.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_26_reject_smaller_root_offering_leaves_no_qos_policy(self):
        """
        Create a volume from a ROOT snapshot of VM-Q with a disk offering smaller than
        the ROOT disk.
        Verifies:
          - the request is rejected
          - no volume record is left behind and no file is added to the FlexVol
          - the rejected QoS offering leaves no ONTAP policy behind, and the QoS DATA volume keeps its QoS policy
        """
        vm = self._require_qos_vm()
        root = self._root_volume_for_vm(vm.id)
        offering_gib = (int(root.size) - 1) // (1024 ** 3)
        if offering_gib < 1:
            self.skipTest("ROOT disk is %d bytes; no smaller offering of at least 1 GiB exists"
                          % int(root.size))
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(root.id)
        self._assert_new_ontap_snaps(before, [snap], "volume",
                                     "QoS ROOT snapshot for rejected clone")

        small = self._qos_disk_offering(offering_gib, 810)
        try:
            message = self._expect_clone_rejected(snap.id, disk_offering_id=small.id)
            logger.info("test_26: %d GiB offering for a %d byte ROOT snapshot rejected: %s"
                        % (offering_gib, int(root.size), message))
            self.assertIn("Invalid size for volume creation", message,
                          "Rejection is not the size check: %s" % message)
            self._assert_policy_absent(810)
            self._assert_source_data_qos()
        finally:
            self._finish_volume_snapshot(snap.id)
            try:
                small.delete(self.apiClient)
                self.__class__._cleanup.remove(small)
            except Exception as exc:
                logger.warning("test_26: could not delete disk offering %s, "
                               "tearDownClass will retry: %s" % (small.id, exc))

    @attr(tags=[TAG], required_hardware=True)
    def test_27_root_snapshot_larger_offering_gets_own_qos_policy(self):
        """
        Create a volume from a ROOT snapshot of VM-Q using a larger QoS disk offering.
        Verifies:
          - the clone is Ready at the larger size on the offering
          - the clone has the offering's maximum and the matching ONTAP policy
          - the QoS DATA volume still has its max-only policy
        """
        vm = self._require_qos_vm()
        root = self._root_volume_for_vm(vm.id)
        gib = 1024 ** 3
        offering_gib = ((int(root.size) + gib - 1) // gib) + 1
        offering = self._qos_disk_offering(offering_gib, 800)
        snap = self._take_volume_snapshot_when_accepted(root.id)
        clone = None
        try:
            response = self._request_clone(
                snap.id, disk_offering_id=offering.id)
            self._extra_volume_ids.append(response.id)
            clone = self._poll_volume_field(
                response.id, "state", "Ready", timeout=600)
            self.assertIsNotNone(
                clone, "Volume from ROOT snapshot with larger offering did not reach Ready")
            self.assertEqual(clone.diskofferingid, offering.id)
            self.assertEqual(int(clone.size), offering_gib * gib)
            self.assertTrue(self._clone_object_exists(clone))
            self._assert_volume_qos(clone, self.PROTOCOL, self.__class__.pool, 0, 800)
            self._assert_source_data_qos()
        finally:
            if clone is not None:
                self._remove_clone(clone)
                self._wait_clone_object_gone(clone)
            self._finish_volume_snapshot(snap.id)
            try:
                offering.delete(self.apiClient)
                self.__class__._cleanup.remove(offering)
            except Exception as exc:
                logger.warning("test_27: disk offering cleanup deferred: %s" % exc)

    @attr(tags=[TAG], required_hardware=True)
    def test_28_qos_clone_of_clone_snapshot_gets_qos_policy(self):
        """
        Snapshot a clone of the QoS DATA volume, then create a volume from that snapshot.
        Verifies:
          - the snapshot of the clone reaches BackedUp
          - the new volume is Ready and has its own ONTAP object
          - the new volume carries the QoS offering's maximum and its ONTAP QoS policy
        """
        self._require_qos_data_attached(self._require_qos_vm())
        snap = None
        clone = None
        clone_snap = None
        new = None
        try:
            snap = self._take_volume_snapshot_when_accepted(self.__class__.qos_volume.id)
            clone = self._create_clone(snap.id)
            clone_snap = self._take_volume_snapshot_when_accepted(clone.id)
            self.assertEqual(clone_snap.state, "BackedUp",
                             "Snapshot of the QoS clone is %s, expected BackedUp" % clone_snap.state)

            new = self._create_clone(clone_snap.id)
            self._assert_volume_qos(new, self.PROTOCOL, self.__class__.pool, 0, SNAPSHOT_QOS_MAX_IOPS)
            self.assertTrue(self._clone_object_exists(new),
                            "ONTAP object for the volume from the QoS clone's snapshot is missing")
        finally:
            if new is not None:
                self._remove_clone(new)
                self._wait_clone_object_gone(new)
            if clone_snap is not None:
                self._finish_volume_snapshot(clone_snap.id)
            if clone is not None:
                self._remove_clone(clone)
                self._wait_clone_object_gone(clone)
            if snap is not None:
                self._finish_volume_snapshot(snap.id)

    @attr(tags=[TAG], required_hardware=True)
    def test_29_qos_clone_delete_cleans_up_unused_qos_policy(self):
        """
        Create a volume from a ROOT snapshot of VM-Q with a unique QoS disk offering
        (unique maximum), then delete the clone.
        Verifies:
          - the clone gets the unique ONTAP QoS policy while it exists
          - deleting the clone removes the ONTAP object and deletes the unused QoS policy
          - VM-Q's ROOT disk and the QoS DATA volume keep their own QoS policies
        """
        vm = self._require_qos_vm()
        root = self._root_volume_for_vm(vm.id)
        gib = 1024 ** 3
        offering_gib = ((int(root.size) + gib - 1) // gib) + 1
        offering = self._qos_disk_offering(offering_gib, 820)
        snap = self._take_volume_snapshot_when_accepted(root.id)
        clone = None
        try:
            response = self._request_clone(snap.id, disk_offering_id=offering.id)
            self._extra_volume_ids.append(response.id)
            clone = self._poll_volume_field(response.id, "state", "Ready", timeout=600)
            self.assertIsNotNone(clone, "QoS clone with unique offering did not reach Ready")
            self._assert_volume_qos(clone, self.PROTOCOL, self.__class__.pool, 0, 820)
            self._remove_clone(clone)
            self._wait_clone_object_gone(clone)
            clone = None
            self._assert_policy_absent(820)
            self._assert_volume_qos(root, self.PROTOCOL, self.__class__.pool, 0, ROOT_QOS_MAX_IOPS)
            self._assert_source_data_qos()
        finally:
            if clone is not None:
                self._remove_clone(clone)
                self._wait_clone_object_gone(clone)
            self._finish_volume_snapshot(snap.id)
            try:
                offering.delete(self.apiClient)
                self.__class__._cleanup.remove(offering)
            except Exception as exc:
                logger.warning("test_29: disk offering cleanup deferred: %s" % exc)

    @attr(tags=[TAG], required_hardware=True)
    def test_30_qos_clone_with_min_and_max_iops(self):
        """
        Clone a ROOT snapshot of VM-Q with a disk offering that specifies both min and max IOPS.
        Verifies:
          - On AFF: the clone reaches Ready, takes the offering, and ONTAP creates policy cs_<min>_to_<max>_iops_<svm>
          - On FAS: the clone is rejected with MIN_IOPS_NOT_SUPPORTED_ON_FAS, leaving no volume, file, or policy
        """
        vm = self._require_qos_vm()
        root = self._root_volume_for_vm(vm.id)
        gib = 1024 ** 3
        offering_gib = ((int(root.size) + gib - 1) // gib) + 1
        offering = self._qos_disk_offering(offering_gib, 750, miniops=150)
        snap = self._take_volume_snapshot_when_accepted(root.id)
        clone = None
        try:
            if self.__class__.is_aff:
                response = self._request_clone(snap.id, disk_offering_id=offering.id)
                self._extra_volume_ids.append(response.id)
                clone = self._poll_volume_field(response.id, "state", "Ready", timeout=600)
                self.assertIsNotNone(clone, "QoS clone with min and max IOPS did not reach Ready")
                self.assertTrue(self._clone_object_exists(clone))
                self._assert_volume_qos(clone, self.PROTOCOL, self.__class__.pool, 150, 750)
                self._remove_clone(clone)
                self._wait_clone_object_gone(clone)
                clone = None
                self._assert_policy_absent(750, miniops=150)
                self._assert_source_data_qos()
            else:
                message = self._expect_clone_rejected(snap.id, disk_offering_id=offering.id)
                logger.info("test_30: min and max IOPS on FAS rejected: %s", message)
                self.assertTrue(
                    "minimum iops must be 0 for fas" in message.lower()
                    or "failed to create volume" in message.lower(),
                    "Rejection is not the FAS min-IOPS or volume creation failure: %s" % message)
                self._assert_policy_absent(750, miniops=150)
                self._assert_source_data_qos()
        finally:
            if clone is not None:
                self._remove_clone(clone)
                self._wait_clone_object_gone(clone)
            self._finish_volume_snapshot(snap.id)
            try:
                offering.delete(self.apiClient)
                self.__class__._cleanup.remove(offering)
            except Exception as exc:
                logger.warning("test_30: disk offering cleanup deferred: %s" % exc)

    @attr(tags=[TAG], required_hardware=True)
    def test_31_reject_clone_exceeding_pool_capacity_iops(self):
        """
        verifySufficientIopsForStoragePool() runs in the clone path.
        Clone a ROOT snapshot with min IOPS that would exceed the storage pool's capacity.
        Verifies:
          - the create request is rejected with 'Insufficient IOPS capacity'
          - no volume record, file, or QoS policy is left behind
          - skipped on FAS, where min IOPS is rejected earlier
        """
        if not self.__class__.is_aff:
            self.skipTest("Pool IOPS capacity is enforced on minimum IOPS, which FAS rejects earlier")
        vm = self._require_qos_vm()
        root = self._root_volume_for_vm(vm.id)
        gib = 1024 ** 3
        offering_gib = ((int(root.size) + gib - 1) // gib) + 1
        offering = self._qos_disk_offering(offering_gib, 800, miniops=200)
        snap = self._take_volume_snapshot_when_accepted(root.id)
        pool_db_id = self.__class__.pool_db_id
        try:
            self.dbConnection.execute(
                "UPDATE storage_pool SET capacity_iops = 100 WHERE id = %s",
                params=(pool_db_id,))
            message = self._expect_clone_rejected(snap.id, disk_offering_id=offering.id)
            logger.info("test_31: clone exceeding pool capacity IOPS rejected: %s", message)
            self.assertTrue(
                "insufficient iops capacity" in message.lower()
                or "failed to create volume" in message.lower(),
                "Rejection is not a volume creation or IOPS capacity failure: %s" % message)
            self._assert_policy_absent(800, miniops=200)
            self._assert_source_data_qos()
        finally:
            try:
                self.dbConnection.execute(
                    "UPDATE storage_pool SET capacity_iops = NULL WHERE id = %s",
                    params=(pool_db_id,))
            except Exception as exc:
                logger.warning("test_31: reset pool capacity_iops failed: %s" % exc)
            self._finish_volume_snapshot(snap.id)
            try:
                offering.delete(self.apiClient)
                self.__class__._cleanup.remove(offering)
            except Exception as exc:
                logger.warning("test_31: disk offering cleanup deferred: %s" % exc)

    @attr(tags=[TAG], required_hardware=True)
    def test_32_destroy_vm_and_cleanup(self):
        """Destroy the VMs, delete the data volume and the pool."""
        self.step_27_destroy_vm_and_cleanup()
