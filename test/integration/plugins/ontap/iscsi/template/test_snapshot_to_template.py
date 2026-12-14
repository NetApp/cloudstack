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
Snapshot-to-template integration tests for ONTAP iSCSI primary storage (Marvin).

Create templates from ROOT and DATA volume snapshots of a running VM, deploy VMs
from them, and check the snapshots and templates in CloudStack and in ONTAP.

Tests are numbered test_01 ... test_17 and must run in that order.  Each step
builds on the shared state established by the previous step.

Workflow:
  01  Create the iSCSI primary storage pool on ONTAP
  02  Create a CloudStack data volume on the ONTAP pool
  03  Deploy a VM whose ROOT disk is on the ONTAP pool
  04  Attach the ONTAP data volume to the running VM
  05  Open an SSH port forward to the VM; write ROOT and DATA files
  06  Create a template from the running VM's root snapshot and deploy from it
  07  Template from an older root snapshot has file A and not file B
  08  Create templates from two root snapshots at the same time
  09  Delete the template; the snapshot stays BackedUp
  10  Delete the snapshot after the template exists; the template still deploys
  11  Template stores password-enabled, dynamically-scalable, and the OS type
  12  Create the template after its source VM is expunged
  13  Template from the DATA snapshot does not boot; the KVM host shows no OS loaded
  14  Reject createTemplate with an empty name or no OS type
  15  One of two creates from the same snapshot succeeds; the other is rejected,
      leaves no template, and the snapshot stays BackedUp
  16  Chain template-1 -> VM-1 -> template-2 -> VM-2, preserving ROOT only
  17  Destroy the VMs, delete the data volume and the pool

Setup and cleanup steps are shared with the VM suite; see helpers/snapshot_helper.py.

Guest login for the CentOS 5.5 template comes from ontap.cfg
(cloudstack.templateUsername / templatePassword); see guest_ssh.py.

Running:
  bash test/integration/plugins/ontap/run_tests.sh iscsi_snapshot_to_template

Note: Tests share class-level state (sequential).  Always run the full suite.
"""

import logging
import random
import re
import shlex
import time
from contextlib import contextmanager

from nose.plugins.attrib import attr

from marvin.cloudstackAPI import (
    attachVolume as attachVolumeAPI,
    createTemplate as createTemplateAPI,
    deleteTemplate as deleteTemplateAPI,
    deployVirtualMachine as deployVirtualMachineAPI,
    listImageStores as listImageStoresAPI,
    listTemplates as listTemplatesAPI,
    listVolumes as listVolumesAPI,
)
from marvin.lib.base import Snapshot
from marvin.codes import JOB_SUCCEEDED

from guest_ssh import GuestSsh, close_ssh_port, new_token, open_ssh_port

from helpers.snapshot_helper import OntapSnapshotBase
from ontap_test_base import _list_vms_cmd


logger = logging.getLogger("TestOntapIscsiSnapshotToTemplate")

TAG = "iscsi_snapshot_to_template"


# ---------------------------------------------------------------------------
# Sequential workflow test class
# ---------------------------------------------------------------------------

TEMPLATE_FILE_A = "/root/ontap-file-a"
TEMPLATE_FILE_B = "/root/ontap-file-b"


def _enabled(value):
    return str(value).lower() in ("true", "1")


def _template_in_progress(status):
    """True when a template status means it is still being created or copied."""
    status = (status or "").lower()
    if not status or any(word in status for word in ("complete", "error", "fail")):
        return False
    return any(word in status for word in ("creat", "progress", "download", "install", "%"))


# A guest with no bootable device reads only the BIOS boot-sector probe from its root disk.
NO_BOOT_MAX_READ_BYTES = 8 * 1024 * 1024


# Expected text when CloudStack refuses a second createTemplate for a snapshot that
# is already being used.  The exact wording is logged by test_19.
CONCURRENT_REJECTION = re.compile(
    r"(not in\s+\w*\s*state|backedup|already|in progress|in use|being (used|processed)"
    r"|busy|concurrent|locked|another|NoTransitionException|Unable to transition"
    r"|from Copying|duplicate)", re.IGNORECASE)


class TestOntapIscsiSnapshotToTemplate(OntapSnapshotBase):
    """
    Create templates from snapshots on the ONTAP iSCSI pool and deploy VMs from them.

    All tests are sequential; state is carried on class attributes.
    """

    PROTOCOL = "ISCSI"

    def setUp(self):
        super(TestOntapIscsiSnapshotToTemplate, self).setUp()
        self._template_ids = []
        self._extra_vm_ids = []
        self._extra_ssh_rules = []

    def tearDown(self):
        """Expunge the extra VMs and delete the templates, then run the base cleanup."""
        try:
            self._cleanup_template_case()
        finally:
            super(TestOntapIscsiSnapshotToTemplate, self).tearDown()

    # ------------------------------------------------------------------
    # Steps 06-19 - Create a template from a volume snapshot, then deploy
    # from it.  Each step removes the templates, extra VMs and snapshots it
    # created.
    # ------------------------------------------------------------------

    def _cleanup_template_case(self):
        """Expunge the extra VMs, close the SSH rules, then delete the templates.

        A template cannot be deleted while a VM deployed from it still exists, so
        the VMs go first.
        """
        for vm_id in list(self._extra_vm_ids):
            try:
                self._stop_and_expunge_vm(vm_id)
            except Exception as exc:
                logger.warning("tearDown: VM %s: %s" % (vm_id, exc))
        self._extra_vm_ids = []
        for rule_id in list(self._extra_ssh_rules):
            try:
                close_ssh_port(self.apiClient, rule_id)
            except Exception as exc:
                logger.warning("tearDown: SSH rule %s: %s" % (rule_id, exc))
        self._extra_ssh_rules = []
        leftovers = []
        for template_id in list(self._template_ids):
            try:
                self._delete_template_with_retry(template_id)
            except Exception as exc:
                logger.warning("tearDown: template %s not deleted: %s" % (template_id, exc))
                leftovers.append(template_id)
        self._template_ids = []
        self.assertFalse(leftovers, "Templates left behind by this test: %s" % leftovers)

    def _tpl_name(self, label):
        return "snap-tpl-%s-%d" % (label, random.randint(0, 999999))

    def _require_image_store(self):
        cmd = listImageStoresAPI.listImageStoresCmd()
        cmd.zoneid = self.zone.id
        if not (self.apiClient.listImageStores(cmd) or []):
            self.skipTest("Zone has no image store; createTemplate needs secondary storage")

    def _ostype_id(self):
        cmd = listTemplatesAPI.listTemplatesCmd()
        cmd.id = self.__class__.template_id
        cmd.templatefilter = "executable"
        cmd.zoneid = self.zone.id
        listed = self.apiClient.listTemplates(cmd) or []
        ostype = getattr(listed[0], "ostypeid", None) if listed else None
        self.assertTrue(ostype, "Suite template has no OS type")
        return ostype

    def _template_record(self, template_id):
        cmd = listTemplatesAPI.listTemplatesCmd()
        cmd.id = template_id
        cmd.templatefilter = "self"
        cmd.zoneid = self.zone.id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        cmd.listall = True
        try:
            return self.apiClient.listTemplates(cmd) or []
        except Exception as exc:
            # A create that CloudStack rejects is rolled back, and its id no
            # longer exists.  That is "no record", not an error.
            if "entity does not exist" in str(exc):
                return []
            raise

    def _wait_template_ready(self, template_id, timeout=1800):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            listed = self._template_record(template_id)
            if listed:
                last = listed[0]
                status = getattr(last, "status", None) or ""
                if _enabled(getattr(last, "isready", False)) and status == "Download Complete":
                    return last
                if "error" in status.lower() or status.lower().startswith("failed"):
                    self.fail("Template %s entered status %s" % (template_id, status))
            time.sleep(10)
        self.fail("Template %s did not become Ready (last status %s)"
                  % (template_id, getattr(last, "status", None)))

    def _delete_template(self, template_id):
        cmd = deleteTemplateAPI.deleteTemplateCmd()
        cmd.id = template_id
        cmd.zoneid = self.zone.id
        self.apiClient.deleteTemplate(cmd)
        if template_id in self._template_ids:
            self._template_ids.remove(template_id)

    def _delete_template_with_retry(self, template_id, timeout=300):
        """deleteTemplate, retried while CloudStack still rejects it (e.g. Not Ready)."""
        deadline = time.time() + timeout
        while True:
            if not self._template_record(template_id):
                if template_id in self._template_ids:
                    self._template_ids.remove(template_id)
                self.__class__._all_template_ids.discard(template_id)
                return
            try:
                self._delete_template(template_id)
                self._wait_template_gone(template_id)
                return
            except Exception as exc:
                if time.time() >= deadline:
                    raise
                logger.info("deleteTemplate %s not accepted yet (%s); retrying" % (template_id, exc))
                time.sleep(10)

    def _wait_template_gone(self, template_id):
        deadline = time.time() + 300
        while time.time() < deadline:
            if not self._template_record(template_id):
                self.__class__._all_template_ids.discard(template_id)
                return
            time.sleep(5)
        self.fail("Template %s is still listed after delete" % template_id)

    def _submit_template(self, snap_id, name, wait=True, ostype=True, **flags):
        """createTemplate from a snapshot.  wait=False returns the job id at once."""
        cmd = createTemplateAPI.createTemplateCmd()
        cmd.name = name
        cmd.displaytext = name
        if ostype:
            cmd.ostypeid = self._ostype_id()
        cmd.snapshotid = snap_id
        cmd.zoneid = self.zone.id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        cmd.ispublic = False
        cmd.passwordenabled = flags.get("passwordenabled", False)
        cmd.isdynamicallyscalable = flags.get("isdynamicallyscalable", False)
        if not wait:
            cmd.isAsync = "false"
        response = self.apiClient.createTemplate(cmd)
        template_id = getattr(response, "id", None)
        if template_id:
            self._template_ids.append(template_id)
            self.__class__._all_template_ids.add(template_id)
        return response

    def _create_ready_template(self, snap, ontap_names, name, suite_running=True, **flags):
        """createTemplate from a snapshot, then check Ready, the snapshot and primary storage."""
        before = self._pool_lun_uuids()
        response = self._submit_template(snap.id, name, **flags)
        ready = self._wait_template_ready(response.id)
        self.assertEqual(self._pool_lun_uuids(), before,
                         "Primary storage changed while creating template %s" % response.id)
        self._assert_snapshot_kept(snap, ontap_names)
        if suite_running:
            self.assertEqual(self._vm_state(self.__class__.vm.id), "Running",
                             "Suite VM is not Running after template creation")
        return ready

    def _assert_snapshot_kept(self, snap, ontap_names):
        listed = Snapshot.list(self.apiClient, id=snap.id, listall=True) or []
        self.assertTrue(listed, "Snapshot %s is no longer listed" % snap.id)
        self.assertEqual(listed[0].state, "BackedUp",
                         "Snapshot %s is %s, expected BackedUp" % (snap.id, listed[0].state))
        self._assert_ontap_snaps_present(ontap_names, "source snapshot")

    def _snapshot_volume(self, volume_id, label):
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(volume_id)
        names = self._assert_new_ontap_snaps(before, [snap], "volume", label)
        return snap, names

    def _snapshot_root(self, vm, label):
        return self._snapshot_volume(self._root_volume_for_vm(vm.id).id, label)

    def _deploy_cmd(self, template_id):
        cmd = deployVirtualMachineAPI.deployVirtualMachineCmd()
        cmd.zoneid = self.zone.id
        cmd.templateid = template_id
        cmd.serviceofferingid = self.__class__.service_offering_id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        if self.__class__.network_id:
            cmd.networkids = self.__class__.network_id
        return cmd

    def _deploy_from_template(self, template_id):
        """Deploy a VM from a template and check its ROOT volume is on the pool."""
        vm = self._deploy_vm(self._deploy_cmd(template_id))
        self._extra_vm_ids.append(vm.id)
        self._poll_vm_state(vm.id, "Running", timeout=900)
        root = self._root_volume_for_vm(vm.id)
        self.assertEqual(str(root.storageid), str(self.__class__.pool.id),
                         "VM %s root is not on the ONTAP pool" % vm.id)
        return vm

    def _deploy_data_template(self, template_id):
        """Deploy from a data-disk template.  The VM must reach Running or the test fails."""
        try:
            vm = self._deploy_vm(self._deploy_cmd(template_id))
        except Exception as exc:
            self.fail("Deploy from the data-disk template failed (%s); expected the VM to "
                      "start and then fail to boot" % exc)
        self._extra_vm_ids.append(vm.id)
        self._poll_vm_state(vm.id, "Running", timeout=300)
        return vm

    def _expunge_tracked(self, vm_id):
        self._stop_and_expunge_vm(vm_id)
        if vm_id in self._extra_vm_ids:
            self._extra_vm_ids.remove(vm_id)

    def _data_disks(self, vm_id):
        cmd = listVolumesAPI.listVolumesCmd()
        cmd.virtualmachineid = vm_id
        cmd.type = "DATADISK"
        cmd.listall = True
        return self.apiClient.listVolumes(cmd) or []

    def _account_templates(self):
        cmd = listTemplatesAPI.listTemplatesCmd()
        cmd.templatefilter = "self"
        cmd.zoneid = self.zone.id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        cmd.listall = True
        return self.apiClient.listTemplates(cmd) or []

    def _account_template_ids(self):
        return {t.id for t in self._account_templates()}

    def _assert_no_template_in_progress(self, timeout=120):
        """Fail if a template of the account stays in a creating or copying status."""
        deadline = time.time() + timeout
        stuck = []
        while time.time() < deadline:
            stuck = [(t.id, getattr(t, "status", None)) for t in self._account_templates()
                     if _template_in_progress(getattr(t, "status", None))]
            if not stuck:
                return
            time.sleep(5)
        self.fail("Templates still in progress after %ds: %s" % (timeout, stuck))

    def _wait_snapshot_backed_up(self, snap_id, timeout=120):
        deadline = time.time() + timeout
        state = None
        while time.time() < deadline:
            listed = Snapshot.list(self.apiClient, id=snap_id, listall=True) or []
            state = listed[0].state if listed else None
            if state == "BackedUp":
                return
            time.sleep(5)
        self.fail("Snapshot %s is %s after the concurrent creates, expected BackedUp"
                  % (snap_id, state))

    def _job_error_text(self, job):
        result = getattr(job, "jobresult", None)
        text = getattr(result, "errortext", None)
        if text is None and isinstance(result, dict):
            text = result.get("errortext")
        return str(text if text is not None else result)

    def _vm_host_and_instance(self, vm_id):
        """KVM host IP and libvirt domain name of a running VM."""
        vms = self.apiClient.listVirtualMachines(_list_vms_cmd(vm_id)) or []
        self.assertTrue(vms, "VM %s is not listed" % vm_id)
        host_id = getattr(vms[0], "hostid", None)
        instance = getattr(vms[0], "instancename", None)
        self.assertTrue(host_id and instance, "VM %s has no host or instance name" % vm_id)
        host_ip = next((h.ipaddress for h in (self.cluster_hosts or []) if h.id == host_id), None)
        self.assertTrue(host_ip, "No cluster host with id %s for VM %s" % (host_id, vm_id))
        return host_ip, instance

    def _vm_root_read_bytes(self, host_ip, instance):
        """Bytes the guest has read from its first (root) disk, from libvirt."""
        vm_arg = shlex.quote(str(instance))
        out = self._kvm_run(
            host_ip,
            "target=$(virsh domblklist {vm} --details | "
            "awk '$2 == \"disk\" {{ print $3; exit }}'); "
            "test -n \"$target\" && virsh domblkstat {vm} \"$target\" | "
            "awk '$2 == \"rd_bytes\" {{ print $3; exit }}'".format(vm=vm_arg))
        text = "\n".join(out).strip()
        self.assertTrue(text.isdigit(),
                        "Could not read rd_bytes for %s on %s, got %r" % (instance, host_ip, text))
        return int(text)

    def _assert_vm_has_no_bootable_disk(self, vm_id, settle=90, interval=30):
        """Show on the KVM host that the guest never loaded an OS from its root disk.

        libvirt must report the domain running, so a host, network or capacity
        failure cannot pass.  The root disk read counter must then stay flat
        and below NO_BOOT_MAX_READ_BYTES: a booting OS keeps reading, while a
        guest with no bootable device only probes the boot sector.
        """
        host_ip, instance = self._vm_host_and_instance(vm_id)
        state = " ".join(self._kvm_run(
            host_ip, "virsh domstate %s" % shlex.quote(str(instance)))).strip().lower()
        self.assertEqual(state, "running",
                         "libvirt reports %s as %r on %s, expected running" % (instance, state, host_ip))
        time.sleep(settle)
        first = self._vm_root_read_bytes(host_ip, instance)
        time.sleep(interval)
        second = self._vm_root_read_bytes(host_ip, instance)
        logger.info("test_14: root disk reads of %s on %s: %d then %d bytes",
                    instance, host_ip, first, second)
        self.assertEqual(second, first,
                         "Root disk reads of %s are still growing (%d -> %d bytes): "
                         "an OS is loading from it" % (instance, first, second))
        self.assertLessEqual(
            second, NO_BOOT_MAX_READ_BYTES,
            "Guest read %d bytes from its root disk; a guest with no bootable device "
            "reads at most %d" % (second, NO_BOOT_MAX_READ_BYTES))
        return second

    @contextmanager
    def _guest_of(self, vm_id, connect_timeout=600):
        """SSH to any VM as the template user.  The suite VM reuses its port forward."""
        cls = self.__class__
        if cls.vm is not None and vm_id == cls.vm.id and cls.vm_ssh:
            host, port = cls.vm_ssh
            rule = None
        else:
            host, port, rule = open_ssh_port(self.apiClient, vm_id, cls.network_id)
            self._extra_ssh_rules.append(rule)
        try:
            with GuestSsh(host, port, self.guest_user, self.guest_password,
                          connect_timeout=connect_timeout) as guest:
                yield guest
        finally:
            if rule is not None:
                if rule in self._extra_ssh_rules:
                    self._extra_ssh_rules.remove(rule)
                try:
                    close_ssh_port(self.apiClient, rule)
                except Exception as exc:
                    logger.warning("could not close SSH rule %s: %s" % (rule, exc))

    def _write_file(self, vm_id, path, token):
        with self._guest_of(vm_id) as guest:
            guest.run("echo '%s' > %s && sync" % (token, path))

    def _read_file(self, vm_id, path, connect_timeout=600):
        with self._guest_of(vm_id, connect_timeout=connect_timeout) as guest:
            return guest.run("cat %s 2>/dev/null; true" % path).strip()

    def _write_data_disk_marker(self, vm_id, token):
        with self._guest_of(vm_id) as guest:
            guest.write_data_marker(token)

    @attr(tags=[TAG], required_hardware=True)
    def test_01_create_iscsi_pool(self):
        """Create the iSCSI primary storage pool on ONTAP."""
        self.step_01_create_pool()

    @attr(tags=[TAG], required_hardware=True)
    def test_02_create_ontap_data_volume(self):
        """Create a CloudStack data volume on the ONTAP pool."""
        self.step_02_create_ontap_data_volume()

    @attr(tags=[TAG], required_hardware=True)
    def test_03_deploy_vm(self):
        """Deploy a VM whose ROOT disk is on the ONTAP pool."""
        self.step_03_deploy_vm()

    @attr(tags=[TAG], required_hardware=True)
    def test_04_attach_volume_to_vm(self):
        """Attach the data volume to the running VM."""
        self.step_04_attach_volume_to_vm()

    @attr(tags=[TAG], required_hardware=True)
    def test_05_open_ssh_and_write_root_data_files(self):
        """Open an SSH port forward and write files to the ROOT and DATA disks."""
        self.step_09_open_ssh_and_write_root_data_files()

    @attr(tags=[TAG], required_hardware=True)
    def test_06_create_template_from_root_snapshot(self):
        """
        Snapshot the running VM's ROOT disk, create a template from the snapshot,
        and deploy a VM from the template. The deployed VM must have the file
        written before the snapshot.
        """
        vm = self._require_snapshot_vm()
        self._require_image_store()
        token = new_token("root-template")
        self._write_file(vm.id, TEMPLATE_FILE_A, token)
        snap, names = self._snapshot_root(vm, "root snapshot for template")
        template = self._create_ready_template(snap, names, self._tpl_name("root"))
        found = self._read_file(self._deploy_from_template(template.id).id, TEMPLATE_FILE_A)
        self.assertEqual(found, token, "Deployed VM has %r, expected %r" % (found, token))

    @attr(tags=[TAG], required_hardware=True)
    def test_07_template_from_older_root_snapshot(self):
        """
        Take two ROOT snapshots, one after the other. The template made from the
        older snapshot must have the older file and not the newer one.
        """
        vm = self._require_snapshot_vm()
        self._require_image_store()
        token_a = new_token("older-a")
        token_b = new_token("older-b")
        self._write_file(vm.id, TEMPLATE_FILE_A, token_a)
        snap, names = self._snapshot_root(vm, "older root snapshot")
        self._write_file(vm.id, TEMPLATE_FILE_B, token_b)
        self._snapshot_root(vm, "newer root snapshot")
        template = self._create_ready_template(snap, names, self._tpl_name("older"))
        deployed = self._deploy_from_template(template.id)
        self.assertEqual(self._read_file(deployed.id, TEMPLATE_FILE_A), token_a)
        self.assertNotEqual(self._read_file(deployed.id, TEMPLATE_FILE_B), token_b,
                            "Template from the older snapshot contains the later file")

    @attr(tags=[TAG], required_hardware=True)
    def test_08_two_templates_from_two_snapshots(self):
        """
        Submit two createTemplate calls without waiting, one per ROOT snapshot.
        Both templates must reach Ready and both snapshots must stay BackedUp.
        """
        vm = self._require_snapshot_vm()
        self._require_image_store()
        snap_a, names_a = self._snapshot_root(vm, "first of two snapshots")
        snap_b, names_b = self._snapshot_root(vm, "second of two snapshots")
        before = self._pool_lun_uuids()
        first = self._submit_template(snap_a.id, self._tpl_name("two-a"), wait=False)
        second = self._submit_template(snap_b.id, self._tpl_name("two-b"), wait=False)
        job_a = self._wait_async_job(first.jobid)
        job_b = self._wait_async_job(second.jobid)
        self.assertEqual(job_a.jobstatus, JOB_SUCCEEDED,
                         "Template from the first snapshot failed: %s" % job_a)
        self.assertEqual(job_b.jobstatus, JOB_SUCCEEDED,
                         "Template from the second snapshot failed: %s" % job_b)
        ready_a = self._wait_template_ready(first.id)
        ready_b = self._wait_template_ready(second.id)
        self.assertNotEqual(ready_a.id, ready_b.id, "Both templates have the same ID")
        self._assert_snapshot_kept(snap_a, names_a)
        self._assert_snapshot_kept(snap_b, names_b)
        self.assertEqual(self._pool_lun_uuids(), before,
                         "Primary storage changed while creating the two templates")

    @attr(tags=[TAG], required_hardware=True)
    def test_09_delete_template_keeps_snapshot(self):
        """
        Delete a ready template. The template is gone and its source snapshot is
        still BackedUp in CloudStack and on ONTAP.
        """
        vm = self._require_snapshot_vm()
        self._require_image_store()
        snap, names = self._snapshot_root(vm, "root snapshot for template delete")
        template = self._create_ready_template(snap, names, self._tpl_name("delete-me"))
        self._delete_template(template.id)
        self._wait_template_gone(template.id)
        self._assert_snapshot_kept(snap, names)

    @attr(tags=[TAG], required_hardware=True)
    def test_10_delete_snapshot_keeps_template(self):
        """
        Delete the source snapshot after its template is Ready. The template stays
        Ready and still deploys with the file written before the snapshot.
        """
        vm = self._require_snapshot_vm()
        self._require_image_store()
        token = new_token("snapshot-deleted")
        self._write_file(vm.id, TEMPLATE_FILE_A, token)
        snap, names = self._snapshot_root(vm, "snapshot deleted after template")
        template = self._create_ready_template(snap, names, self._tpl_name("keeps-template"))
        self._delete_volume_snapshot_with_retry(snap.id)
        self._wait_until_gone(
            lambda: self._volume_snapshot_listed(snap.id),
            "Snapshot %s still listed after delete" % snap.id)
        if snap.id in self._volume_snapshot_ids:
            self._volume_snapshot_ids.remove(snap.id)
        self._created_ontap_snaps -= set(names)
        self._wait_ontap_snaps_gone(names)
        ready = self._wait_template_ready(template.id)
        self.assertTrue(_enabled(getattr(ready, "isready", False)))
        found = self._read_file(self._deploy_from_template(template.id).id, TEMPLATE_FILE_A)
        self.assertEqual(found, token)

    @attr(tags=[TAG], required_hardware=True)
    def test_11_template_stores_attributes(self):
        """
        Create a template with password-enabled and dynamically-scalable set. The
        template must store both flags and the suite template's OS type.
        """
        vm = self._require_snapshot_vm()
        self._require_image_store()
        snap, names = self._snapshot_root(vm, "root snapshot for attributes")
        template = self._create_ready_template(
            snap, names, self._tpl_name("attrs"),
            passwordenabled=True, isdynamicallyscalable=True)
        self.assertTrue(_enabled(getattr(template, "passwordenabled", False)),
                        "Template did not store passwordenabled")
        self.assertTrue(_enabled(getattr(template, "isdynamicallyscalable", False)),
                        "Template did not store isdynamicallyscalable")
        self.assertEqual(getattr(template, "ostypeid", None), self._ostype_id(),
                         "Template OS type is not the suite template's OS type")

    @attr(tags=[TAG], required_hardware=True)
    def test_12_template_after_vm_expunged(self):
        """
        Snapshot the ROOT disk of a second VM, expunge that VM, then create the
        template from the snapshot. The template must deploy with the file.
        """
        self._require_snapshot_vm()
        self._require_image_store()
        source = self._deploy_from_template(self.__class__.template_id)
        token = new_token("vm-gone")
        self._write_file(source.id, TEMPLATE_FILE_A, token)
        snap, names = self._snapshot_root(source, "snapshot of VM that will be expunged")
        self._expunge_tracked(source.id)
        template = self._create_ready_template(
            snap, names, self._tpl_name("after-expunge"), suite_running=True)
        found = self._read_file(self._deploy_from_template(template.id).id, TEMPLATE_FILE_A)
        self.assertEqual(found, token)

    @attr(tags=[TAG], required_hardware=True)
    def test_13_data_snapshot_template_unbootable(self):
        """
        Create a template from a DATA volume snapshot and deploy a VM from it.
        The deployment must succeed and the VM must reach Running, so a network,
        host or capacity failure fails the test. The KVM host must then show the
        guest never loaded an OS: libvirt reports the domain running and its
        root disk read counter stays flat and tiny, which is the BIOS probing
        for a bootable device. SSH being unreachable is checked as well.
        """
        vm = self._require_snapshot_vm()
        self._require_data_attached(vm)
        self._require_image_store()
        self.assertTrue(
            self.kvm_hosts_ssh_creds,
            "No KVM host SSH credentials are configured for the host-side no-boot check")
        snap, names = self._snapshot_volume(self.__class__.volume.id,
                                            "data snapshot for template")
        template = self._create_ready_template(snap, names, self._tpl_name("data-disk"))
        deployed = self._deploy_data_template(template.id)
        self._assert_vm_has_no_bootable_disk(deployed.id)
        try:
            self._read_file(deployed.id, TEMPLATE_FILE_A, connect_timeout=60)
        except Exception as exc:
            logger.info("test_13: SSH to the VM from the data-disk template failed "
                        "as expected: %s" % exc)
        else:
            self.fail("VM deployed from a data-disk snapshot template accepted SSH")

    @attr(tags=[TAG], required_hardware=True)
    def test_14_reject_missing_template_fields(self):
        """
        Call createTemplate once with an empty name and once with no OS type. Both
        calls must be rejected and no template may be created.
        """
        vm = self._require_snapshot_vm()
        self._require_image_store()
        snap, names = self._snapshot_root(vm, "snapshot for rejected template")
        before = self._pool_lun_uuids()
        for label, name, ostype in (("empty name", "", True),
                                    ("no OS type", self._tpl_name("no-os"), False)):
            try:
                response = self._submit_template(snap.id, name, ostype=ostype)
            except Exception as exc:
                logger.info("test_14: %s rejected: %s" % (label, exc))
                continue
            self.fail("createTemplate with %s was accepted (template %s)"
                      % (label, getattr(response, "id", None)))
        self.assertEqual(self._pool_lun_uuids(), before,
                         "A rejected createTemplate changed primary storage")
        self._assert_snapshot_kept(snap, names)

    @attr(tags=[TAG], required_hardware=True)
    def test_15_reject_second_template_same_snapshot(self):
        """
        Submit two createTemplate calls for one snapshot without waiting. Exactly
        one must succeed and reach Ready. The other must be rejected with a
        concurrent or duplicate-state error, either when it is submitted or as a
        failed job. The losing template must not be Ready, no template may stay
        in Creating, the account must gain exactly the winning template, and the
        snapshot must return to BackedUp.
        """
        vm = self._require_snapshot_vm()
        self._require_image_store()
        snap, names = self._snapshot_root(vm, "snapshot for two template creates")
        before_ids = self._account_template_ids()
        before_primary = self._pool_lun_uuids()

        calls = []
        for label in ("race-a", "race-b"):
            try:
                response = self._submit_template(snap.id, self._tpl_name(label), wait=False)
            except Exception as exc:
                calls.append({"label": label, "response": None, "error": str(exc)})
                continue
            calls.append({"label": label, "response": response, "error": None})
        for call in calls:
            if call["response"] is None:
                continue
            job = self._wait_async_job(call["response"].jobid)
            if job.jobstatus != JOB_SUCCEEDED:
                call["error"] = self._job_error_text(job)

        outcome = [(c["label"], c["error"]) for c in calls]
        logger.info("test_15: outcomes (label, error): %s", outcome)
        winners = [c for c in calls if c["error"] is None]
        losers = [c for c in calls if c["error"] is not None]
        self.assertEqual(len(winners), 1,
                         "Expected one template create to succeed, outcomes: %s" % outcome)
        self.assertEqual(len(losers), 1,
                         "Expected one template create to be rejected, outcomes: %s" % outcome)
        winner, loser = winners[0], losers[0]
        self.assertTrue(
            CONCURRENT_REJECTION.search(loser["error"]),
            "The losing create was not rejected for the concurrent or duplicate state: %s"
            % loser["error"])

        self._wait_template_ready(winner["response"].id)
        loser_id = getattr(loser["response"], "id", None) if loser["response"] else None
        if loser_id:
            for record in self._template_record(loser_id):
                self.assertFalse(
                    _enabled(getattr(record, "isready", False)),
                    "Losing template %s is Ready" % loser_id)
        self._assert_no_template_in_progress()
        added = self._account_template_ids() - before_ids
        self.assertEqual(
            added, {winner["response"].id},
            "Expected the account to gain only the winning template %s, gained %s"
            % (winner["response"].id, sorted(added)))
        self._wait_snapshot_backed_up(snap.id)
        self._assert_snapshot_kept(snap, names)
        self.assertEqual(self._pool_lun_uuids(), before_primary,
                         "Primary storage changed after the two template creates")

    @attr(tags=[TAG], required_hardware=True)
    def test_16_template_chain_preserves_root_not_data(self):
        """Chain two templates; ROOT data follows the chain but DATA does not."""
        source = self._require_snapshot_vm()
        self._require_image_store()

        first_root = new_token("chain-root-1")
        self._write_file(source.id, TEMPLATE_FILE_A, first_root)
        snap1, names1 = self._snapshot_root(source, "chain source root")
        template1 = self._create_ready_template(
            snap1, names1, self._tpl_name("chain-1"))
        vm1 = self._deploy_from_template(template1.id)
        self.assertEqual(self._read_file(vm1.id, TEMPLATE_FILE_A), first_root)

        self._detach_volume_if_attached(self.__class__.volume.id)
        attach = attachVolumeAPI.attachVolumeCmd()
        attach.id = self.__class__.volume.id
        attach.virtualmachineid = vm1.id
        self.apiClient.attachVolume(attach)
        attached = self._poll_volume_field(
            self.__class__.volume.id, "virtualmachineid", vm1.id, timeout=120)
        self.assertIsNotNone(attached, "DATA volume was not attached to chain VM-1")

        second_root = new_token("chain-root-2")
        data_token = new_token("chain-data")
        self._write_file(vm1.id, TEMPLATE_FILE_B, second_root)
        self._write_data_disk_marker(vm1.id, data_token)
        self.assertEqual(self._read_file(vm1.id, TEMPLATE_FILE_B), second_root)
        with self._guest_of(vm1.id) as guest:
            self.assertEqual(guest.read_data_marker(), data_token)

        snap2, names2 = self._snapshot_root(vm1, "chain VM-1 root")
        template2 = self._create_ready_template(
            snap2, names2, self._tpl_name("chain-2"))
        vm2 = self._deploy_from_template(template2.id)
        self.assertEqual(self._read_file(vm2.id, TEMPLATE_FILE_A), first_root)
        self.assertEqual(self._read_file(vm2.id, TEMPLATE_FILE_B), second_root)

        cmd = listVolumesAPI.listVolumesCmd()
        cmd.virtualmachineid = vm2.id
        cmd.type = "DATADISK"
        cmd.listall = True
        self.assertFalse(
            self.apiClient.listVolumes(cmd) or [],
            "Chain VM-2 inherited a DATA volume; templates must contain ROOT only")

    @attr(tags=[TAG], required_hardware=True)
    def test_17_destroy_vm_and_cleanup(self):
        """Destroy the VMs, delete the data volume and the pool."""
        self.step_27_destroy_vm_and_cleanup()
