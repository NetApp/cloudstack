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

Tests are numbered test_01 ... test_32, plus test_03a and test_03b, and
must run in that order.  Each step builds on the shared state established
by the previous step.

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
  10  Snapshot the ROOT volume of the running VM
  11  Snapshot the DATA volume of the running VM (kept for step 14)
  12  Revert a volume snapshot while the VM is Running — rejected
  13  ROOT volume revert: write before-snapshot, snapshot, write
      after-snapshot, revert, file is back to before-snapshot
  14  DATA: snapshot again, revert to the step-11 snapshot then to this
      one, then delete both while the VM is still running
  15  Write before-s1; VM snapshot of the running VM (kept for step 17)
  16  Write before-s2, stop, VM snapshot (kept for step 17)
  17  Revert to the step-15 snapshot, then to the step-16 snapshot, then
      delete both while the VM is still running
  18  Two VM snapshot requests for the same VM at once — both succeed
  19  Deploy a second VM whose ROOT disk is on the same pool
  20  Revert VM-A's ROOT; VM-B's file is unchanged
  21  VM snapshots of both VMs at the same time
  22  Volume snapshot of VM-A while VM-B's ROOT reverts
  23  VM snapshot of VM-A while VM-B reverts to its VM snapshot
  24  Memory (snapshotmemory=true) VM snapshot request — accepted with
      hypervisor fallback (ONTAP FlexVol snapshots are disk-only)
  25  Create a second FlexVol (own ONTAP pool), hot-attach a data volume
      placed on it directly so VM-A's volumes span two FlexVols, then take
      a VM snapshot of VM-A — exercises OntapVMSnapshotStrategy's temporary
      consistency-group two-phase flow instead of the single-FlexVol path
      (kept for steps 26–28)
  26  Multi-FlexVol VM snapshot on a Stopped VM; reuses pool2+vol2 from
      step 25, writes marker_c, stops VM, takes snapshot_c via CG two-phase flow
  27  Chain revert: revert to snapshot_c (newer, stopped-VM) and verify
      marker_c; revert to snapshot_b (older, running-VM) and verify marker_b
  28  Delete snapshot_c and snapshot_b; verify both ONTAP per-FlexVol
      snapshots are removed from both pools
  29  Detach the ONTAP data volume from the VM
  30  Grow the detached data volume
  31  Expunge the second VM while it still has a VM snapshot
  32  Destroy VM (cache still survives); delete ONTAP volume; enter
      maintenance; force-delete pool

Snapshot steps only create and verify; tearDown deletes every snapshot the
step created and waits for its FlexVol snapshot to go.  Step 11 keeps its
DATA snapshot so step 14 can revert to it and then delete both DATA
snapshots while the VM is running.  Steps 15 and 16 keep their VM snapshots
so step 17 can revert to them and then delete both while the VM is running.
Step 25 creates the second FlexVol/pool/volume and keeps its VM snapshot
so steps 26–28 can take a stopped-VM snapshot, chain-revert, then delete
both snapshots, while the VM keeps running throughout.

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

import base64
import logging
import random
import time
import unittest

from nose.plugins.attrib import attr

from marvin.cloudstackAPI import (
    attachVolume as attachVolumeAPI,
    createNetwork as createNetworkAPI,
    createStoragePool as createStoragePoolAPI,
    deleteNetwork as deleteNetworkAPI,
    deleteStoragePool as deleteStoragePoolAPI,
    deleteVolume as deleteVolumeAPI,
    deployVirtualMachine as deployVirtualMachineAPI,
    destroyVirtualMachine as destroyVirtualMachineAPI,
    detachVolume as detachVolumeAPI,
    enableStorageMaintenance,
    listNetworkOfferings as listNetworkOfferingsAPI,
    listNetworks as listNetworksAPI,
    listVirtualMachines as listVirtualMachinesAPI,
    listVolumes as listVolumesAPI,
    stopVirtualMachine as stopVirtualMachineAPI,
    updateStoragePool as updateStoragePoolAPI,
)
from marvin.lib.base import ServiceOffering, Snapshot, StoragePool, VmSnapshot, Volume
from marvin.lib.common import list_storage_pools

from guest_ssh import GuestSsh, guest_credentials, new_token, open_ssh_port
from ontap_test_base import OntapRestClient, OntapTestBase, _parse_pool_details, get_datacenter_config
from helpers import template_cache_util as tcu
from helpers.snapshot_helper import (
    create_with_retry,
    delete_with_lock_retry,
    is_rejected,
    run_concurrent,
    run_concurrent_with_retry,
    snapshot_and_revert_with_retry,
)
from helpers.template_cache_base import (
    find_ready_kvm_template,
    tagged_compute_offering_data,
    template_cache_capacity_bytes,
    template_cache_tags,
)

logger = logging.getLogger("TestOntapVMVolumeAttach")

TAG = "vm_volume_workflow"

# Must stay in sync with OntapStorageConstants.ONTAP_TEMP_CG_PREFIX.
TEMP_CG_PREFIX = "cs-temp-cg-"
MEMORY_SNAPSHOT_REJECT_MESSAGE = "not supported for VMs on ONTAP managed storage"


# ---------------------------------------------------------------------------
# Test data
# ---------------------------------------------------------------------------

class TestData:
    account = "account"
    ontap = "ontap"
    primaryStorage = "primaryStorage"
    provider = "provider"
    scope = "scope"
    tags = "tags"

    DETAIL_USERNAME = "username"
    DETAIL_PASSWORD = "password"
    DETAIL_SVM_NAME = "svmName"
    DETAIL_PROTOCOL = "protocol"
    DETAIL_STORAGE_IP = "storageIP"

    ONTAP_MIN_VOLUME_SIZE = 1677721600
    # Used when ontap.cfg has neither templateCacheCapacitybytes nor capacitybytes.
    DEFAULT_POOL_SIZE = 50 * 1024 ** 3

    def __init__(self, storage_ip, svm_name, username, password,
                 protocol="NFS3", scope="CLUSTER", provider="NetApp ONTAP",
                 tags="ontap-nfs3", capacitybytes=None):
        if not capacitybytes:
            capacitybytes = TestData.DEFAULT_POOL_SIZE
        encoded_password = base64.b64encode(password.encode()).decode()
        self.testdata = {
            TestData.ontap: {
                TestData.DETAIL_STORAGE_IP: storage_ip,
                TestData.DETAIL_SVM_NAME: svm_name,
                TestData.DETAIL_USERNAME: username,
                TestData.DETAIL_PASSWORD: password,
            },
            TestData.account: {
                "email": "ontap-vm-vol@test.com",
                "firstname": "ONTAP",
                "lastname": "VMVol",
                "username": "ontap_vm_vol_%d" % random.randint(0, 9999),
                "password": "password",
            },
            TestData.primaryStorage: {
                "name": "OntapVMVol_%d" % random.randint(0, 9999),
                TestData.scope: scope,
                TestData.provider: provider,
                TestData.tags: tags,
                "capacitybytes": capacitybytes,
                "managed": True,
                "details": {
                    TestData.DETAIL_USERNAME: username,
                    TestData.DETAIL_PASSWORD: encoded_password,
                    TestData.DETAIL_SVM_NAME: svm_name,
                    TestData.DETAIL_PROTOCOL: protocol,
                    TestData.DETAIL_STORAGE_IP: storage_ip,
                },
            },
        }


# ---------------------------------------------------------------------------
# Sequential workflow test class
# ---------------------------------------------------------------------------

class TestOntapVMVolumeAttach(OntapTestBase):
    """
    Tests ONTAP data volume lifecycle with a running CloudStack VM whose ROOT
    volume is on the ONTAP pool (primary template cache).

    All tests are sequential — state is carried on class attributes.
    """

    PROTOCOL = "NFS3"

    # ---- extra shared state beyond OntapTestBase -----------------------
    vm = None              # running VirtualMachine
    vm2 = None             # second VM used only to verify template-cache reuse
    template_id = None     # KVM template ID discovered at setup
    template_db_id = None  # numeric vm_template.id (template_spool_ref key)
    pool_db_id = None      # numeric storage_pool.id (template_spool_ref key)
    service_offering_id = None
    network_id = None      # None for Basic zones
    _created_network_id = None  # network created by this suite for Advanced zones
    initial_volume_size = None
    target_volume_size = None
    volume_path = None
    vm_ssh = None          # (public_ip, public_port) forwarded to vm:22
    vm2_ssh = None
    vm_snap_running = None  # step 15 snapshot, reused by step 17
    vm_snap_stopped = None  # step 16 snapshot, reused by step 17
    token_s1 = None
    token_s2 = None
    kept_ontap_snaps = None
    data_snap_older = None  # step 11 DATA snapshot, reused by step 14
    data_token_older = None
    kept_data_ontap_snaps = None
    guest_user = "root"
    guest_password = "password"

    # ---- multi-FlexVol VM-snapshot edge cases (steps 23a-23f) ----------
    storage_ip = None
    ontap_username = None
    ontap_password = None
    multi_flexvol_pool = None   # step 25 second FlexVol; kept through 28
    multi_flexvol_volume = None
    multi_flexvol_snap = None   # step 25 snapshot (snapshot_b); kept through 28
    multi_flexvol_snap_names_pool1 = None
    multi_flexvol_snap_names_pool2 = None
    multi_flexvol_token_before = None    # marker_b written before snapshot_b
    multi_flexvol_snap_e = None          # step 26 stopped-VM snapshot (snapshot_c)
    multi_flexvol_snap_names_pool1_e = None
    multi_flexvol_snap_names_pool2_e = None
    multi_flexvol_token_e = None         # marker_e written before snapshot_e

    _vol_name_prefix = "OntapVMVol"

    # ---- setup ---------------------------------------------------------

    @classmethod
    def setUpClass(cls):
        super(TestOntapVMVolumeAttach, cls).setUpClass()
        testclient = super(
            TestOntapVMVolumeAttach, cls
        ).getClsTestClient()

        cls.apiClient = testclient.getApiClient()
        cls.dbConnection = testclient.getDbConnection()
        config = get_datacenter_config(testclient, cls)

        ontap_cfg = config.get("ontap", {})
        pool_cfg = config.get("storagePool", {})
        storage_ip = ontap_cfg.get("storageIP", "")
        svm_name = ontap_cfg.get("svmName", "")
        username = ontap_cfg.get("username", "")
        password = ontap_cfg.get("password", "")
        nfs3_cfg = pool_cfg.get("protocols", {}).get("nfs3", {})
        if not nfs3_cfg.get("enabled", True):
            raise unittest.SkipTest(
                "NFS3 tests disabled in ontap.cfg "
                "(set protocols.nfs3.enabled=true to enable)"
            )
        protocol = "NFS3"
        scope = pool_cfg.get("storagePoolScope", "CLUSTER")
        provider = pool_cfg.get("storagePoolProvider", "NetApp ONTAP")
        # Dedicated tag shared by the pool and the compute offering so the
        # VM's ROOT volume is placed on this ONTAP pool (template cache path).
        tags = template_cache_tags(nfs3_cfg, "nfs3")
        capacitybytes = template_cache_capacity_bytes(pool_cfg)

        cls.testdata = TestData(
            storage_ip, svm_name, username, password,
            protocol=protocol, scope=scope, provider=provider,
            tags=tags, capacitybytes=capacitybytes,
        ).testdata
        cls.ontap = OntapRestClient(storage_ip, username, password)
        cls.svm_name = svm_name
        cls.storage_ip = storage_ip
        cls.ontap_username = username
        cls.ontap_password = password

        cls._setup_cloudstack_resources(config, cls.testdata[TestData.account])

        cls.guest_user, cls.guest_password = guest_credentials(config)

        # Discover a suitable user KVM template in the zone (must be fully
        # downloaded; system-type templates are excluded as they cannot be
        # deployed as user VMs).  Prefer the template named in ontap.cfg
        # (cloudstack.templateName) so the right guest credentials apply.
        preferred_tpl_name = config.get("cloudstack", {}).get("templateName")
        template = find_ready_kvm_template(
            cls.apiClient, cls.zone.id, template_name=preferred_tpl_name
        )
        if template is not None:
            cls.template_id = template.id
            cls.template_db_id = tcu.get_db_id(
                cls.dbConnection, "vm_template", cls.template_id
            )
        else:
            logger.warning(
                "No ready user KVM template found in zone '%s'. "
                "Tests that deploy VMs will be skipped until a template "
                "finishes downloading." % cls.zone.name
            )
            cls.template_id = None

        service_offering = ServiceOffering.create(
            cls.apiClient, tagged_compute_offering_data(tags, "OntapNFS3VMSO")
        )
        cls._cleanup.append(service_offering)
        cls.service_offering_id = service_offering.id

        # Detect zone type; resolve network ID for Advanced zones
        cls.network_id = None
        zone_type = getattr(cls.zone, "networktype", "Basic")
        if zone_type.lower() == "advanced":
            # Find a network already accessible to the test account
            net_cmd = listNetworksAPI.listNetworksCmd()
            net_cmd.zoneid = cls.zone.id
            net_cmd.account = cls.account.name
            net_cmd.domainid = cls.domain.id
            nets = cls.apiClient.listNetworks(net_cmd) or []
            if nets:
                cls.network_id = nets[0].id
            else:
                # Create an Isolated guest network for the test account
                no_cmd = listNetworkOfferingsAPI.listNetworkOfferingsCmd()
                no_cmd.state = "Enabled"
                no_cmd.guestiptype = "Isolated"
                no_cmd.specifyvlan = "false"
                no_offerings = cls.apiClient.listNetworkOfferings(no_cmd) or []
                snat_offering = next(
                    (o for o in no_offerings
                     if "SourceNat" in o.name and "Vpc" not in o.name
                     and "NSX" not in o.name and "Netris" not in o.name),
                    no_offerings[0] if no_offerings else None
                )
                if snat_offering:
                    cn_cmd = createNetworkAPI.createNetworkCmd()
                    cn_cmd.zoneid = cls.zone.id
                    cn_cmd.networkofferingid = snat_offering.id
                    cn_cmd.name = "ontap-nfs3-vm-net-%d" % random.randint(
                        0, 9999)
                    cn_cmd.displaytext = "ONTAP NFS3 VM test network"
                    cn_cmd.account = cls.account.name
                    cn_cmd.domainid = cls.domain.id
                    net = cls.apiClient.createNetwork(cn_cmd)
                    cls.network_id = net.id
                    cls._created_network_id = net.id

    @classmethod
    def _delete_kept_multi_flexvol_state(cls):
        """Safety net: clean up steps 23b-23f's state if a step failed
        partway through, so a leaked second pool never blocks tearDownClass.
        """
        if cls.multi_flexvol_snap_e is not None:
            try:
                delete_with_lock_retry(
                    lambda: VmSnapshot.deleteVMSnapshot(cls.apiClient, cls.multi_flexvol_snap_e.id))
            except Exception as exc:
                logger.warning("tearDownClass: VM snapshot (23e) %s: %s"
                               % (cls.multi_flexvol_snap_e.id, exc))
            cls.multi_flexvol_snap_e = None
        cls.multi_flexvol_snap_names_pool1_e = None
        cls.multi_flexvol_snap_names_pool2_e = None
        cls.multi_flexvol_token_e = None
        if cls.multi_flexvol_snap is not None:
            try:
                delete_with_lock_retry(
                    lambda: VmSnapshot.deleteVMSnapshot(cls.apiClient, cls.multi_flexvol_snap.id))
            except Exception as exc:
                logger.warning("tearDownClass: VM snapshot %s: %s"
                               % (cls.multi_flexvol_snap.id, exc))
            cls.multi_flexvol_snap = None
        if cls.multi_flexvol_volume is not None:
            try:
                detach_cmd = detachVolumeAPI.detachVolumeCmd()
                detach_cmd.id = cls.multi_flexvol_volume.id
                cls.apiClient.detachVolume(detach_cmd)
            except Exception as exc:
                logger.warning("tearDownClass: detach volume %s: %s"
                               % (cls.multi_flexvol_volume.id, exc))
            try:
                delete_cmd = deleteVolumeAPI.deleteVolumeCmd()
                delete_cmd.id = cls.multi_flexvol_volume.id
                cls.apiClient.deleteVolume(delete_cmd)
            except Exception as exc:
                logger.warning("tearDownClass: delete volume %s: %s"
                               % (cls.multi_flexvol_volume.id, exc))
            cls.multi_flexvol_volume = None
        if cls.multi_flexvol_pool is not None:
            pool_id = cls.multi_flexvol_pool.id
            try:
                # Must be in Maintenance before deleteStoragePool will accept it
                pools = list_storage_pools(cls.apiClient, id=pool_id) or []
                if pools and pools[0].state != "Maintenance":
                    mc = enableStorageMaintenance.enableStorageMaintenanceCmd()
                    mc.id = pool_id
                    cls.apiClient.enableStorageMaintenance(mc)
                    deadline = time.time() + 120
                    while time.time() < deadline:
                        pools = list_storage_pools(cls.apiClient, id=pool_id) or []
                        if pools and pools[0].state == "Maintenance":
                            break
                        time.sleep(5)
                cmd = deleteStoragePoolAPI.deleteStoragePoolCmd()
                cmd.id = pool_id
                cmd.forced = True
                cls.apiClient.deleteStoragePool(cmd)
            except Exception as exc:
                logger.warning("tearDownClass: delete pool %s: %s"
                               % (pool_id, exc))
            cls.multi_flexvol_pool = None
        cls.multi_flexvol_snap_names_pool1 = None
        cls.multi_flexvol_snap_names_pool2 = None
        cls.multi_flexvol_token_before = None

    @classmethod
    def tearDownClass(cls):
        """Destroy the VMs first, then delegate pool/volume cleanup to super."""
        cls._delete_kept_multi_flexvol_state()
        cls._delete_kept_data_snapshot()
        cls._delete_kept_vm_snapshots()
        for vm in (cls.vm2, cls.vm):
            if vm is None:
                continue
            try:
                cls._stop_and_expunge_vm(vm.id)
            except Exception as e:
                logger.warning("tearDownClass: could not stop/destroy VM %s: "
                               "%s" % (vm.id, e))
                try:
                    dest_cmd = destroyVirtualMachineAPI.destroyVirtualMachineCmd()
                    dest_cmd.id = vm.id
                    dest_cmd.expunge = True
                    cls.apiClient.destroyVirtualMachine(dest_cmd)
                except Exception as de:
                    logger.warning("tearDownClass: could not destroy VM %s: "
                                   "%s" % (vm.id, de))
        cls.vm2 = None
        cls.vm = None

        # Delete the guest network created for this account in Advanced zones.
        if cls._created_network_id is not None:
            try:
                dn_cmd = deleteNetworkAPI.deleteNetworkCmd()
                dn_cmd.id = cls._created_network_id
                cls.apiClient.deleteNetwork(dn_cmd)
                cls._created_network_id = None
            except Exception as e:
                logger.warning(
                    "tearDownClass: could not delete network %s: %s"
                    % (cls._created_network_id, e))

        super(TestOntapVMVolumeAttach, cls).tearDownClass()

    @classmethod
    def _stop_and_expunge_vm(cls, vm_id):
        """Force-stop the VM if needed, then destroy it with expunge."""
        vms = cls.apiClient.listVirtualMachines(_list_vms_cmd(vm_id))
        current_state = vms[0].state if vms else "unknown"
        if current_state.lower() not in ("stopped", "destroyed",
                                          "expunging", "error"):
            stop_cmd = stopVirtualMachineAPI.stopVirtualMachineCmd()
            stop_cmd.id = vm_id
            stop_cmd.forced = True
            cls.apiClient.stopVirtualMachine(stop_cmd)
            _wait_for_vm_state(cls.apiClient, vm_id, "Stopped", timeout=120)
        dest_cmd = destroyVirtualMachineAPI.destroyVirtualMachineCmd()
        dest_cmd.id = vm_id
        dest_cmd.expunge = True
        cls.apiClient.destroyVirtualMachine(dest_cmd)

    # ---- pool creation helper -----------------------------------------

    def _create_pool(self):
        ps = self.testdata[TestData.primaryStorage]
        storage_ip = self.testdata[TestData.ontap][TestData.DETAIL_STORAGE_IP]
        pool_name = "OntapVMVol_%d" % random.randint(0, 99999)

        cmd = createStoragePoolAPI.createStoragePoolCmd()
        cmd.name = pool_name
        cmd.url = "nfs://%s/ontap" % storage_ip
        cmd.zoneid = self.zone.id
        cmd.clusterid = self.cluster.id
        cmd.podid = self.cluster.podid
        cmd.scope = ps[TestData.scope]
        cmd.provider = ps[TestData.provider]
        cmd.tags = ps[TestData.tags]
        cmd.capacitybytes = ps["capacitybytes"]
        cmd.hypervisor = "KVM"
        cmd.managed = True

        count = 1
        for key, value in ps["details"].items():
            setattr(cmd, "details[{}].{}".format(count, key), value)
            count += 1

        response = self.apiClient.createStoragePool(cmd)
        return StoragePool(response.__dict__)

    # ---- VM state helpers ----------------------------------------------

    def _volume_state(self, vol_id):
        """Return the current CloudStack state string for a volume."""
        cmd = listVolumesAPI.listVolumesCmd()
        cmd.id = vol_id
        vols = self.apiClient.listVolumes(cmd)
        return vols[0].state if vols else "unknown"

    # ---- snapshot step helpers (steps 09-23) ---------------------------

    def setUp(self):
        super(TestOntapVMVolumeAttach, self).setUp()
        self._volume_snapshot_ids = []
        self._vm_snapshot_ids = []
        self._extra_volume_ids = []
        self._created_ontap_snaps = set()

    def tearDown(self):
        """
        Delete the snapshots and extra volumes a step created, then check
        their FlexVol snapshots are gone from ONTAP.
        """
        for snap_id in self._vm_snapshot_ids:
            try:
                delete_with_lock_retry(lambda: VmSnapshot.deleteVMSnapshot(self.apiClient, snap_id))
            except Exception as exc:
                logger.warning("tearDown: VM snapshot %s: %s" % (snap_id, exc))
        self._delete_failed_vm_snapshots()
        for snap_id in self._volume_snapshot_ids:
            try:
                delete_with_lock_retry(lambda: Snapshot({"id": snap_id}).delete(self.apiClient))
            except Exception as exc:
                logger.warning("tearDown: volume snapshot %s: %s" % (snap_id, exc))
        for vol_id in self._extra_volume_ids:
            try:
                cmd = deleteVolumeAPI.deleteVolumeCmd()
                cmd.id = vol_id
                self.apiClient.deleteVolume(cmd)
            except Exception as exc:
                logger.warning("tearDown: volume %s: %s" % (vol_id, exc))
        if self._created_ontap_snaps and not self._wait_ontap_snaps_gone(
                self._created_ontap_snaps, fail=False):
            logger.warning("tearDown: FlexVol snapshots still present: %s"
                           % sorted(self._created_ontap_snaps))
        super(TestOntapVMVolumeAttach, self).tearDown()

    @classmethod
    def _destroy_second_vm(cls):
        if cls.vm2 is None:
            return
        try:
            cmd = destroyVirtualMachineAPI.destroyVirtualMachineCmd()
            cmd.id = cls.vm2.id
            cmd.expunge = True
            cls.apiClient.destroyVirtualMachine(cmd)
        except Exception as exc:
            logger.warning("Could not destroy second VM %s: %s" % (cls.vm2.id, exc))
        cls.vm2 = None
        cls.vm2_ssh = None

    @classmethod
    def _delete_kept_vm_snapshots(cls):
        """Delete the step 15/16 snapshots when step 17 did not take them over."""
        for snap in (cls.vm_snap_running, cls.vm_snap_stopped):
            if snap is None:
                continue
            try:
                delete_with_lock_retry(lambda: VmSnapshot.deleteVMSnapshot(cls.apiClient, snap.id))
            except Exception as exc:
                logger.warning("tearDownClass: VM snapshot %s: %s" % (snap.id, exc))
        cls.vm_snap_running = None
        cls.vm_snap_stopped = None
        cls.token_s1 = None
        cls.token_s2 = None
        cls.kept_ontap_snaps = set()

    @classmethod
    def _delete_kept_data_snapshot(cls):
        """Delete the step 11 DATA snapshot when step 14 did not take it over."""
        snap = cls.data_snap_older
        if snap is None:
            return
        try:
            delete_with_lock_retry(lambda: Snapshot({"id": snap.id}).delete(cls.apiClient))
        except Exception as exc:
            logger.warning("tearDownClass: volume snapshot %s: %s" % (snap.id, exc))
        cls.data_snap_older = None
        cls.data_token_older = None
        cls.kept_data_ontap_snaps = set()

    def _keep_data_snapshot(self, snap, ontap_names, token):
        """Leave the step 11 DATA snapshot in place for step 14."""
        if snap.id in self._volume_snapshot_ids:
            self._volume_snapshot_ids.remove(snap.id)
        names = set(ontap_names)
        self._created_ontap_snaps -= names
        self.__class__.data_snap_older = snap
        self.__class__.data_token_older = token
        self.__class__.kept_data_ontap_snaps = names

    def _adopt_kept_data_snapshot(self):
        """Hand the step 11 DATA snapshot to step 14."""
        snap = self.__class__.data_snap_older
        token = self.__class__.data_token_older
        if snap is None or not token:
            self.skipTest("DATA snapshot from test_11 is required")
        ontap_names = set(self.__class__.kept_data_ontap_snaps or [])
        self._volume_snapshot_ids.append(snap.id)
        self._created_ontap_snaps |= ontap_names
        self.__class__.data_snap_older = None
        self.__class__.data_token_older = None
        self.__class__.kept_data_ontap_snaps = set()
        return snap, token, ontap_names

    def _delete_volume_snapshot_while_running(self, vm, snap, ontap_names, token):
        """Delete a volume snapshot while its VM is still running."""
        delete_with_lock_retry(lambda: Snapshot({"id": snap.id}).delete(self.apiClient))
        if snap.id in self._volume_snapshot_ids:
            self._volume_snapshot_ids.remove(snap.id)
        names = set(ontap_names)
        self._created_ontap_snaps -= names
        self._wait_until_gone(
            lambda: self._volume_snapshot_listed(snap.id),
            "Volume snapshot %s still listed after delete" % snap.id)
        self._wait_ontap_snaps_gone(names)
        self.assertEqual(self._vm_state(vm.id), "Running")
        self._assert_marker(token, disk="DATA", msg="after volume snapshot delete")

    def _delete_vm_snapshot_while_running(self, vm, snap, ontap_names, token):
        """Delete a VM snapshot while that VM is still running."""
        delete_with_lock_retry(lambda: VmSnapshot.deleteVMSnapshot(self.apiClient, snap.id))
        if snap.id in self._vm_snapshot_ids:
            self._vm_snapshot_ids.remove(snap.id)
        names = set(ontap_names)
        self._created_ontap_snaps -= names
        self._wait_until_gone(
            lambda: any(item.id == snap.id for item in self._vm_snapshots_of(vm.id)),
            "VM snapshot %s still listed after delete" % snap.id)
        self._wait_ontap_snaps_gone(names)
        self.assertEqual(self._vm_state(vm.id), "Running")
        # Marker validation requires guest SSH (test_09). When running a reduced
        # subset that doesn't establish guest SSH, we still want to validate
        # snapshot create/delete flows and ONTAP state without skipping.
        if token and self.__class__.vm_ssh is not None:
            self._assert_marker(token, msg="after VM snapshot delete")

    def _ontap_names_for_snap(self, names, snap, kind):
        prefix = "cs" if kind == "volume" else "vm"
        table = "snapshots" if kind == "volume" else "vm_snapshots"
        db_id = tcu.get_db_id(self.dbConnection, table, snap.id)
        suffix = "_%s%s" % (prefix, db_id)
        return {name for name in names if str(name).endswith(suffix)}

    def _keep_vm_snapshot(self, snap, ontap_names, which):
        """Leave this VM snapshot in place for step 17."""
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
        """Hand the step 15 and 16 snapshots to this step's tearDown."""
        s1 = self.__class__.vm_snap_running
        s2 = self.__class__.vm_snap_stopped
        token_a = self.__class__.token_s1
        token_b = self.__class__.token_s2
        if s1 is None or s2 is None or not token_a or not token_b:
            self.skipTest("VM snapshots from test_15 and test_16 are required")
        ontap_names = set(self.__class__.kept_ontap_snaps or [])
        self._vm_snapshot_ids.extend([s1.id, s2.id])
        self._created_ontap_snaps |= ontap_names
        self.__class__.vm_snap_running = None
        self.__class__.vm_snap_stopped = None
        self.__class__.token_s1 = None
        self.__class__.token_s2 = None
        self.__class__.kept_ontap_snaps = set()
        return s1, s2, token_a, token_b, ontap_names

    def _require_snapshot_vm(self, ssh=True):
        if self.__class__.vm is None:
            self.skipTest("VM not deployed — test_03 was skipped (no ready template)")
        if ssh and self.__class__.vm_ssh is None:
            self.skipTest("Guest SSH not set up — test_09 must pass first")
        self._start_vm(self.__class__.vm.id)
        return self.__class__.vm

    def _require_second_vm(self):
        self._require_snapshot_vm()
        if self.__class__.vm2 is None or self.__class__.vm2_ssh is None:
            self.skipTest("Second VM not deployed — test_19 must pass first")
        self._start_vm(self.__class__.vm2.id)
        return self.__class__.vm2

    def _vm_state(self, vm_id):
        vms = self.apiClient.listVirtualMachines(_list_vms_cmd(vm_id))
        return vms[0].state if vms else None

    def _stop_vm(self, vm_id):
        if (self._vm_state(vm_id) or "").lower() == "stopped":
            return
        cmd = stopVirtualMachineAPI.stopVirtualMachineCmd()
        cmd.id = vm_id
        cmd.forced = True
        self.apiClient.stopVirtualMachine(cmd)
        self._poll_vm_state(vm_id, "Stopped", timeout=600)

    def _root_volume(self, vm_id):
        cmd = listVolumesAPI.listVolumesCmd()
        cmd.virtualmachineid = vm_id
        cmd.type = "ROOT"
        cmd.listall = True
        vols = self.apiClient.listVolumes(cmd) or []
        self.assertTrue(vols, "No ROOT volume found for VM %s" % vm_id)
        return vols[0]

    def _guest(self, which="vm"):
        host, port = getattr(self.__class__, "%s_ssh" % which)
        return GuestSsh(host, port, self.guest_user, self.guest_password)

    def _write_marker(self, token, which="vm", disks=("ROOT",)):
        with self._guest(which) as guest:
            if "ROOT" in disks:
                guest.write_root_marker(token)
            if "DATA" in disks:
                guest.write_data_marker(token)

    def _assert_marker(self, token, which="vm", disk="ROOT", msg=""):
        with self._guest(which) as guest:
            found = guest.read_data_marker() if disk == "DATA" else guest.read_root_marker()
        self.assertEqual(found, token, "%s: %s marker on %s is %r, expected %r"
                         % (msg, disk, which, found, token))

    def _ontap_snap_names(self):
        return {s.get("name") for s in self.ontap.list_snapshots(self.__class__.pool.name)}

    def _assert_new_ontap_snaps(self, before, snaps, kind, msg):
        """Return the FlexVol snapshot created for each CloudStack snapshot.

        A volume snapshot is stored as ``..._cs<dbId>`` and a VM snapshot as
        ``..._vm<dbId>``. ONTAP snapshots from its own schedule, such as
        ``hourly.*`` or ``Anti_ransomware_*``, are ignored.
        """
        new = self._ontap_snap_names() - before
        prefix = "cs" if kind == "volume" else "vm"
        table = "snapshots" if kind == "volume" else "vm_snapshots"
        matched = set()
        missing = []
        for snap in snaps:
            db_id = tcu.get_db_id(self.dbConnection, table, snap.id)
            suffix = "_%s%s" % (prefix, db_id)
            hits = sorted(name for name in new if name.endswith(suffix))
            if len(hits) != 1:
                missing.append("%s (suffix %s, matches %s)" % (snap.id, suffix, hits))
            else:
                matched.add(hits[0])
        self.assertFalse(
            missing,
            "%s: FlexVol snapshot missing for %s; new FlexVol snapshots: %s"
            % (msg, missing, sorted(new)))
        ignored = new - matched
        if ignored:
            logger.info("%s: ignoring FlexVol snapshots not created by this step: %s",
                        msg, sorted(ignored))
        self._created_ontap_snaps |= matched
        return matched

    def _assert_ontap_snaps_present(self, names, msg):
        missing = set(names) - self._ontap_snap_names()
        self.assertFalse(missing, "%s: FlexVol snapshots missing: %s" % (msg, sorted(missing)))

    def _wait_ontap_snaps_gone(self, names, timeout=180, fail=True):
        names = set(names)
        deadline = time.time() + timeout
        left = names
        while time.time() < deadline:
            left = names & self._ontap_snap_names()
            if not left:
                return True
            time.sleep(5)
        if fail:
            self.fail("FlexVol snapshots %s still present after %ds" % (sorted(left), timeout))
        return False

    def _take_volume_snapshot(self, volume_id):
        snap = create_with_retry(
            lambda: Snapshot.create(self.apiClient, volume_id,
                                    account=self.account.name, domainid=self.domain.id))
        self._volume_snapshot_ids.append(snap.id)
        self.assertEqual(snap.state, "BackedUp",
                         "Volume snapshot %s is %s, expected BackedUp" % (snap.id, snap.state))
        return snap

    def _take_vm_snapshot(self, vm_id):
        snap = create_with_retry(
            lambda: VmSnapshot.create(self.apiClient, vm_id, snapshotmemory="false",
                                      name="ontap_%d" % random.randint(0, 999999)))
        self._vm_snapshot_ids.append(snap.id)
        self.assertEqual(snap.state, "Ready",
                         "VM snapshot %s is %s, expected Ready" % (snap.id, snap.state))
        return snap

    def _vm_snapshots_of(self, vm_id):
        return VmSnapshot.list(self.apiClient, virtualmachineid=vm_id, listall=True) or []

    def _delete_failed_vm_snapshots(self):
        """Delete VM snapshots left in Error by a rejected create.

        A rejected createVMSnapshot (ONTAP refusing while a revert's clones
        exist) leaves its record behind with no id the test ever saw. Any
        Instance Snapshot, even in Error, blocks detach, resize and destroy.
        """
        for vm in (self.__class__.vm, self.__class__.vm2):
            if vm is None:
                continue
            try:
                stale = [s for s in self._vm_snapshots_of(vm.id)
                         if (getattr(s, "state", "") or "").lower() == "error"]
            except Exception as exc:
                logger.warning("tearDown: could not list VM snapshots of %s: %s"
                               % (vm.id, exc))
                continue
            for snap in stale:
                try:
                    delete_with_lock_retry(lambda: VmSnapshot.deleteVMSnapshot(self.apiClient, snap.id))
                except Exception as exc:
                    logger.warning("tearDown: failed VM snapshot %s: %s"
                                   % (snap.id, exc))

    def _volume_snapshot_listed(self, snap_id):
        listed = Snapshot.list(self.apiClient, id=snap_id, listall=True) or []
        return any(getattr(item, "id", None) == snap_id for item in listed)

    def _wait_until_gone(self, still_there, msg, timeout=180):
        deadline = time.time() + timeout
        while time.time() < deadline and still_there():
            time.sleep(5)
        self.assertFalse(still_there(), msg)

    def _volume_revert_flow(self, disk):
        """Write A, snapshot, write B, stop, revert, start; expect A."""
        vm = self._require_snapshot_vm()
        volume_id = (self.__class__.volume.id if disk == "DATA"
                     else self._root_volume(vm.id).id)
        token_a = new_token("before-volume-snapshot")
        token_b = new_token("after-volume-snapshot")
        self._write_marker(token_a, disks=(disk,))
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(volume_id)
        new = self._assert_new_ontap_snaps(before, [snap], "volume", "%s volume snapshot" % disk)
        self._write_marker(token_b, disks=(disk,))

        self._stop_vm(vm.id)
        Volume.revertToSnapshot(self.apiClient, snap.id)
        self._assert_ontap_snaps_present(new, "after revert")
        self._start_vm(vm.id)
        self._assert_marker(token_a, disk=disk,
                            msg="after revert (write after snapshot was %s)" % token_b)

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
        pool = self._create_pool()
        self.__class__.pool = pool
        self.__class__.pool_db_id = tcu.get_db_id(
            self.dbConnection, "storage_pool", pool.id
        )

        self.assertEqual(
            pool.state, "Up",
            "Pool state should be 'Up', got '%s'" % pool.state
        )

        ontap_vol = self.ontap.get_volume(pool.name)
        self.assertIsNotNone(
            ontap_vol,
            "ONTAP FlexVol not created for pool '%s'" % pool.name
        )
        self.assertEqual(
            ontap_vol.get("state"), "online",
            "ONTAP FlexVol should be 'online', got '%s'"
            % ontap_vol.get("state")
        )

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
        self.assertIsNotNone(self.__class__.pool,
                             "Pool absent — test_01 must pass first")

        pool = self.__class__.pool
        vol = self._create_volume(pool.id)
        self.__class__.volume = vol
        self.assertIsNotNone(vol, "createVolume returned None")

        vol_state = self._volume_state(vol.id)
        self.assertIn(
            vol_state.lower(), ("allocated", "ready"),
            "Volume should be 'Allocated' or 'Ready', got '%s'" % vol_state
        )

        ontap_vol = self.ontap.get_volume(pool.name)
        self.assertIsNotNone(
            ontap_vol,
            "ONTAP FlexVol disappeared after data volume creation"
        )
        self.assertEqual(
            ontap_vol.get("state"), "online",
            "ONTAP FlexVol should still be 'online' after volume creation"
        )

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
        self.assertIsNotNone(self.__class__.pool,
                             "Pool absent — test_01 must pass first")
        if self.__class__.template_id is None:
            self.skipTest(
                "No ready user KVM template available — "
                "waiting for template download to complete"
            )
        self.assertIsNotNone(self.__class__.service_offering_id,
                             "No service offering available — check setup")

        cmd = deployVirtualMachineAPI.deployVirtualMachineCmd()
        cmd.zoneid = self.zone.id
        cmd.templateid = self.__class__.template_id
        cmd.serviceofferingid = self.__class__.service_offering_id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        if self.__class__.network_id:
            cmd.networkids = self.__class__.network_id

        vm = self._deploy_vm(cmd)
        self.assertIsNotNone(vm, "deployVirtualMachine returned None")
        self.__class__.vm = vm

        vm_obj = self._poll_vm_state(vm.id, "Running")
        self.assertEqual(
            vm_obj.state, "Running",
            "VM should be 'Running', got '%s'" % vm_obj.state
        )

        pool = self.__class__.pool
        self._assert_root_on_pool(vm.id, pool)
        spool = self._wait_for_ready_spool_ref(self.__class__.pool_db_id)
        self._assert_cache_on_ontap(pool, spool)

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
        if self.__class__.vm is None:
            self.skipTest("VM not deployed — test_03 was skipped (no ready template)")
        self.assertIsNotNone(self.__class__.volume,
                             "Volume absent — test_02 must pass first")

        vm = self.__class__.vm
        vol = self.__class__.volume

        cmd = attachVolumeAPI.attachVolumeCmd()
        cmd.id = vol.id
        cmd.virtualmachineid = vm.id
        attached = self.apiClient.attachVolume(cmd)
        self.assertIsNotNone(attached, "attachVolume returned None")

        # On ONTAP/NFS shared storage CloudStack does not transition the volume
        # state to 'In Use' — attachment is indicated by virtualmachineid being
        # set on the volume record.  Poll on that field instead of state.
        deadline = time.time() + 120
        vol_vmid = None
        while time.time() < deadline:
            vols = self.apiClient.listVolumes(_list_vols_cmd(vol.id))
            vol_vmid = getattr(vols[0], "virtualmachineid", None) if vols else None
            if vol_vmid:
                break
            time.sleep(5)

        self.assertEqual(
            vol_vmid, vm.id,
            "Volume should be attached to VM %s after attach, "
            "got virtualmachineid=%s" % (vm.id, vol_vmid)
        )

        # VM must still be Running
        vm_obj = self._poll_vm_state(vm.id, "Running", timeout=30)
        self.assertEqual(vm_obj.state, "Running",
                         "VM should still be 'Running' after volume attach")

        # ONTAP FlexVol must remain online
        pool = self.__class__.pool
        ontap_vol = self.ontap.get_volume(pool.name)
        self.assertIsNotNone(ontap_vol, "ONTAP FlexVol not found after attach")
        self.assertEqual(
            ontap_vol.get("state"), "online",
            "ONTAP FlexVol should be 'online' after attach"
        )

        # ONTAP: NFS3 uses lazy file creation — the volume data file is
        # materialised on the FlexVol only when CloudStack calls createAsync
        # during attachVolume.  Verify that the file now exists.
        files = self.ontap.list_files_in_volume(pool.name)
        vol_file = next((f for f in files if vol.id in f), None)
        self.assertIsNotNone(
            vol_file,
            "No data file matching volume UUID '%s' found in FlexVol '%s' "
            "after attach; files present: %s" % (vol.id, pool.name, files)
        )

        volumes = self.apiClient.listVolumes(_list_vols_cmd(vol.id)) or []
        self.assertTrue(volumes, "Attached volume is not listed in CloudStack")
        initial_size = int(volumes[0].size)
        self.__class__.initial_volume_size = initial_size
        self.__class__.target_volume_size = (
            (initial_size // (1024 ** 3)) + 1
        ) * (1024 ** 3)
        self.__class__.volume_path = vol_file

        backend_size = self._get_qcow2_virtual_size(pool.id, vol_file)
        self.assertEqual(
            backend_size, initial_size,
            "Initial qcow2 virtual size should match the CloudStack volume size"
        )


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
        vm = self._require_snapshot_vm(ssh=False)
        if not self.__class__.network_id:
            self.skipTest("Snapshot steps need an Advanced zone guest network for SSH")
        pool_id = self.__class__.pool.id
        root = self._root_volume(vm.id)
        self.assertEqual(getattr(root, "storageid", None), pool_id,
                         "ROOT volume is on '%s', not the ONTAP test pool"
                         % getattr(root, "storage", None))
        vols = self.apiClient.listVolumes(_list_vols_cmd(self.__class__.volume.id)) or []
        self.assertTrue(vols and getattr(vols[0], "virtualmachineid", None) == vm.id,
                        "DATA volume must be attached before the snapshot steps")

        host, port, _ = open_ssh_port(self.apiClient, vm.id, self.__class__.network_id)
        self.__class__.vm_ssh = (host, port)
        token = new_token("ssh-access-test")
        self._write_marker(token, disks=("ROOT", "DATA"))
        self._assert_marker(token, disk="ROOT", msg="guest access")
        self._assert_marker(token, disk="DATA", msg="guest access")

    # ------------------------------------------------------------------
    # Steps 08-12 - Volume snapshots
    # ------------------------------------------------------------------

    @attr(tags=[TAG], required_hardware=True)
    def test_10_root_volume_snapshot_create(self):
        """
        VS-01: snapshot the ROOT volume of the running VM.
        Verifies: state BackedUp; VM stays Running; one new FlexVol snapshot.
        """
        vm = self._require_snapshot_vm()
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(self._root_volume(vm.id).id)
        self.assertEqual(self._vm_state(vm.id), "Running")
        self._assert_new_ontap_snaps(before, [snap], "volume", "ROOT volume snapshot")

    @attr(tags=[TAG], required_hardware=True)
    def test_11_data_volume_snapshot_create(self):
        """
        VS-03: snapshot the attached DATA volume.
        The snapshot is kept for step 14.
        Verifies: state BackedUp; VM stays Running; one new FlexVol snapshot.
        """
        vm = self._require_snapshot_vm()
        token = new_token("data-s1")
        self._write_marker(token, disks=("DATA",))
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(self.__class__.volume.id)
        self.assertEqual(self._vm_state(vm.id), "Running")
        new = self._assert_new_ontap_snaps(before, [snap], "volume", "DATA volume snapshot")
        self._keep_data_snapshot(snap, new, token)

    @attr(tags=[TAG], required_hardware=True)
    def test_12_volume_revert_running_vm_rejected(self):
        """
        VS-19: reverting a volume snapshot while the VM is Running fails.
        Verifies: error says the Instance is not shut down; VM stays Running;
        the FlexVol snapshot remains.
        """
        vm = self._require_snapshot_vm()
        before = self._ontap_snap_names()
        snap = self._take_volume_snapshot(self._root_volume(vm.id).id)
        new = self._assert_new_ontap_snaps(before, [snap], "volume", "ROOT volume snapshot")
        with self.assertRaises(Exception) as ctx:
            Volume.revertToSnapshot(self.apiClient, snap.id)
        self.assertIn("shutdown", str(ctx.exception).lower(),
                      "Unexpected error: %s" % ctx.exception)
        self.assertEqual(self._vm_state(vm.id), "Running")
        self._assert_ontap_snaps_present(new, "after rejected revert")

    @attr(tags=[TAG], required_hardware=True)
    def test_13_root_volume_revert(self):
        """
        VS-11: write A, snapshot ROOT, write B, stop, revert, start.
        Verifies: ROOT marker is A; the FlexVol snapshot survives the revert.
        """
        self._volume_revert_flow("ROOT")

    @attr(tags=[TAG], required_hardware=True)
    def test_14_data_volume_revert(self):
        """
        Take a second DATA snapshot, revert to the step 11 snapshot, then to
        this later one, and delete both while the VM is still running.
        Verifies:
          - After revert to the older snapshot, the DATA marker is the step 11
            token and the later snapshot is still listed
          - After revert to the later snapshot, the DATA marker is that token
          - Both snapshots and their FlexVol snapshots are gone; the VM stays
            Running and the later marker is unchanged
        """
        vm = self._require_snapshot_vm()
        older, token_older, ontap_older = self._adopt_kept_data_snapshot()
        token_latest = new_token("data-s2")
        self._write_marker(token_latest, disks=("DATA",))
        before = self._ontap_snap_names()
        latest = self._take_volume_snapshot(self.__class__.volume.id)
        ontap_latest = self._assert_new_ontap_snaps(
            before, [latest], "volume", "latest DATA snapshot")
        self._write_marker(new_token("data-after-both"), disks=("DATA",))

        self._stop_vm(vm.id)
        Volume.revertToSnapshot(self.apiClient, older.id)
        self._start_vm(vm.id)
        self._assert_marker(token_older, disk="DATA",
                            msg="after revert to the older snapshot")
        self.assertTrue(
            self._volume_snapshot_listed(latest.id),
            "The later volume snapshot should still exist")
        self._assert_ontap_snaps_present(
            ontap_older | ontap_latest, "after revert to the older snapshot")

        self._stop_vm(vm.id)
        Volume.revertToSnapshot(self.apiClient, latest.id)
        self._start_vm(vm.id)
        self._assert_marker(token_latest, disk="DATA",
                            msg="after revert to the latest snapshot")

        self._delete_volume_snapshot_while_running(
            vm, latest, ontap_latest, token_latest)
        self._delete_volume_snapshot_while_running(
            vm, older, ontap_older, token_latest)

    # ------------------------------------------------------------------
    # Steps 13-16 - VM snapshots
    # ------------------------------------------------------------------

    @attr(tags=[TAG], required_hardware=True)
    def test_15_vm_snapshot_create_running(self):
        """
        VMS-01: VM snapshot of the running VM (ROOT + DATA on one FlexVol).
        Writes before-s1, then snapshots. The snapshot is kept for step 17.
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
    def test_16_vm_snapshot_create_stopped(self):
        """
        VMS-03: VM snapshot of the stopped VM.
        Writes before-s2 while Running, then stops and snapshots.
        The snapshot is kept for step 17.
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
    def test_17_vm_snapshot_s1_running_s2_stopped_revert(self):
        """
        VMS-09 (NFS ROOT + NFS DATA on the same pool): revert to the running
        snapshot from step 15, then to the stopped snapshot from step 16.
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
    def test_18_vm_snapshot_duplicate_requests(self):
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
            results = run_concurrent(*pending)
            last_errors = []
            still_pending = []
            retryable = True
            for fn, (result, exc) in zip(pending, results):
                if exc is None and result is not None:
                    ok.append(result)
                    self._vm_snapshot_ids.append(result.id)
                    continue
                last_errors.append(exc)
                if exc is None or not is_rejected(exc):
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
    # Steps 17-21 - Second VM on the same pool: isolation and concurrency
    # ------------------------------------------------------------------

    @attr(tags=[TAG], required_hardware=True)
    def test_19_deploy_second_vm(self):
        """
        Deploy a second VM whose ROOT disk is on the same ONTAP pool.
        Verifies: VM Running; ROOT on the test pool; SSH works.
        """
        self._require_snapshot_vm()
        cmd = deployVirtualMachineAPI.deployVirtualMachineCmd()
        cmd.zoneid = self.zone.id
        cmd.templateid = self.__class__.template_id
        cmd.serviceofferingid = self.__class__.service_offering_id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        cmd.networkids = self.__class__.network_id
        vm2 = self.apiClient.deployVirtualMachine(cmd)
        self.__class__.vm2 = vm2
        self._poll_vm_state(vm2.id, "Running", timeout=900)
        root = self._root_volume(vm2.id)
        self.assertEqual(getattr(root, "storageid", None), self.__class__.pool.id,
                         "Second VM ROOT is not on the ONTAP test pool")
        host, port, _ = open_ssh_port(self.apiClient, vm2.id, self.__class__.network_id)
        self.__class__.vm2_ssh = (host, port)
        token = new_token("second-vm-ssh-access-test")
        self._write_marker(token, which="vm2")
        self._assert_marker(token, which="vm2", msg="second VM access")

    @attr(tags=[TAG], required_hardware=True)
    def test_20_volume_revert_leaves_other_vm_untouched(self):
        """
        VS-28: two VMs on one FlexVol; revert VM-A's ROOT to its snapshot.
        Verifies: VM-A is back at its snapshot; VM-B keeps data written after it.
        """
        vm = self._require_snapshot_vm()
        self._require_second_vm()
        a1 = new_token("vm-a-before-snapshot")
        a2 = new_token("vm-a-after-snapshot")
        b1 = new_token("vm-b-before-snapshot")
        b2 = new_token("vm-b-after-snapshot")
        self._write_marker(a1)
        self._write_marker(b1, which="vm2")
        snap = self._take_volume_snapshot(self._root_volume(vm.id).id)
        self._write_marker(a2)
        self._write_marker(b2, which="vm2")

        self._stop_vm(vm.id)
        Volume.revertToSnapshot(self.apiClient, snap.id)
        self._start_vm(vm.id)
        self._assert_marker(a1, msg="VM-A after revert")
        self._assert_marker(b2, which="vm2", msg="VM-B after VM-A's revert")

    @attr(tags=[TAG], required_hardware=True)
    def test_21_concurrent_vm_snapshots_two_vms(self):
        """
        VMS-54: VM snapshots on two VMs of the same NFS pool at the same time.
        Verifies: both Ready and owned by their VMs; two distinct new FlexVol
        snapshots.
        """
        vm = self._require_snapshot_vm()
        vm2 = self._require_second_vm()
        before = self._ontap_snap_names()
        results = run_concurrent_with_retry(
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
    def test_22_concurrent_volume_snapshot_and_revert(self):
        """
        Volume snapshot of VM-A's ROOT while VM-B's ROOT reverts, at the same time.
        A rejected snapshot or revert is retried on its own.
        Verifies: VM-A snapshot BackedUp with its own FlexVol snapshot; VM-B is
        back at its snapshot; VM-A data unchanged.
        """
        vm = self._require_snapshot_vm()
        vm2 = self._require_second_vm()
        a1 = new_token("vm-a-current-data")
        b1 = new_token("vm-b-before-snapshot")
        b2 = new_token("vm-b-after-snapshot")
        self._write_marker(a1)
        self._write_marker(b1, which="vm2")
        snap_b = self._take_volume_snapshot(self._root_volume(vm2.id).id)
        self._write_marker(b2, which="vm2")
        self._stop_vm(vm2.id)
        before = self._ontap_snap_names()
        root_a = self._root_volume(vm.id).id

        snap_a = snapshot_and_revert_with_retry(
            lambda: Snapshot.create(self.apiClient, root_a,
                                    account=self.account.name, domainid=self.domain.id),
            lambda: Volume.revertToSnapshot(self.apiClient, snap_b.id),
        )
        self._volume_snapshot_ids.append(snap_a.id)
        self.assertEqual(snap_a.state, "BackedUp")
        self._assert_new_ontap_snaps(before, [snap_a], "volume", "VM-A snapshot during VM-B revert")

        self._start_vm(vm2.id)
        self._assert_marker(b1, which="vm2", msg="VM-B after revert")
        self._assert_marker(a1, msg="VM-A during VM-B revert")

    @attr(tags=[TAG], required_hardware=True)
    def test_23_concurrent_vm_snapshot_and_revert(self):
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

        snap_a = snapshot_and_revert_with_retry(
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
    # Step 24 - Memory VM snapshot is accepted (fallback strategy) and cleaned up
    # ------------------------------------------------------------------

    @attr(tags=[TAG], required_hardware=True)
    def test_24_memory_vm_snapshot_accepted(self):
        """
        VMS behavior note: memory VM snapshots (DiskAndMemory) are not
        supported by the ONTAP strategy itself (ONTAP FlexVol snapshots are
        disk-only). Some environments can fall back to a default hypervisor-
        based VM snapshot strategy and allow snapshotmemory=true.

        This test asserts that a snapshotmemory=true request succeeds, and
        then cleans it up immediately so later steps are not blocked by the
        presence of instance snapshots.
        """
        # Guest SSH is not required for this behavior check.
        vm = self._require_snapshot_vm(ssh=False)

        snap = VmSnapshot.create(
            self.apiClient, vm.id, snapshotmemory="true",
            name="ontap_mem_%d" % random.randint(0, 999999))
        self.assertIsNotNone(snap, "createVMSnapshot returned None")
        self.assertIsNotNone(getattr(snap, "id", None), "VM snapshot has no id")
        self.assertEqual(
            self._vm_state(vm.id), "Running",
            "VM should remain Running after VM snapshot create"
        )

        # Always clean up: any instance snapshot blocks later attachVolume calls.
        delete_with_lock_retry(lambda: VmSnapshot.deleteVMSnapshot(self.apiClient, snap.id))

    # ------------------------------------------------------------------
    # Step 25 - VM snapshot spans two FlexVols: temporary CG two-phase flow
    # ------------------------------------------------------------------

    @attr(tags=[TAG], required_hardware=True)
    def test_25_vm_snapshot_spans_two_flexvols_uses_temporary_cg(self):
        """
        VMS edge case: a VM snapshot of a VM whose volumes are spread across
        two FlexVols of the same SVM must go through
        OntapVMSnapshotStrategy's temporary consistency-group two-phase flow
        (create CG, start+commit CG snapshot, delete CG) rather than the
        single-FlexVol direct path.

        Setup (inline, only exists to create this scenario): create a
        second ONTAP pool (its own FlexVol, same SVM) and hot-attach a data
        volume placed on it directly by pool id, so VM-A has volumes on two
        different FlexVols.

        Verifies:
          - Second pool reaches 'Up'; its FlexVol is online and distinct
            from the main pool's; the volume attaches to the VM
          - VM snapshot reaches 'Ready'; VM stays 'Running'
          - Exactly one new FlexVol snapshot appears on each pool (both
            named with the "_vm<id>" suffix)
          - The temporary consistency group ("cs-temp-cg-<id>") no longer
            exists on ONTAP once the call returns
        """
        # Guest SSH is optional for this test: marker checks are skipped when
        # SSH wasn't established by test_09.
        vm = self._require_snapshot_vm(ssh=False)
        pool1 = self.__class__.pool
        self.assertIsNotNone(pool1, "Pool absent — test_01 must pass first")

        pool2 = self._create_pool()
        self.__class__.multi_flexvol_pool = pool2
        self.assertEqual(pool2.state, "Up",
                         "Second pool state should be 'Up', got '%s'" % pool2.state)
        self.assertNotEqual(
            pool1.name, pool2.name,
            "Second pool must map to a different FlexVol than the main pool")

        ontap_vol = self.ontap.get_volume(pool2.name)
        self.assertIsNotNone(ontap_vol, "ONTAP FlexVol not created for second pool")
        self.assertEqual(ontap_vol.get("state"), "online",
                         "Second FlexVol should be 'online', got '%s'"
                         % ontap_vol.get("state"))

        vol2 = self._create_volume(pool2.id)
        self.__class__.multi_flexvol_volume = vol2
        self.assertIsNotNone(vol2, "createVolume returned None")

        cmd = attachVolumeAPI.attachVolumeCmd()
        cmd.id = vol2.id
        cmd.virtualmachineid = vm.id
        self.apiClient.attachVolume(cmd)

        attached_vmid = self._poll_volume_attached(vol2.id)
        self.assertEqual(
            attached_vmid, vm.id,
            "Second volume should be attached to VM %s, got virtualmachineid=%s"
            % (vm.id, attached_vmid))

        token_before = None
        if self.__class__.vm_ssh is not None:
            token_before = new_token("multi-flexvol-before")
            self._write_marker(token_before, disks=("ROOT", "DATA"))
        self.__class__.multi_flexvol_token_before = token_before

        before_p1 = self._ontap_snap_names()
        before_p2 = {s.get("name") for s in self.ontap.list_snapshots(pool2.name)}

        snap = self._take_vm_snapshot(vm.id)
        if snap.id in self._vm_snapshot_ids:
            self._vm_snapshot_ids.remove(snap.id)
        self.__class__.multi_flexvol_snap = snap

        db_id = tcu.get_db_id(self.dbConnection, "vm_snapshots", snap.id)
        cg_name = "%s%s" % (TEMP_CG_PREFIX, db_id)
        cg = self.ontap.get_consistency_group(cg_name, svm_name=self.svm_name)
        self.assertIsNone(
            cg, "Temporary consistency group '%s' should have been deleted "
            "after the VM snapshot completed, found: %s" % (cg_name, cg))

        after_p1 = self._ontap_snap_names()
        after_p2 = {s.get("name") for s in self.ontap.list_snapshots(pool2.name)}
        suffix = "_vm%s" % db_id
        new_p1 = {name for name in (after_p1 - before_p1) if name.endswith(suffix)}
        new_p2 = {name for name in (after_p2 - before_p2) if name.endswith(suffix)}
        self.assertEqual(
            len(new_p1), 1,
            "Expected exactly one new FlexVol snapshot on the main pool, "
            "found: %s" % sorted(after_p1 - before_p1))
        self.assertEqual(
            len(new_p2), 1,
            "Expected exactly one new FlexVol snapshot on the second pool, "
            "found: %s" % sorted(after_p2 - before_p2))

        self.__class__.multi_flexvol_snap_names_pool1 = new_p1
        self.__class__.multi_flexvol_snap_names_pool2 = new_p2
        self.assertEqual(self._vm_state(vm.id), "Running")

    # ------------------------------------------------------------------
    # Step 26 - Multi-FlexVol VM snapshot on a Stopped VM
    # ------------------------------------------------------------------

    @attr(tags=[TAG], required_hardware=True)
    def test_26_multi_flexvol_vm_snapshot_stopped_vm(self):
        """
        Multi-FlexVol VM snapshot on a Stopped VM.

        pool2 and vol2 were set up by test_25, so this step does NOT
        recreate them.  Writes marker_c, stops the VM, then takes snapshot_c
        via the same CG two-phase flow.

        Leaves pool2, vol2, snapshot_b (from 25), and snapshot_c in class
        state for test_27's chain revert.

        Verifies:
          - VM snapshot reaches 'Ready'; VM stays 'Stopped'
          - Exactly one new FlexVol snapshot on each pool
          - Temporary consistency group cleaned up after the call returns
        """
        vm = self._require_snapshot_vm(ssh=False)
        pool2 = self.__class__.multi_flexvol_pool
        self.assertIsNotNone(pool2, "Second pool absent — test_25 must pass first")
        self.assertIsNotNone(self.__class__.multi_flexvol_snap,
                             "snapshot_b absent — test_25 must pass first")

        # Write marker_c (new data to be captured in snapshot_c).
        token_e = None
        if self.__class__.vm_ssh is not None:
            token_e = new_token("multi-flexvol-stopped-snap-c")
            self._write_marker(token_e, disks=("ROOT", "DATA"))
        self.__class__.multi_flexvol_token_e = token_e

        # Stop the VM; the CG two-phase flow must still fire for a stopped VM.
        self._stop_vm(vm.id)
        self.assertEqual(self._vm_state(vm.id), "Stopped",
                         "VM should be Stopped before snapshot_c")

        before_p1 = self._ontap_snap_names()
        before_p2 = {s.get("name") for s in self.ontap.list_snapshots(pool2.name)}

        snap_e = self._take_vm_snapshot(vm.id)
        if snap_e.id in self._vm_snapshot_ids:
            self._vm_snapshot_ids.remove(snap_e.id)
        self.__class__.multi_flexvol_snap_e = snap_e

        self.assertEqual(self._vm_state(vm.id), "Stopped",
                         "VM should remain Stopped after snapshot_c")

        db_id = tcu.get_db_id(self.dbConnection, "vm_snapshots", snap_e.id)
        cg_name = "%s%s" % (TEMP_CG_PREFIX, db_id)
        cg = self.ontap.get_consistency_group(cg_name, svm_name=self.svm_name)
        self.assertIsNone(
            cg, "Temporary CG '%s' should be deleted after snapshot_c; found: %s"
            % (cg_name, cg))

        after_p1 = self._ontap_snap_names()
        after_p2 = {s.get("name") for s in self.ontap.list_snapshots(pool2.name)}
        suffix = "_vm%s" % db_id
        new_p1 = {name for name in (after_p1 - before_p1) if name.endswith(suffix)}
        new_p2 = {name for name in (after_p2 - before_p2) if name.endswith(suffix)}
        self.assertEqual(len(new_p1), 1,
                         "Expected one new ONTAP snap on main pool for snapshot_c; "
                         "found: %s" % sorted(after_p1 - before_p1))
        self.assertEqual(len(new_p2), 1,
                         "Expected one new ONTAP snap on pool2 for snapshot_c; "
                         "found: %s" % sorted(after_p2 - before_p2))

        self.__class__.multi_flexvol_snap_names_pool1_e = new_p1
        self.__class__.multi_flexvol_snap_names_pool2_e = new_p2

        # Restart so test_27 can write a marker before the chain revert.
        self._start_vm(vm.id)

    # ------------------------------------------------------------------
    # Step 27 - Chain revert: snapshot_c (newer) → snapshot_b (older)
    # ------------------------------------------------------------------

    @attr(tags=[TAG], required_hardware=True)
    def test_27_multi_flexvol_vm_snapshot_chain_revert(self):
        """
        Chain revert across two multi-FlexVol VM snapshots.

        snapshot_b (test_25, running-VM, older) and snapshot_c (test_26,
        stopped-VM, newer) must both be present.  Writes marker_d to advance
        past both snapshots, then reverts newest→oldest and verifies the data
        marker is correctly restored at each point on ROOT and DATA.

        Chain:
          snapshot_b — running-VM snapshot taken in test_25 (older)
          snapshot_c — stopped-VM snapshot taken in test_26 (newer)

        Verifies:
          - After revert to snapshot_c (newer): data matches marker_c on ROOT + DATA
          - After revert to snapshot_b (older): data matches marker_b on ROOT + DATA
          - ONTAP snaps for both snapshots are still present on both pools
            after each revert
        """
        vm = self._require_snapshot_vm(ssh=False)
        snap_b = self.__class__.multi_flexvol_snap
        self.assertIsNotNone(snap_b, "snapshot_b absent — test_25 must pass first")
        snap_e = self.__class__.multi_flexvol_snap_e
        self.assertIsNotNone(snap_e, "snapshot_c absent — test_26 must pass first")
        pool2 = self.__class__.multi_flexvol_pool
        self.assertIsNotNone(pool2, "Second pool absent — test_25 must pass first")

        names_b_p1 = set(self.__class__.multi_flexvol_snap_names_pool1 or [])
        names_b_p2 = set(self.__class__.multi_flexvol_snap_names_pool2 or [])
        names_e_p1 = set(self.__class__.multi_flexvol_snap_names_pool1_e or [])
        names_e_p2 = set(self.__class__.multi_flexvol_snap_names_pool2_e or [])
        token_b = self.__class__.multi_flexvol_token_before
        token_e = self.__class__.multi_flexvol_token_e

        # Write marker_d (new data ahead of both snapshots).
        if self.__class__.vm_ssh is not None:
            token_d = new_token("multi-flexvol-chain-after-snap-c")
            self._write_marker(token_d, disks=("ROOT", "DATA"))

        # --- Revert to snapshot_c (latest, stopped-VM snapshot) ---
        self._stop_vm(vm.id)
        VmSnapshot.revertToSnapshot(self.apiClient, snap_e.id)
        self._start_vm(vm.id)
        if self.__class__.vm_ssh is not None and token_e:
            self._assert_marker(token_e, disk="ROOT",
                                msg="after revert to snapshot_c (stopped-VM, newer)")
            self._assert_marker(token_e, disk="DATA",
                                msg="after revert to snapshot_c (stopped-VM, newer)")
        self._assert_ontap_snaps_present(names_e_p1,
                                         "main pool after revert to snapshot_c")
        present_p2 = {s.get("name") for s in self.ontap.list_snapshots(pool2.name)}
        self.assertFalse(
            names_e_p2 - present_p2,
            "Pool2 ONTAP snaps for snapshot_c missing after revert: %s"
            % sorted(names_e_p2 - present_p2))

        # --- Revert to snapshot_b (older, running-VM snapshot) ---
        self._stop_vm(vm.id)
        VmSnapshot.revertToSnapshot(self.apiClient, snap_b.id)
        self._start_vm(vm.id)
        if self.__class__.vm_ssh is not None and token_b:
            self._assert_marker(token_b, disk="ROOT",
                                msg="after revert to snapshot_b (running-VM, older)")
            self._assert_marker(token_b, disk="DATA",
                                msg="after revert to snapshot_b (running-VM, older)")
        self._assert_ontap_snaps_present(names_b_p1,
                                         "main pool after revert to snapshot_b")
        present_p2 = {s.get("name") for s in self.ontap.list_snapshots(pool2.name)}
        self.assertFalse(
            names_b_p2 - present_p2,
            "Pool2 ONTAP snaps for snapshot_b missing after revert: %s"
            % sorted(names_b_p2 - present_p2))

    # ------------------------------------------------------------------
    # Step 28 - Delete multi-FlexVol snapshot chain, verify ONTAP cleanup
    # ------------------------------------------------------------------

    @attr(tags=[TAG], required_hardware=True)
    def test_28_multi_flexvol_vm_snapshot_chain_delete(self):
        """
        Delete both multi-FlexVol VM snapshots (snapshot_c and snapshot_b)
        and verify that the per-FlexVol ONTAP snapshots are removed from
        both pools after each deletion.

        Depends on test_25 (snapshot_b) and test_26 (snapshot_c).

        Verifies:
          - Deleting snapshot_c removes its ONTAP snaps from both pools
          - Deleting snapshot_b removes its ONTAP snaps from both pools
        """
        vm = self._require_snapshot_vm(ssh=False)
        snap_b = self.__class__.multi_flexvol_snap
        self.assertIsNotNone(snap_b, "snapshot_b absent — test_25 must pass first")
        snap_e = self.__class__.multi_flexvol_snap_e
        self.assertIsNotNone(snap_e, "snapshot_c absent — test_26 must pass first")
        pool2 = self.__class__.multi_flexvol_pool
        self.assertIsNotNone(pool2, "Second pool absent — test_25 must pass first")

        names_b_p1 = set(self.__class__.multi_flexvol_snap_names_pool1 or [])
        names_b_p2 = set(self.__class__.multi_flexvol_snap_names_pool2 or [])
        names_e_p1 = set(self.__class__.multi_flexvol_snap_names_pool1_e or [])
        names_e_p2 = set(self.__class__.multi_flexvol_snap_names_pool2_e or [])

        # --- Delete snapshot_c, verify gone on BOTH pools ---
        delete_with_lock_retry(
            lambda: VmSnapshot.deleteVMSnapshot(self.apiClient, snap_e.id))
        self.__class__.multi_flexvol_snap_e = None
        self._wait_until_gone(
            lambda: any(s.id == snap_e.id for s in self._vm_snapshots_of(vm.id)),
            "snapshot_c still listed after delete")
        self._wait_ontap_snaps_gone(names_e_p1)
        deadline_e = time.time() + 180
        while time.time() < deadline_e:
            present = {s.get("name") for s in self.ontap.list_snapshots(pool2.name)}
            if not (names_e_p2 & present):
                break
            time.sleep(5)
        self.assertFalse(
            names_e_p2 & {s.get("name") for s in self.ontap.list_snapshots(pool2.name)},
            "Pool2 ONTAP snaps for snapshot_c still present after delete: %s"
            % sorted(names_e_p2))

        # --- Delete snapshot_b, verify gone on BOTH pools ---
        delete_with_lock_retry(
            lambda: VmSnapshot.deleteVMSnapshot(self.apiClient, snap_b.id))
        self.__class__.multi_flexvol_snap = None
        self._wait_until_gone(
            lambda: any(s.id == snap_b.id for s in self._vm_snapshots_of(vm.id)),
            "snapshot_b still listed after delete")
        self._wait_ontap_snaps_gone(names_b_p1)
        deadline_b = time.time() + 180
        while time.time() < deadline_b:
            present = {s.get("name") for s in self.ontap.list_snapshots(pool2.name)}
            if not (names_b_p2 & present):
                break
            time.sleep(5)
        self.assertFalse(
            names_b_p2 & {s.get("name") for s in self.ontap.list_snapshots(pool2.name)},
            "Pool2 ONTAP snaps for snapshot_b still present after delete: %s"
            % sorted(names_b_p2))

    # ------------------------------------------------------------------
    # Step 29 - Detach ONTAP data volume from the VM
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_29_detach_volume_from_vm(self):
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
    # Step 30 - Grow detached data volume
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_30_grow_detached_volume(self):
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
    # Step 31 - Destroy the second VM while it still has a VM snapshot
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_31_destroy_vm_with_vm_snapshot(self):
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
    # Step 32 - Destroy VM, delete volume, delete pool
    # ------------------------------------------------------------------

    @attr(tags=["vm_volume_workflow"], required_hardware=True)
    def test_32_destroy_vm_and_cleanup(self):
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
        self.assertIsNotNone(self.__class__.pool,
                             "Pool absent — test_01 must pass first")

        self._destroy_second_vm()
        vm = self.__class__.vm
        vol = self.__class__.volume
        pool = self.__class__.pool
        pool_name = pool.name

        # Stop VM if still running
        if vm is not None:
            vms = self.apiClient.listVirtualMachines(_list_vms_cmd(vm.id))
            current_state = vms[0].state.lower() if vms else "unknown"
            if current_state not in ("stopped", "destroyed",
                                     "expunging", "error"):
                stop_cmd = stopVirtualMachineAPI.stopVirtualMachineCmd()
                stop_cmd.id = vm.id
                self.apiClient.stopVirtualMachine(stop_cmd)
                self._poll_vm_state(vm.id, "Stopped", timeout=300)

            dest_cmd = destroyVirtualMachineAPI.destroyVirtualMachineCmd()
            dest_cmd.id = vm.id
            dest_cmd.expunge = True
            self.apiClient.destroyVirtualMachine(dest_cmd)
            self.__class__.vm = None

            spool = self._assert_single_ready_spool_ref(
                self.__class__.pool_db_id)
            self._assert_cache_on_ontap(pool, spool)

        # Delete the ONTAP data volume
        if vol is not None:
            vol_id = vol.id
            cmd = deleteVolumeAPI.deleteVolumeCmd()
            cmd.id = vol_id
            self.apiClient.deleteVolume(cmd)
            self.__class__.volume = None

            # ONTAP: NFS3 volume data file must be removed from the FlexVol
            # after deleteVolume (CloudStack/libvirt deletes the file from the
            # NFS mount as part of the destroy workflow).
            files = self.ontap.list_files_in_volume(pool_name)
            vol_file = next((f for f in files if vol_id in f), None)
            self.assertIsNone(
                vol_file,
                "Volume data file for '%s' should be gone from FlexVol '%s' "
                "after deleteVolume; files still present: %s"
                % (vol_id, pool_name, files)
            )

        # Enter maintenance then delete the pool
        maint_cmd = enableStorageMaintenance.enableStorageMaintenanceCmd()
        maint_cmd.id = pool.id
        self.apiClient.enableStorageMaintenance(maint_cmd)
        self._poll_pool_state(pool.id, "Maintenance", timeout=120)

        # forced=True: the template cache (template_spool_ref) is still on
        # the pool — it is only reclaimed by storage GC or pool deletion.
        self._delete_pool(pool.id, forced=True)
        self.__class__.pool = None

        # CloudStack: pool must be gone
        try:
            remaining = list_storage_pools(self.apiClient, id=pool.id)
        except Exception:
            remaining = None
        self.assertFalse(remaining,
                         "Pool still listed in CloudStack after deletion")

        # ONTAP: FlexVol must be deleted
        ontap_vol = self.ontap.get_volume(pool_name)
        self.assertIsNone(
            ontap_vol,
            "ONTAP FlexVol '%s' still exists after pool deletion" % pool_name
        )

        # ONTAP: Export policy must be removed
        ep_name = "cs-%s-%s" % (self.svm_name, pool_name)
        ep = self.ontap.get_export_policy(ep_name)
        self.assertIsNone(
            ep,
            "ONTAP export policy '%s' still exists after pool deletion"
            % ep_name
        )


# ---------------------------------------------------------------------------
# Module-level helpers (used in tearDownClass and test helpers)
# ---------------------------------------------------------------------------

def _list_vms_cmd(vm_id):
    cmd = listVirtualMachinesAPI.listVirtualMachinesCmd()
    cmd.id = vm_id
    return cmd


def _list_vols_cmd(vol_id):
    cmd = listVolumesAPI.listVolumesCmd()
    cmd.id = vol_id
    return cmd


def _wait_for_vm_state(api_client, vm_id, target_state, timeout=120,
                       interval=5):
    """Blocking wait for a VM to reach target_state (used in tearDownClass)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        vms = api_client.listVirtualMachines(_list_vms_cmd(vm_id))
        if vms and vms[0].state.lower() == target_state.lower():
            return
        time.sleep(interval)
