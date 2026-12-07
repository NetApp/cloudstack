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
ASUP telemetry for the NetApp ONTAP plugin.

Nightly suite. It is not part of the iSCSI or NFS3 presubmit batches.
Run it on its own:

  bash test/integration/plugins/ontap/run_tests.sh asup

The tests are sequential. test_04 builds every pool, volume, snapshot, and
VM, restarts the management server once, and sets ontap.autosupport.interval
to 4. That value is the minimum allowed interval, and the push still runs
immediately because the in-memory last-push time is epoch after the restart.
Tests 05-18 read that one EMS cycle. They do not wait four hours and they
do not start the management server again. test_19 edits a different
configuration key and checks that this does not publish another heartbeat.

One push has one layout per pool, so the "ROOT and DATA on the same pool"
VM and the "DATA on a second pool" VM are two different VMs.

Workflow:
  01  listConfigurations exposes the ASUP interval and its allowed range
  02  Reject values outside 0 and 4-168; the stored value stays
  03  Interval 0 books no push, so a new pool produces no EMS event
  04  Build the fixtures, restart management once, and push immediately
  05  An empty Up NFS3 pool reports zero disks, snapshots, and span
  06  An empty Up iSCSI pool reports protocol ISCSI and zero counts
  07  One Ready data volume sets the data count and the CloudStack size
  08  ROOT and DATA on the same pool are both counted and their sizes add
  09  A volume that has left the counted states does not add to the totals
  10  A deleted snapshot is omitted and the snapshot that remains counts
  11  The VM snapshot is counted on the pool that holds that VM's ROOT disk
  12  ROOT on one pool and Ready DATA on another sets the span flag
  13  poolStatus follows Disabled and Maintenance
  14  Pools on the same storage IP share one heartbeat and each get a pool message
  15  The heartbeat carries the cluster identity and the EMS envelope
  16  The template-cache file is on the FlexVol and rootDiskCount stays 1
  17  168 is stored, and a second heartbeat is not published within a minute
  18  A VM snapshot deleted before the restart is not counted
  19  Editing a key other than the ASUP interval does not publish a heartbeat
"""

import base64
import json
import logging
import random
import re
import time
import unittest

from nose.plugins.attrib import attr

from marvin.cloudstackAPI import (
    createStoragePool as createStoragePoolAPI,
    deleteVMSnapshot as deleteVMSnapshotAPI,
    deleteVolume as deleteVolumeAPI,
    deployVirtualMachine as deployVirtualMachineAPI,
    listConfigurations as listConfigurationsAPI,
    listManagementServers as listManagementServersAPI,
    updateConfiguration as updateConfigurationAPI,
    updateStoragePool as updateStoragePoolAPI,
)
from marvin.cloudstackException import CloudstackAPIException
from marvin.lib.base import (
    ServiceOffering,
    Snapshot,
    StoragePool,
    VirtualMachine,
    VmSnapshot,
)
from marvin.lib.common import list_storage_pools
from marvin.sshClient import SshClient

from helpers import template_cache_util as tcu
from helpers.snapshot_helper import create_with_retry, delete_with_lock_retry
from helpers.template_cache_base import (
    find_ready_kvm_template,
    tagged_compute_offering_data,
)
from zone_setup.test_setup_zone import _wait_for_hosts_up
from ontap_test_base import OntapRestClient, OntapTestBase, get_datacenter_config

logger = logging.getLogger("TestOntapAsupTelemetry")

ASUP_INTERVAL_KEY = "ontap.autosupport.interval"
HEARTBEAT_MESSAGE = "CloudStack connected to Unified ONTAP cluster"
POOL_MESSAGE = "CloudStack storage pool backed by Unified ONTAP volume"
EVENT_SOURCE = "CloudStack ONTAP plugin"
# Volume states that OntapAsupManager counts. Destroyed and removed rows are not.
COUNTED_VOLUME_STATES = {
    "Ready",
    "Snapshotting",
    "RevertSnapshotting",
    "Attaching",
    "Restoring",
    "Expunging",
    "Destroying",
}
# deleteStoragePool(forced=true) accepts these and expunges the rows itself.
POOL_DELETE_VOLUME_STATES = {
    "destroy",
    "destroyed",
    "expunging",
    "expunged",
}
ONTAP_MIN_VOLUME_SIZE = 1677721600
VM_POOL_CAPACITY_BYTES = 50 * 1024 * 1024 * 1024
EMS_POLL_SECONDS = 300
QUIET_POLL_SECONDS = 60
# Edited by test_19. Not the ASUP interval, so the subscriber must ignore it.
UNRELATED_CONFIG_KEY = "expunge.delay"
SMALL_POOL_BYTES = 8 * 1024 * 1024 * 1024
# Values StorageStrategy.classifyNodePlatformType and rollupPlatformType emit.
ONTAP_PLATFORM_TYPES = ("fas", "capacity", "performance", "composite")


class TestOntapAsupTelemetry(OntapTestBase):

    _vol_name_prefix = "OntapAsup"
    _vm_network_name_prefix = "ontap-asup-net"

    @classmethod
    def setUpClass(cls):
        super(TestOntapAsupTelemetry, cls).setUpClass()
        testclient = super(TestOntapAsupTelemetry, cls).getClsTestClient()
        cls.apiClient = testclient.getApiClient()
        cls.dbConnection = testclient.getDbConnection()
        config = get_datacenter_config(testclient, cls)
        cls._marvin_config = config

        ontap_cfg = config.get("ontap", {})
        pool_cfg = config.get("storagePool", {})
        protocols = pool_cfg.get("protocols", {})
        if not protocols.get("nfs3", {}).get("enabled", True):
            raise unittest.SkipTest("NFS3 is disabled in ontap.cfg")
        if not protocols.get("iscsi", {}).get("enabled", True):
            raise unittest.SkipTest("iSCSI is disabled in ontap.cfg")

        cls.storage_ip = ontap_cfg.get("storageIP", "")
        cls.svm_name = ontap_cfg.get("svmName", "")
        cls.ontap_username = ontap_cfg.get("username", "")
        cls.ontap_password = ontap_cfg.get("password", "")
        cls.provider = pool_cfg.get("storagePoolProvider", "NetApp ONTAP")
        cls.scope = pool_cfg.get("storagePoolScope", "CLUSTER")
        capacity = pool_cfg.get("capacitybytes", None)
        # A 2 GiB data volume does not fit in the ONTAP minimum FlexVol.
        cls.small_capacity = max(
            int(capacity) if capacity is not None else ONTAP_MIN_VOLUME_SIZE * 2,
            SMALL_POOL_BYTES)
        cls.vm_capacity = max(cls.small_capacity, VM_POOL_CAPACITY_BYTES)
        cls.ontap = OntapRestClient(
            cls.storage_ip, cls.ontap_username, cls.ontap_password)
        cls.encoded_password = base64.b64encode(
            cls.ontap_password.encode()).decode()

        account = {
            "email": "ontap-asup@test.com",
            "firstname": "ONTAP",
            "lastname": "ASUP",
            "username": "ontap_asup_%d" % random.randint(0, 9999),
            "password": "password",
        }
        cls._setup_cloudstack_resources(config, account)
        cls._discover_vm_deploy_resources()
        template = find_ready_kvm_template(cls.apiClient, cls.zone.id)
        if template is not None:
            cls.template_id = template.id
            cls.template_db_id = tcu.get_db_id(
                cls.dbConnection, "vm_template", cls.template_id)
        else:
            cls.template_id = None
            cls.template_db_id = None

        suffix = random.randint(0, 99999)
        cls.same_pool_tag = "asup-same-%d" % suffix
        cls.span_pool_tag = "asup-span-%d" % suffix
        cls.plain_tag = "asup-plain-%d" % suffix
        cls.same_offering = ServiceOffering.create(
            cls.apiClient,
            tagged_compute_offering_data(cls.same_pool_tag, "OntapAsupSame"),
        )
        cls.span_offering = ServiceOffering.create(
            cls.apiClient,
            tagged_compute_offering_data(cls.span_pool_tag, "OntapAsupSpan"),
        )
        cls._cleanup.append(cls.same_offering)
        cls._cleanup.append(cls.span_offering)

        cls.created_pools = []
        cls.volume_snapshot_ids = []
        cls.vm_snapshot_ids = []
        cls.vm_same = None
        cls.vm_span = None
        cls.events = []
        cls._original_interval = None
        cls._interval_ready = False
        cls._original_interval = cls._configuration_value()
        cls._update_interval("0")
        cls._interval_ready = True

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "_interval_ready", False):
            try:
                cls._update_interval(cls._original_interval)
            except Exception as exc:
                logger.warning(
                    "tearDownClass: could not restore %s to %s: %s",
                    ASUP_INTERVAL_KEY, cls._original_interval, exc)
        api = getattr(cls, "apiClient", None)
        if api is not None:
            for snap_id in list(getattr(cls, "vm_snapshot_ids", []) or []):
                try:
                    delete_with_lock_retry(
                        lambda snap_id=snap_id: VmSnapshot.deleteVMSnapshot(
                            api, snap_id))
                except Exception as exc:
                    logger.warning(
                        "tearDownClass: could not delete VM snapshot %s: %s",
                        snap_id, exc)
            for snap_id in list(getattr(cls, "volume_snapshot_ids", []) or []):
                try:
                    listed = Snapshot.list(api, id=snap_id, listall=True) or []
                    if (not listed or str(
                            getattr(listed[0], "state", "")).lower()
                            in ("destroyed", "error")):
                        continue
                    delete_with_lock_retry(
                        lambda snap_id=snap_id: Snapshot(
                            {"id": snap_id}).delete(api))
                except Exception as exc:
                    if "already destroyed" in str(exc).lower():
                        continue
                    logger.warning(
                        "tearDownClass: could not delete snapshot %s: %s",
                        snap_id, exc)
            for vm in (getattr(cls, "vm_same", None),
                       getattr(cls, "vm_span", None)):
                if vm is None:
                    continue
                cls.vm = vm
                cls._destroy_vm_if_present()
            cls.vm = None
            for pool in list(getattr(cls, "created_pools", []) or []):
                cls._delete_pool_best_effort(pool)
        cls.pool = None
        cls.pool2 = None
        try:
            cls._delete_created_network()
        except Exception as exc:
            logger.warning("tearDownClass: could not delete network: %s", exc)
        super(TestOntapAsupTelemetry, cls).tearDownClass()

    # ------------------------------------------------------------------
    # Configuration and EMS helpers
    # ------------------------------------------------------------------

    @classmethod
    def _configuration_value(cls):
        return str(cls._configuration_row().value)

    @classmethod
    def _configuration_row(cls):
        cmd = listConfigurationsAPI.listConfigurationsCmd()
        cmd.name = ASUP_INTERVAL_KEY
        rows = cls.apiClient.listConfigurations(cmd) or []
        if not rows:
            raise AssertionError(
                "listConfigurations did not return %s" % ASUP_INTERVAL_KEY)
        return rows[0]

    @classmethod
    def _update_interval(cls, value):
        cmd = updateConfigurationAPI.updateConfigurationCmd()
        cmd.name = ASUP_INTERVAL_KEY
        cmd.value = str(value)
        cls.apiClient.updateConfiguration(cmd)

    def _reject_interval(self, value):
        before = self._configuration_value()
        try:
            self._update_interval(value)
        except CloudstackAPIException as exc:
            error_text = str(exc)
            # A non-integer is rejected by CloudStack's config type check
            # before the plugin validator, so that error names Integer
            # rather than the config key.
            integer_rejection = (
                "must be an integer" in error_text
                or ("not a valid" in error_text and "Integer" in error_text)
            )
            range_rejection = (
                ASUP_INTERVAL_KEY in error_text and "to disable" in error_text
            )
            self.assertTrue(
                integer_rejection or range_rejection,
                "rejection for %r did not describe the allowed range: %s"
                % (value, error_text))
        else:
            self.fail("updateConfiguration accepted interval %r" % value)
        self.assertEqual(
            self._configuration_value(), before,
            "interval changed after rejected value %r" % value)

    def _create_pool(self, protocol, name, tags, capacity):
        cmd = createStoragePoolAPI.createStoragePoolCmd()
        cmd.name = name
        if protocol == "NFS3":
            cmd.url = "nfs://%s/ontap" % self.storage_ip
        else:
            cmd.url = "iscsi://%s/ontap" % self.storage_ip
        cmd.zoneid = self.zone.id
        cmd.clusterid = self.cluster.id
        cmd.podid = self.cluster.podid
        cmd.scope = self.scope
        cmd.provider = self.provider
        cmd.tags = tags
        cmd.capacitybytes = capacity
        cmd.hypervisor = "KVM"
        cmd.managed = True
        details = {
            "username": self.ontap_username,
            "password": self.encoded_password,
            "svmName": self.svm_name,
            "protocol": protocol,
            "storageIP": self.storage_ip,
        }
        count = 1
        for key, value in details.items():
            setattr(cmd, "details[{}].{}".format(count, key), value)
            count += 1
        response = self.apiClient.createStoragePool(cmd)
        pool = StoragePool(response.__dict__)
        self.__class__.created_pools.append(pool)
        self._poll_pool_state(pool.id, "Up")
        flexvol = self.ontap.get_volume(pool.name)
        self.assertIsNotNone(
            flexvol, "FlexVol %s was not created with the pool" % pool.name)
        pool.ontap_uuid = flexvol.get("uuid")
        pool.protocol = protocol
        logger.info("Created %s pool %s", protocol, pool.name)
        return pool

    def _wait_until_uncounted(self, volume_id):
        deadline = time.time() + 180
        last = "listed"
        while time.time() < deadline:
            current = self._get_cs_volume(volume_id)
            if current is None:
                return
            last = current.state
            if last not in COUNTED_VOLUME_STATES:
                return
            time.sleep(5)
        self.fail(
            "Volume %s is still in counted state %s" % (volume_id, last))

    def _wait_volume_ready(self, volume, timeout=300):
        """createVolume can return before the copy is Ready."""
        deadline = time.time() + timeout
        last = getattr(volume, "state", None)
        while time.time() < deadline:
            listed = self._get_cs_volume(volume.id)
            if listed is not None:
                last = getattr(listed, "state", None)
                if str(last).lower() == "ready":
                    return listed
                if str(last).lower() in (
                        "error", "destroy", "destroyed", "expunging", "expunged"):
                    break
            time.sleep(5)
        self.fail(
            "Volume %s did not become Ready (last=%s)" % (volume.id, last))

    def _deploy(self, offering_id):
        if self.__class__.template_id is None:
            self.fail(
                "No ready user KVM template in zone %s" % self.zone.name)
        cmd = deployVirtualMachineAPI.deployVirtualMachineCmd()
        cmd.zoneid = self.zone.id
        cmd.templateid = self.__class__.template_id
        cmd.serviceofferingid = offering_id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        if self.__class__.network_id:
            cmd.networkids = self.__class__.network_id
        vm = self._deploy_vm(cmd)
        self._poll_vm_state(vm.id, "Running", timeout=900)
        return vm

    def _attach(self, volume, vm):
        VirtualMachine({"id": vm.id, "nic": []}, {}).attach_volume(
            self.apiClient, volume)
        attached = self._poll_volume_attached(volume.id)
        self.assertEqual(attached, vm.id)

    def _take_volume_snapshot(self, volume_id):
        snap = create_with_retry(
            lambda: Snapshot.create(
                self.apiClient, volume_id,
                account=self.account.name, domainid=self.domain.id))
        self.__class__.volume_snapshot_ids.append(snap.id)
        # createSnapshot can return before the primary copy is BackedUp.
        deadline = time.time() + 600
        state = snap.state
        while time.time() < deadline:
            snaps = Snapshot.list(
                self.apiClient, id=snap.id, listall=True) or []
            if snaps:
                state = snaps[0].state
                if state == "BackedUp":
                    return snaps[0]
                if state in ("Error", "Destroyed"):
                    self.fail("Snapshot %s entered %s" % (snap.id, state))
            time.sleep(5)
        self.fail("Snapshot %s did not reach BackedUp (last=%s)" % (snap.id, state))

    def _delete_volume_snapshot(self, snap_id):
        delete_with_lock_retry(
            lambda: Snapshot({"id": snap_id}).delete(self.apiClient))
        deadline = time.time() + 180
        while time.time() < deadline:
            snaps = Snapshot.list(
                self.apiClient, id=snap_id, listall=True) or []
            if not snaps or snaps[0].state != "BackedUp":
                tracked = self.__class__.volume_snapshot_ids
                if snap_id in tracked:
                    tracked.remove(snap_id)
                return
            time.sleep(5)
        self.fail("Snapshot %s was still BackedUp after delete" % snap_id)

    def _take_vm_snapshot(self, vm_id):
        snap = create_with_retry(
            lambda: VmSnapshot.create(
                self.apiClient, vm_id, snapshotmemory="false",
                name="asup_%d" % random.randint(0, 999999)))
        self.__class__.vm_snapshot_ids.append(snap.id)
        if str(getattr(snap, "state", "")).lower() == "ready":
            return snap
        deadline = time.time() + 900
        state = getattr(snap, "state", None)
        while time.time() < deadline:
            snaps = VmSnapshot.list(
                self.apiClient, vmsnapshotid=snap.id, listall=True) or []
            if snaps:
                state = snaps[0].state
                if str(state).lower() == "ready":
                    return snaps[0]
                if str(state).lower() in ("error", "expunging"):
                    self.fail("VM snapshot %s entered %s" % (snap.id, state))
            time.sleep(5)
        self.fail("VM snapshot %s did not reach Ready (last=%s)" % (snap.id, state))

    def _disable_pool(self, pool):
        cmd = updateStoragePoolAPI.updateStoragePoolCmd()
        cmd.id = pool.id
        cmd.enabled = False
        self.apiClient.updateStoragePool(cmd)
        self._poll_pool_state(pool.id, "Disabled")

    def _delete_vm_snapshot_nowait(self, snap_id):
        """Queue the delete and return while the snapshot is still Expunging."""
        cmd = deleteVMSnapshotAPI.deleteVMSnapshotCmd()
        cmd.vmsnapshotid = snap_id
        cmd.isAsync = "false"
        self.apiClient.deleteVMSnapshot(cmd)

    def _configuration_by_name(self, name):
        cmd = listConfigurationsAPI.listConfigurationsCmd()
        cmd.name = name
        rows = self.apiClient.listConfigurations(cmd) or []
        if not rows:
            self.fail("listConfigurations did not return %s" % name)
        return rows[0]

    def _update_configuration(self, name, value):
        cmd = updateConfigurationAPI.updateConfigurationCmd()
        cmd.name = name
        cmd.value = str(value)
        self.apiClient.updateConfiguration(cmd)

    def _assert_no_new_heartbeat(self, before, reason):
        deadline = time.time() + QUIET_POLL_SECONDS
        while time.time() < deadline:
            fresh = []
            for row in self._ems_records():
                if self._event_key(row) in before:
                    continue
                payload = self._parse_description(self._record_text(row))
                if payload.get("message") == HEARTBEAT_MESSAGE:
                    fresh.append(row)
            self.assertFalse(fresh, reason)
            time.sleep(5)

    def _build_fixtures(self):
        """Create every object the single ASUP push will describe."""
        cls = self.__class__
        cls.nfs_empty = self._create_pool(
            "NFS3", "OntapAsupNfsEmpty_%d" % random.randint(0, 99999),
            cls.plain_tag, cls.small_capacity)
        cls.iscsi_empty = self._create_pool(
            "ISCSI", "OntapAsupIscsiEmpty_%d" % random.randint(0, 99999),
            cls.plain_tag, cls.small_capacity)

        cls.nfs_data = self._create_pool(
            "NFS3", "OntapAsupNfsData_%d" % random.randint(0, 99999),
            cls.plain_tag, cls.small_capacity)
        cls.nfs_data_volume = self._wait_volume_ready(
            self._create_volume(cls.nfs_data.id))

        cls.nfs_deleted = self._create_pool(
            "NFS3", "OntapAsupNfsDeleted_%d" % random.randint(0, 99999),
            cls.plain_tag, cls.small_capacity)
        deleted = self._wait_volume_ready(
            self._create_volume(cls.nfs_deleted.id))
        delete_cmd = deleteVolumeAPI.deleteVolumeCmd()
        delete_cmd.id = deleted.id
        self.apiClient.deleteVolume(delete_cmd)
        self._wait_until_uncounted(deleted.id)

        cls.nfs_snap = self._create_pool(
            "NFS3", "OntapAsupNfsSnap_%d" % random.randint(0, 99999),
            cls.plain_tag, cls.small_capacity)
        cls.nfs_snap_volume = self._wait_volume_ready(
            self._create_volume(cls.nfs_snap.id))
        self._take_volume_snapshot(cls.nfs_snap_volume.id)
        removed = self._take_volume_snapshot(cls.nfs_snap_volume.id)
        self._delete_volume_snapshot(removed.id)

        cls.nfs_same = self._create_pool(
            "NFS3", "OntapAsupNfsSame_%d" % random.randint(0, 99999),
            cls.same_pool_tag, cls.vm_capacity)
        cls.vm_same = self._deploy(cls.same_offering.id)
        self._assert_root_on_pool(cls.vm_same.id, cls.nfs_same)
        cls.same_root = self._root_volume_for_vm(cls.vm_same.id)
        cls.same_data = self._wait_volume_ready(
            self._create_volume(cls.nfs_same.id))
        self._attach(cls.same_data, cls.vm_same)
        self._take_vm_snapshot(cls.vm_same.id)
        cls.PROTOCOL = "NFS3"
        pool_db_id = tcu.get_db_id(
            self.dbConnection, "storage_pool", cls.nfs_same.id)
        cls.same_pool_db_id = pool_db_id
        cls.same_spool = self._wait_for_ready_spool_ref(pool_db_id)

        cls.nfs_span = self._create_pool(
            "NFS3", "OntapAsupNfsSpan_%d" % random.randint(0, 99999),
            cls.span_pool_tag, cls.vm_capacity)
        cls.iscsi_span = self._create_pool(
            "ISCSI", "OntapAsupIscsiSpan_%d" % random.randint(0, 99999),
            cls.plain_tag, cls.small_capacity)
        cls.vm_span = self._deploy(cls.span_offering.id)
        self._assert_root_on_pool(cls.vm_span.id, cls.nfs_span)
        cls.span_data = self._wait_volume_ready(
            self._create_volume(cls.iscsi_span.id))
        self._attach(cls.span_data, cls.vm_span)

        cls.nfs_disabled = self._create_pool(
            "NFS3", "OntapAsupNfsDisabled_%d" % random.randint(0, 99999),
            cls.plain_tag, cls.small_capacity)
        self._disable_pool(cls.nfs_disabled)
        cls.nfs_maint = self._create_pool(
            "NFS3", "OntapAsupNfsMaint_%d" % random.randint(0, 99999),
            cls.plain_tag, cls.small_capacity)
        self._enter_maintenance(cls.nfs_maint.id)

        # Delete starts, then the restart below kills that job. The row is
        # Expunging or already gone when the push runs, so it is not counted.
        expunging = self._take_vm_snapshot(cls.vm_span.id)
        self._delete_vm_snapshot_nowait(expunging.id)

    def _ssh_candidates(self):
        """Management API credentials are not always the SSH login.

        Try the mgtSvr account first, then the KVM host logins from ontap.cfg.
        On this lab the management VM accepts the host root login.
        """
        candidates = []
        mgt_rows = self._marvin_config.get("mgtSvr") or []
        if mgt_rows:
            mgt = mgt_rows[0]
            if mgt.get("user") and mgt.get("passwd"):
                candidates.append((mgt.get("user"), mgt.get("passwd")))
        for zone in self._marvin_config.get("zones") or []:
            for pod in zone.get("pods") or []:
                for cluster in pod.get("clusters") or []:
                    for host in cluster.get("hosts") or []:
                        user = host.get("username")
                        password = host.get("password")
                        if user and password and (user, password) not in candidates:
                            candidates.append((user, password))
        return candidates

    def _management_ssh(self):
        mgt_rows = self._marvin_config.get("mgtSvr") or []
        if not mgt_rows or not mgt_rows[0].get("mgtSvrIp"):
            self.fail("ontap.cfg has no mgtSvrIp for the management restart")
        host = mgt_rows[0].get("mgtSvrIp")
        last_error = "no SSH credentials in ontap.cfg"
        for user, password in self._ssh_candidates():
            try:
                return SshClient(host, 22, user, password, retries=1, delay=2,
                                 timeout=30.0)
            except Exception as exc:
                last_error = str(exc)
                logger.warning("SSH to the management server as %s failed", user)
        self.fail("Could not SSH to the management server: %s" % last_error)

    def _restart_management(self):
        """Restart the management process that is already serving this lab.

        A jetty process is restarted with the same command and directory.
        A systemd unit is restarted only when jetty is not the running server.
        """
        ssh = self._management_ssh()
        script = r"""
set -u
# The live server is the Java process. A leftover shell that launched it also
# contains "mvn" and "jetty:run", and restarting that shell would start a second server.
pid=$(ps -eo pid=,args= | awk '/[j]etty:run/ && /[j]ava/ {print $1; exit}')
if [ -z "${pid}" ]; then
  pid=$(ps -eo pid=,args= | awk '/[m]vn/ && /[j]etty:run/ && $0 !~ /bash/ {print $1; exit}')
fi
if [ -n "${pid}" ]; then
  cwd=$(readlink "/proc/${pid}/cwd")
  agent=""
  if [ -f /opt/jacoco/jacocoagent.jar ]; then
    agent="-javaagent:/opt/jacoco/jacocoagent.jar=output=tcpserver,address=127.0.0.1,port=36320,includes=org.apache.cloudstack.storage.*"
  fi
  {
    echo '#!/bin/bash'
    echo 'if [ -f /opt/jacoco/jacocoagent.jar ]; then'
    echo '  case "${MAVEN_OPTS:-}" in'
    echo '    *jacocoagent*) ;;'
    echo '    *) export MAVEN_OPTS="${MAVEN_OPTS:-} -javaagent:/opt/jacoco/jacocoagent.jar=output=tcpserver,address=127.0.0.1,port=36320,includes=org.apache.cloudstack.storage.*" ;;'
    echo '  esac'
    echo 'fi'
    printf 'cd %q\n' "$cwd"
    args=()
    while IFS= read -r -d '' arg; do
      args+=("$arg")
    done < "/proc/${pid}/cmdline"
    # The previous restart may already have put the agent on the Java command
    # line. A second -javaagent aborts the JVM during premain.
    already=0
    for arg in "${args[@]}"; do
      if [[ "$arg" == *jacocoagent* ]]; then
        already=1
      fi
    done
    printf 'exec'
    inserted=0
    for arg in "${args[@]}"; do
      printf ' %q' "$arg"
      if [ -n "$agent" ] && [ "$already" -eq 0 ] && [ "$inserted" -eq 0 ] && [[ "$arg" == *java ]]; then
        printf ' %q' "$agent"
        inserted=1
      fi
    done
    echo
  } > /tmp/asup-mgmt-start.sh
  chmod 700 /tmp/asup-mgmt-start.sh
  kill "$pid"
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    if ! kill -0 "$pid" 2>/dev/null; then
      break
    fi
    sleep 1
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -9 "$pid" || true
    sleep 1
  fi
  setsid /tmp/asup-mgmt-start.sh >/tmp/cloudstack-asup-mgmt.log 2>&1 < /dev/null &
  echo RESTARTED_JETTY
  exit 0
fi
if command -v systemctl >/dev/null 2>&1 \
    && systemctl is-active --quiet cloudstack-management; then
  systemctl restart cloudstack-management
  echo RESTARTED_SYSTEMD
  exit 0
fi
echo NO_MANAGEMENT_PROCESS
exit 1
"""
        output = ssh.execute("bash -s <<'ASUP_RESTART'\n%s\nASUP_RESTART" % script)
        text = "\n".join(output)
        logger.info("Management restart output: %s", text)
        self.assertTrue(
            "RESTARTED_JETTY" in text or "RESTARTED_SYSTEMD" in text,
            "Management server did not restart: %s" % text)
        self._wait_for_api()
        self._wait_for_hosts()

    def _wait_for_api(self):
        deadline = time.time() + 300
        last = "not called"
        while time.time() < deadline:
            try:
                self._configuration_value()
                logger.info("Management API is answering")
                return
            except Exception as exc:
                last = str(exc)
                time.sleep(5)
        self.fail("Management API did not return after restart: %s" % last)

    def _wait_for_hosts(self):
        if not _wait_for_hosts_up(
                self.apiClient, self.zone.id, self.cluster.id, timeout=300):
            self.fail("KVM hosts did not return to Up")

    def _ems_records(self):
        # message.name is the EMS event name. "name" is not a valid field,
        # and this cluster returns the newest matching events first.
        data = self.ontap._get(
            "/support/ems/events",
            params={
                "message.name": "app.log.notice",
                "fields": "index,time,log_message,message,parameters",
                "max_records": "1000",
            },
        )
        return list(data.get("records") or [])

    def _record_text(self, record):
        text = record.get("log_message")
        if isinstance(text, str) and text:
            return text
        message = record.get("message")
        return message if isinstance(message, str) else ""

    def _event_key(self, record):
        return (record.get("index"), record.get("time"), self._record_text(record))

    def _parse_description(self, message):
        if not isinstance(message, str) or not message:
            return {}
        match = re.search(r"\{.*\}", message, re.DOTALL)
        if not match:
            return {}
        try:
            return json.loads(match.group(0))
        except ValueError:
            return {}

    def _event_id(self, message, payload):
        # This cluster renders the id as "(0) provisioning" in log_message
        # and as the eventID parameter. Older text used "Event ID:".
        text = message or ""
        match = re.search(r"\((\d+)\)\s+provisioning", text, re.IGNORECASE)
        if not match:
            match = re.search(r"Event ID:\s*(\d+)", text, re.IGNORECASE)
        if match:
            return match.group(1)
        text = payload.get("message")
        if text == HEARTBEAT_MESSAGE:
            return "0"
        if text == POOL_MESSAGE:
            return "1"
        return None

    def _collect_new_events(self, before_keys, timeout):
        deadline = time.time() + timeout
        parsed = []
        while time.time() < deadline:
            parsed = []
            for record in self._ems_records():
                if self._event_key(record) in before_keys:
                    continue
                message = self._record_text(record)
                payload = self._parse_description(message)
                if not payload:
                    continue
                parsed.append({
                    "message": message,
                    "payload": payload,
                    "event_id": self._event_id(message, payload),
                })
            logger.info("New ASUP EMS events so far: %d", len(parsed))
            if parsed:
                return parsed
            time.sleep(5)
        return parsed

    def _wait_for_push(self, before_keys):
        wanted = [pool.name for pool in self.__class__.created_pools]
        deadline = time.time() + EMS_POLL_SECONDS
        parsed = []
        while time.time() < deadline:
            parsed = self._collect_new_events(before_keys, timeout=5)
            names = [item["payload"].get("poolName") for item in parsed]
            heartbeat = any(
                item["payload"].get("message") == HEARTBEAT_MESSAGE
                for item in parsed)
            if heartbeat and all(name in names for name in wanted):
                return parsed
            time.sleep(5)
        found = sorted(
            item["payload"].get("poolName") for item in parsed
            if item["payload"].get("poolName"))
        self.fail(
            "ASUP push did not publish a heartbeat and every fixture pool. "
            "Found pool names: %s" % found)

    def _events_for_pool(self, pool_name):
        return [
            item for item in self.__class__.events
            if item["payload"].get("poolName") == pool_name
            and item["payload"].get("message") == POOL_MESSAGE
        ]

    def _require_pool_event(self, pool):
        matches = self._events_for_pool(pool.name)
        self.assertEqual(
            len(matches), 1,
            "Expected one pool message for %s, found %d"
            % (pool.name, len(matches)))
        return matches[0]

    def _cluster_facts(self):
        cluster = self.ontap._get(
            "/cluster", params={"fields": "uuid,version"})
        version = cluster.get("version") or {}
        numeric = "%s.%s.%s" % (
            version.get("generation"), version.get("major"), version.get("minor"))
        nodes = self.ontap._get(
            "/cluster/nodes",
            params={
                "fields": ("model,is_all_flash_optimized,"
                           "is_capacity_optimized,is_perf_optimized"),
            },
        ).get("records") or []
        models = []
        kinds = []
        for node in nodes:
            model = (node.get("model") or "").strip()
            if model and model not in models:
                models.append(model)
            all_flash = node.get("is_all_flash_optimized")
            if all_flash is None:
                continue
            if not all_flash:
                kind = "fas"
            elif node.get("is_capacity_optimized"):
                kind = "capacity"
            else:
                kind = "performance"
            if kind not in kinds:
                kinds.append(kind)
        if not kinds:
            platform = None
        elif len(kinds) == 1:
            platform = kinds[0]
        else:
            platform = "composite"
        return {
            "uuid": cluster.get("uuid"),
            "version": numeric,
            "model": ",".join(models),
            "platform": platform,
        }

    def _assert_identity(self, payload, pool, status):
        facts = self._cluster_facts()
        self.assertEqual(payload.get("message"), POOL_MESSAGE)
        self.assertEqual(payload.get("poolName"), pool.name)
        self.assertEqual(payload.get("poolStatus"), status)
        self.assertEqual(payload.get("protocol"), pool.protocol)
        self.assertEqual(payload.get("svm"), self.svm_name)
        self.assertEqual(payload.get("ontapVolumeUuid"), pool.ontap_uuid)
        self.assertEqual(payload.get("clusterUuid"), facts["uuid"])
        return facts

    def _assert_counts(self, payload, root, data, size, volume_snaps,
                       vm_snaps, spans_pools):
        self.assertEqual(int(payload.get("rootDiskCount")), root)
        self.assertEqual(int(payload.get("dataDiskCount")), data)
        self.assertEqual(int(payload.get("totalLogicalSizeBytes")), size)
        self.assertEqual(int(payload.get("volumeSnapshotCount")), volume_snaps)
        self.assertEqual(int(payload.get("vmSnapshotCount")), vm_snaps)
        self.assertEqual(
            bool(payload.get("multiPrimaryStoragePoolVm")), spans_pools)

    def _assert_envelope(self, message, event_id):
        text = message or ""
        lowered = text.lower()
        self.assertIn("app.log.notice", lowered)
        self.assertIn(EVENT_SOURCE.lower(), lowered)
        self.assertIn("provisioning", lowered)
        self.assertTrue(
            "(%s)" % event_id in text or "event id: %s" % event_id in lowered,
            "EMS text did not carry event id %s: %s" % (event_id, text[:300]))
        if "autosupport" in lowered:
            self.assertIn("false", lowered.split("autosupport", 1)[1][:40])

    def _volume_size(self, volume):
        current = self._get_cs_volume(volume.id)
        self.assertIsNotNone(current, "Volume %s is gone" % volume.id)
        return int(current.size)

    # ------------------------------------------------------------------
    # Tests
    # ------------------------------------------------------------------

    @attr(tags=["asup"], required_hardware=True)
    def test_01_configuration_key_is_present(self):
        """listConfigurations exposes the ASUP interval and its allowed range."""
        row = self._configuration_row()
        description = row.description or ""
        self.assertIn("0 disables reporting", description)
        self.assertIn("4 hours to 168 hours", description)

    @attr(tags=["asup"], required_hardware=True)
    def test_02_invalid_intervals_are_rejected(self):
        """Values outside 0 and 4-168 are rejected and the stored value stays."""
        for value in ("1", "2", "3", "169", "-1", "abc"):
            self._reject_interval(value)

    @attr(tags=["asup"], required_hardware=True)
    def test_03_disabled_interval_sends_nothing(self):
        """Interval 0 books no push, so a new pool produces no EMS event."""
        self.assertEqual(self._configuration_value(), "0")
        before = {self._event_key(row) for row in self._ems_records()}
        pool = self._create_pool(
            "NFS3", "OntapAsupProbe_%d" % random.randint(0, 99999),
            self.__class__.plain_tag, self.__class__.small_capacity)
        deadline = time.time() + QUIET_POLL_SECONDS
        while time.time() < deadline:
            fresh = [
                row for row in self._ems_records()
                if self._event_key(row) not in before
                and pool.name in self._record_text(row)
            ]
            self.assertFalse(
                fresh,
                "Interval 0 still published an EMS event for %s" % pool.name)
            time.sleep(5)
        self._delete_pool_best_effort(pool)
        self.__class__.created_pools.remove(pool)

    @attr(tags=["asup"], required_hardware=True)
    def test_04_interval_four_triggers_one_push(self):
        """Build the fixtures, restart management once, and push immediately.

        Setting the interval to 4 is accepted. After the restart the last
        push time is epoch, so the scheduler delay is zero.
        """
        self._build_fixtures()
        before = {self._event_key(row) for row in self._ems_records()}
        self._restart_management()
        self.assertEqual(self._configuration_value(), "0")
        self._update_interval("4")
        self.assertEqual(self._configuration_value(), "4")
        self.__class__.events = self._wait_for_push(before)
        heartbeats = [
            item for item in self.__class__.events
            if item["payload"].get("message") == HEARTBEAT_MESSAGE
        ]
        self.assertEqual(
            len(heartbeats), 1,
            "Expected one heartbeat for this storage IP, found %d"
            % len(heartbeats))

    @attr(tags=["asup"], required_hardware=True)
    def test_05_empty_nfs_pool(self):
        """An empty Up NFS3 pool reports zero disks, snapshots, and span."""
        pool = self.__class__.nfs_empty
        event = self._require_pool_event(pool)
        self._assert_identity(event["payload"], pool, "Up")
        self._assert_counts(event["payload"], 0, 0, 0, 0, 0, False)
        self._assert_envelope(event["message"], "1")

    @attr(tags=["asup"], required_hardware=True)
    def test_06_empty_iscsi_pool(self):
        """An empty Up iSCSI pool reports protocol ISCSI and zero counts."""
        pool = self.__class__.iscsi_empty
        event = self._require_pool_event(pool)
        self._assert_identity(event["payload"], pool, "Up")
        self._assert_counts(event["payload"], 0, 0, 0, 0, 0, False)

    @attr(tags=["asup"], required_hardware=True)
    def test_07_one_ready_data_volume(self):
        """One Ready data volume sets the data count and the CloudStack size."""
        pool = self.__class__.nfs_data
        size = self._volume_size(self.__class__.nfs_data_volume)
        payload = self._require_pool_event(pool)["payload"]
        self._assert_identity(payload, pool, "Up")
        self._assert_counts(payload, 0, 1, size, 0, 0, False)

    @attr(tags=["asup"], required_hardware=True)
    def test_08_root_and_data_on_one_pool(self):
        """ROOT and DATA on the same pool are both counted and their sizes add."""
        pool = self.__class__.nfs_same
        size = (self._volume_size(self.__class__.same_root)
                + self._volume_size(self.__class__.same_data))
        payload = self._require_pool_event(pool)["payload"]
        self._assert_identity(payload, pool, "Up")
        self._assert_counts(payload, 1, 1, size, 0, 1, False)

    @attr(tags=["asup"], required_hardware=True)
    def test_09_deleted_volume_is_omitted(self):
        """A volume that has left the counted states does not add to the totals."""
        pool = self.__class__.nfs_deleted
        payload = self._require_pool_event(pool)["payload"]
        self._assert_identity(payload, pool, "Up")
        self._assert_counts(payload, 0, 0, 0, 0, 0, False)

    @attr(tags=["asup"], required_hardware=True)
    def test_10_volume_snapshot_count(self):
        """A deleted snapshot is omitted and the snapshot that remains counts."""
        pool = self.__class__.nfs_snap
        size = self._volume_size(self.__class__.nfs_snap_volume)
        payload = self._require_pool_event(pool)["payload"]
        self._assert_identity(payload, pool, "Up")
        self._assert_counts(payload, 0, 1, size, 1, 0, False)

    @attr(tags=["asup"], required_hardware=True)
    def test_11_vm_snapshot_count(self):
        """The VM snapshot is counted on the pool that holds that VM's ROOT disk."""
        payload = self._require_pool_event(self.__class__.nfs_same)["payload"]
        self.assertEqual(int(payload.get("vmSnapshotCount")), 1)

    @attr(tags=["asup"], required_hardware=True)
    def test_12_data_disk_on_a_second_pool(self):
        """ROOT on one pool and Ready DATA on another sets the span flag.

        This is a second VM. The VM from test 08 keeps its data disk on its
        own pool, so a single push can report both layouts.
        """
        root_pool = self.__class__.nfs_span
        data_pool = self.__class__.iscsi_span
        data_size = self._volume_size(self.__class__.span_data)
        root_payload = self._require_pool_event(root_pool)["payload"]
        data_payload = self._require_pool_event(data_pool)["payload"]
        self.assertEqual(bool(root_payload.get("multiPrimaryStoragePoolVm")), True)
        self.assertEqual(int(root_payload.get("vmSnapshotCount")), 0)
        self.assertEqual(int(root_payload.get("rootDiskCount")), 1)
        self.assertEqual(bool(data_payload.get("multiPrimaryStoragePoolVm")), False)
        self.assertEqual(int(data_payload.get("vmSnapshotCount")), 0)
        self.assertEqual(int(data_payload.get("dataDiskCount")), 1)
        self.assertEqual(int(data_payload.get("totalLogicalSizeBytes")), data_size)

    @attr(tags=["asup"], required_hardware=True)
    def test_13_disabled_and_maintenance_status(self):
        """poolStatus follows Disabled and Maintenance."""
        disabled = self._require_pool_event(self.__class__.nfs_disabled)
        maintenance = self._require_pool_event(self.__class__.nfs_maint)
        self._assert_identity(disabled["payload"], self.__class__.nfs_disabled,
                              "Disabled")
        self._assert_identity(maintenance["payload"], self.__class__.nfs_maint,
                              "Maintenance")

    @attr(tags=["asup"], required_hardware=True)
    def test_14_one_heartbeat_per_storage_ip(self):
        """Pools on the same storage IP share one heartbeat and each get a pool message."""
        heartbeats = [
            item for item in self.__class__.events
            if item["event_id"] == "0"
            or item["payload"].get("message") == HEARTBEAT_MESSAGE
        ]
        self.assertEqual(len(heartbeats), 1)
        self.assertEqual(
            len(self._events_for_pool(self.__class__.nfs_empty.name)), 1)
        self.assertEqual(
            len(self._events_for_pool(self.__class__.iscsi_empty.name)), 1)

    @attr(tags=["asup"], required_hardware=True)
    def test_15_heartbeat_contents(self):
        """The heartbeat carries the cluster identity and the EMS envelope."""
        heartbeats = [
            item for item in self.__class__.events
            if item["payload"].get("message") == HEARTBEAT_MESSAGE
        ]
        self.assertEqual(len(heartbeats), 1)
        event = heartbeats[0]
        payload = event["payload"]
        facts = self._cluster_facts()
        servers = self.apiClient.listManagementServers(
            listManagementServersAPI.listManagementServersCmd()) or []
        self.assertEqual(payload.get("message"), HEARTBEAT_MESSAGE)
        self.assertTrue(payload.get("cloudstackVersion"))
        self.assertTrue(payload.get("platform"))
        self.assertNotEqual(payload.get("platform"), "unknown")
        self.assertEqual(payload.get("ontapVersion"), facts["version"])
        self.assertEqual(payload.get("ontapClusterModel"), facts["model"])
        self.assertEqual(payload.get("ontapPlatformType"), facts["platform"])
        self.assertIn(facts["platform"], ONTAP_PLATFORM_TYPES)
        self.assertEqual(payload.get("clusterUuid"), facts["uuid"])
        self.assertEqual(int(payload.get("managementServerCount")), len(servers))
        self.assertGreaterEqual(len(servers), 1)
        self._assert_envelope(event["message"], "0")

    @attr(tags=["asup"], required_hardware=True)
    def test_16_template_cache_is_not_a_disk(self):
        """The template-cache file is on the FlexVol and rootDiskCount stays 1."""
        self._assert_cache_on_ontap(
            self.__class__.nfs_same, self.__class__.same_spool)
        payload = self._require_pool_event(self.__class__.nfs_same)["payload"]
        self.assertEqual(int(payload.get("rootDiskCount")), 1)
        self.assertEqual(int(payload.get("dataDiskCount")), 1)

    @attr(tags=["asup"], required_hardware=True)
    def test_17_max_interval_does_not_push_again(self):
        """168 is stored, and a second heartbeat is not published within a minute."""
        before = {self._event_key(row) for row in self._ems_records()}
        self._update_interval("168")
        self.assertEqual(self._configuration_value(), "168")
        self._assert_no_new_heartbeat(
            before, "Setting 168 published another heartbeat")

    @attr(tags=["asup"], required_hardware=True)
    def test_18_expunging_vm_snapshot_is_omitted(self):
        """A VM snapshot deleted before the restart is not counted."""
        payload = self._require_pool_event(self.__class__.nfs_span)["payload"]
        self.assertEqual(int(payload.get("vmSnapshotCount")), 0)

    @attr(tags=["asup"], required_hardware=True)
    def test_19_unrelated_configuration_edit_does_not_push(self):
        """Editing a key other than the ASUP interval does not publish a heartbeat."""
        row = self._configuration_by_name(UNRELATED_CONFIG_KEY)
        original = str(row.value)
        interval = self._configuration_value()
        tweaked = str(int(original) + 1)
        before = {self._event_key(row) for row in self._ems_records()}
        try:
            self._update_configuration(UNRELATED_CONFIG_KEY, tweaked)
            self.assertEqual(self._configuration_value(), interval)
            self._assert_no_new_heartbeat(
                before,
                "Editing %s published another heartbeat" % UNRELATED_CONFIG_KEY)
        finally:
            self._update_configuration(UNRELATED_CONFIG_KEY, original)

    @classmethod
    def _volumes_on_pool(cls, pool_id):
        from marvin.cloudstackAPI import listVolumes as listVolumesAPI
        cmd = listVolumesAPI.listVolumesCmd()
        cmd.listall = True
        cmd.storageid = pool_id
        return cls.apiClient.listVolumes(cmd) or []

    @classmethod
    def _volume_state(cls, volume_id):
        from marvin.cloudstackAPI import listVolumes as listVolumesAPI
        cmd = listVolumesAPI.listVolumesCmd()
        cmd.id = volume_id
        cmd.listall = True
        rows = cls.apiClient.listVolumes(cmd) or []
        if not rows:
            return None
        return str(getattr(rows[0], "state", "") or "").lower()

    @classmethod
    def _forget_volume_snapshot(cls, snap_id):
        tracked = getattr(cls, "volume_snapshot_ids", None)
        if tracked and snap_id in tracked:
            tracked.remove(snap_id)

    @classmethod
    def _delete_snapshots_on_volume(cls, volume_id):
        """A BackedUp snapshot keeps deleteVolume from moving the disk to Destroy."""
        snaps = Snapshot.list(
            cls.apiClient, volumeid=volume_id, listall=True) or []
        for snap in snaps:
            state = str(getattr(snap, "state", "") or "").lower()
            if state in ("destroyed", "error"):
                cls._forget_volume_snapshot(snap.id)
                continue
            try:
                delete_with_lock_retry(
                    lambda snap_id=snap.id: Snapshot(
                        {"id": snap_id}).delete(cls.apiClient))
            except Exception as exc:
                if "already destroyed" not in str(exc).lower():
                    logger.warning(
                        "Could not delete snapshot %s on volume %s: %s",
                        snap.id, volume_id, exc)
            cls._forget_volume_snapshot(snap.id)

    @classmethod
    def _release_volume_for_pool_delete(cls, volume):
        """Move one volume to Destroy so forced pool delete can expunge it.

        deleteStoragePool(forced=true) rejects the pool while any volume is
        still Ready. deleteVolume runs first, while the FlexVol still exists,
        so CloudStack can expunge the copy. destroyVolume(expunge=false) is
        the fallback and only changes the record.
        """
        state = str(getattr(volume, "state", "") or "").lower()
        if state in POOL_DELETE_VOLUME_STATES:
            return
        cls._detach_volume_if_attached(volume.id)
        cls._delete_snapshots_on_volume(volume.id)
        try:
            cmd = deleteVolumeAPI.deleteVolumeCmd()
            cmd.id = volume.id
            cls.apiClient.deleteVolume(cmd)
        except Exception as exc:
            if "already destroyed" not in str(exc).lower():
                logger.warning(
                    "deleteVolume failed for %s (%s); "
                    "falling back to destroyVolume",
                    getattr(volume, "name", volume.id), exc)
                try:
                    from marvin.cloudstackAPI import (
                        destroyVolume as destroyVolumeAPI,
                    )
                    cmd = destroyVolumeAPI.destroyVolumeCmd()
                    cmd.id = volume.id
                    cmd.expunge = False
                    cls.apiClient.destroyVolume(cmd)
                except Exception as destroy_exc:
                    logger.warning(
                        "destroyVolume also failed for %s: %s",
                        getattr(volume, "name", volume.id), destroy_exc)
        deadline = time.time() + 180
        last = state
        while time.time() < deadline:
            last = cls._volume_state(volume.id)
            if last is None or last in POOL_DELETE_VOLUME_STATES:
                return
            time.sleep(5)
        logger.warning(
            "Volume %s is still %s; forced pool delete may reject the pool",
            getattr(volume, "name", volume.id), last)

    @classmethod
    def _enable_pool_for_cleanup(cls, pool_id):
        cmd = updateStoragePoolAPI.updateStoragePoolCmd()
        cmd.id = pool_id
        cmd.enabled = True
        cls.apiClient.updateStoragePool(cmd)

    @classmethod
    def _delete_pool_best_effort(cls, pool):
        try:
            try:
                listed = list_storage_pools(cls.apiClient, id=pool.id)
            except CloudstackAPIException:
                listed = None
            if not listed:
                return
            state = listed[0].state
            if state == "Maintenance":
                try:
                    from marvin.cloudstackAPI import (
                        cancelStorageMaintenance as cancelAPI,
                    )
                    cmd = cancelAPI.cancelStorageMaintenanceCmd()
                    cmd.id = pool.id
                    cls.apiClient.cancelStorageMaintenance(cmd)
                except Exception:
                    pass
                try:
                    cls._enable_pool_for_cleanup(pool.id)
                except Exception:
                    pass
            elif state == "Disabled":
                try:
                    cls._enable_pool_for_cleanup(pool.id)
                except Exception:
                    pass
            for volume in cls._volumes_on_pool(pool.id):
                cls._release_volume_for_pool_delete(volume)
            try:
                from marvin.cloudstackAPI import (
                    enableStorageMaintenance as enableAPI,
                )
                cmd = enableAPI.enableStorageMaintenanceCmd()
                cmd.id = pool.id
                cls.apiClient.enableStorageMaintenance(cmd)
                deadline = time.time() + 60
                while time.time() < deadline:
                    current = list_storage_pools(cls.apiClient, id=pool.id)
                    if not current:
                        return
                    if current[0].state == "Maintenance":
                        break
                    time.sleep(5)
                OntapTestBase._delete_pool(cls, pool.id, forced=True)
            except Exception as exc:
                logger.warning(
                    "Could not force-delete pool %s: %s", pool.name, exc)
                blocking = []
                for volume in cls._volumes_on_pool(pool.id):
                    vol_state = str(getattr(volume, "state", "") or "").lower()
                    if vol_state not in POOL_DELETE_VOLUME_STATES:
                        blocking.append("%s=%s" % (
                            getattr(volume, "name", volume.id), vol_state))
                if blocking:
                    logger.warning(
                        "Leaving FlexVol %s because volumes are not Destroy: %s",
                        pool.name, ", ".join(blocking))
                    return
                try:
                    OntapTestBase._delete_pool(cls, pool.id, forced=True)
                    return
                except Exception as retry_exc:
                    logger.warning(
                        "Retry force-delete of %s failed: %s",
                        pool.name, retry_exc)
                if getattr(cls, "ontap", None) is not None:
                    try:
                        cls.ontap.offline_and_delete_volume(pool.name)
                    except Exception as ontap_exc:
                        logger.warning(
                            "Could not delete FlexVol %s: %s",
                            pool.name, ontap_exc)
        except Exception as exc:
            logger.warning("Pool cleanup failed for %s: %s",
                           getattr(pool, "name", pool), exc)
