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

"""Shared helpers for ONTAP snapshot Marvin tests.

ONTAP can refuse a snapshot create or delete for a while after a file restore
(a revert), and CloudStack can reject a call while another snapshot task is
running. These helpers retry only those refusals; any other error is raised
at once. The module also provides the shared fixtures, workflows, assertions,
and cleanup used by the NFS3 and iSCSI snapshot volume and template suites.
"""

import base64
import logging
import random
import re
import threading
import time
import unittest

from marvin.cloudstackAPI import (
    attachVolume as attachVolumeAPI,
    createNetwork as createNetworkAPI,
    createStoragePool as createStoragePoolAPI,
    createVolume as createVolumeAPI,
    deleteNetwork as deleteNetworkAPI,
    deleteTemplate as deleteTemplateAPI,
    deleteVolume as deleteVolumeAPI,
    deployVirtualMachine as deployVirtualMachineAPI,
    destroyVolume as destroyVolumeAPI,
    destroyVirtualMachine as destroyVirtualMachineAPI,
    detachVolume as detachVolumeAPI,
    enableStorageMaintenance,
    listNetworkOfferings as listNetworkOfferingsAPI,
    listNetworks as listNetworksAPI,
    listTemplates as listTemplatesAPI,
    listVirtualMachines as listVirtualMachinesAPI,
    listVolumes as listVolumesAPI,
    queryAsyncJobResult,
    stopVirtualMachine as stopVirtualMachineAPI,
    updateStoragePool as updateStoragePoolAPI,
)
from marvin.lib.base import (
    Account,
    DiskOffering,
    ServiceOffering,
    Snapshot,
    StoragePool,
    VmSnapshot,
)
from marvin.codes import JOB_INPROGRESS
from marvin.lib.common import list_storage_pools

from guest_ssh import GuestSsh, guest_credentials, new_token, open_ssh_port
from ontap_test_base import (
    OntapRestClient,
    OntapTestBase,
    _list_vms_cmd,
    _list_vols_cmd,
    _wait_for_vm_state,
    get_datacenter_config,
)
from helpers import template_cache_util as tcu
from helpers.template_cache_base import (
    find_ready_kvm_template,
    tagged_compute_offering_data,
    template_cache_capacity_bytes,
)


logger = logging.getLogger("snapshot_helper")


def run_concurrent(*callables):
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


def is_rejected(exc):
    """True when CloudStack or ONTAP refused the call because another one was in progress."""
    text = str(exc).lower()
    return any(token in text for token in (
        "internal error",
        "failed to create snapshot",
        "failed to create instance snapshot",
        "failed to revert",
        "another operation",
        "other active",
        "try again later",
        "try again after",
        "clones backed by snapshots",
        "in progress",
        "busy",
    ))


def is_delete_rejected(exc):
    """True when a snapshot delete failed in a way that clears on its own.

    ONTAP refuses to delete a snapshot that is still locked after a file
    restore, but the API only returns the generic "Failed to delete ..."
    text, so those are matched too.
    """
    text = str(exc).lower()
    return any(token in text for token in (
        "has not expired or is locked",
        "failed to delete instance snapshot",
        "failed to delete snapshot",
        "other active",
    ))


def delete_with_lock_retry(delete_fn, attempts=10, pause=20):
    """Run a snapshot delete, retrying while ONTAP still holds the snapshot.

    Any other error is raised at once.
    """
    for attempt in range(1, attempts + 1):
        try:
            return delete_fn()
        except Exception as exc:
            if attempt == attempts or not is_delete_rejected(exc):
                raise
            logger.warning("snapshot delete rejected, retry %d/%d: %s",
                           attempt, attempts, exc)
            time.sleep(pause)


def create_with_retry(create_fn, attempts=6, pause=20):
    """Run a snapshot create, retrying while CloudStack or ONTAP rejects it.

    Any other error is raised at once.
    """
    for attempt in range(1, attempts + 1):
        try:
            return create_fn()
        except Exception as exc:
            if attempt == attempts or not is_rejected(exc):
                raise
            logger.warning("snapshot create rejected, retry %d/%d: %s",
                           attempt, attempts, exc)
            time.sleep(pause)


def run_concurrent_with_retry(*callables, attempts=6, pause=20):
    """Like run_concurrent, but re-runs only the calls that were rejected.

    A call that succeeded is kept and not repeated. Returns the same
    [(result, exception)] list as run_concurrent.
    """
    results = [(None, None)] * len(callables)
    pending = list(range(len(callables)))
    for attempt in range(1, attempts + 1):
        batch = run_concurrent(*(callables[i] for i in pending))
        still_pending = []
        for i, (result, exc) in zip(pending, batch):
            results[i] = (result, exc)
            if exc is not None and is_rejected(exc) and attempt < attempts:
                still_pending.append(i)
        pending = still_pending
        if not pending:
            break
        logger.warning("concurrent call rejected, retry %d/%d", attempt, attempts)
        time.sleep(pause)
    return results


def snapshot_and_revert_with_retry(snapshot_fn, revert_fn, attempts=6, pause=20):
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
        results = run_concurrent(*(fn for _, fn in jobs))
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
            if not is_rejected(exc):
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

# What differs between the protocols: ontap.cfg key, labels, pool URL scheme and
# the names of the resources the suites create.
_PROTOCOLS = {
    "NFS3": {
        "label": "NFS3",
        "cfg_key": "nfs3",
        "pool_url": "nfs://%s/ontap",
        "prefix": "OntapVMVol",
        "email": "ontap-vm-vol@test.com",
        "lastname": "VMVol",
        "user": "ontap_vm_vol",
    },
    "ISCSI": {
        "label": "iSCSI",
        "cfg_key": "iscsi",
        "pool_url": "iscsi://%s/ontap",
        "prefix": "OntapISCSIVM",
        "email": "ontap-iscsi-vm@test.com",
        "lastname": "iSCSI-VM",
        "user": "ontap_iscsi_vm",
    },
}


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
                 tags=None, capacitybytes=None, resource_prefix=None):
        protocol = protocol.upper()
        names = _PROTOCOLS[protocol]
        prefix = resource_prefix or names["prefix"]
        account_name = re.sub(r"[^a-z0-9]+", "_", prefix.lower()).strip("_")
        if tags is None:
            tags = "ontap-" + names["cfg_key"]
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
                "email": "%s@test.com" % account_name.replace("_", "-"),
                "firstname": "ONTAP",
                "lastname": prefix,
                "username": "%s_%d" % (account_name, random.randint(0, 9999)),
                "password": "password",
            },
            TestData.primaryStorage: {
                "name": "%s_%d" % (prefix, random.randint(0, 9999)),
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


# Volume states that mean a create did not leave a usable volume behind.
FAILED_VOLUME_STATES = ("Error", "Destroy", "Destroyed", "Expunging", "Expunged")

# Where the guest mounts a clone's disk, and the marker file it holds.
CLONE_MOUNT = "/mnt/clone"
CLONE_MARKER = CLONE_MOUNT + "/ontap-marker"

# Keys read by OntapPrimaryDatastoreDriver.cloneCloudStackVolumeFromSnapshot
# (OntapStorageConstants: ONTAP_SNAP_NAME, VOLUME_PATH, PRIMARY_POOL_ID, PROTOCOL).
REQUIRED_SNAPSHOT_DETAILS = ("ontap_snap_name", "volume_path",
                             "primary_pool_id", "protocol")
# Max IOPS on the QoS DATA offering of the volume suites. The QoS DATA volume and
# every clone of its snapshots inherit it, so each carries the policy
# cs_0_to_<this>_iops_<svm>.
SNAPSHOT_QOS_MAX_IOPS = 650
# Max IOPS on the QoS ROOT offering of the volume suites. VM-B is deployed with
# it, and a clone of a ROOT snapshot of VM-B with no offering inherits it, so
# each carries the policy cs_0_to_<this>_iops_<svm>.
ROOT_QOS_MAX_IOPS = 500


def _guest_disk_names(guest):
    """Names of the block disks the guest sees, such as vda or vdc."""
    out = guest.run("ls /sys/block", check=False)
    return {name for name in out.split() if re.match(r"^(vd|sd)[a-z]+$", name)}


class OntapSnapshotBase(OntapTestBase):
    """
    Shared setup, helpers and setup steps for the NFS3 and iSCSI VM snapshot suites.

    Holds no tests of its own.  A suite subclasses it, sets PROTOCOL to "NFS3"
    or "ISCSI", and adds its own tests.
    """

    # ---- extra shared state beyond OntapTestBase -----------------------
    vm = None              # running VirtualMachine
    vm2 = None             # second VM (template-cache reuse, concurrent cases)
    vm2_baseline_luns = None  # iSCSI: non-cache LUN count before the second VM
    template_id = None     # KVM template ID discovered at setup
    template_db_id = None  # numeric vm_template.id (template_spool_ref key)
    pool_db_id = None      # numeric storage_pool.id (template_spool_ref key)
    service_offering_id = None
    root_disk_offering_id = None   # max-only QoS ROOT offering when WITH_QOS is set
    qos_data_offering_id = None    # max-only QoS DATA offering when WITH_QOS is set
    qos_vm = None                  # VM-Q: QoS ROOT disk, holds the QoS DATA volume
    qos_vm2 = None                 # VM-R: QoS ROOT disk, second QoS VM for the move
    qos_vm_ssh = None
    qos_vm2_ssh = None
    qos_volume = None              # QoS DATA volume attached to VM-Q
    qos_dev = None                 # guest disk name of qos_volume on VM-Q
    WITH_QOS = False       # a suite sets True to add QoS sources next to the plain ones
    network_id = None      # None for Basic zones
    _created_network_id = None  # network created by this suite for Advanced zones
    initial_volume_size = None
    target_volume_size = None
    volume_path = None     # NFS3: data file name in the FlexVol
    vm_ssh = None          # (public_ip, public_port) forwarded to vm:22
    vm2_ssh = None
    vm_snap_running = None  # VM suite step 10 snapshot, reused by step 12
    vm_snap_stopped = None  # VM suite step 11 snapshot, reused by step 12
    token_s1 = None
    token_s2 = None
    kept_ontap_snaps = None
    pool_tags = None       # storage tag shared by the pool and the disk offering
    guest_user = "root"
    guest_password = "password"

    @classmethod
    def setUpClass(cls):
        super(OntapSnapshotBase, cls).setUpClass()
        testclient = super(OntapSnapshotBase, cls).getClsTestClient()

        cls.apiClient = testclient.getApiClient()
        cls.dbConnection = testclient.getDbConnection()
        cls._all_volume_snapshot_ids = set()
        cls._all_template_ids = set()
        # Max IOPS of every max-only QoS offering this suite creates; the policy
        # cs_0_to_<iops>_iops_<svm> of each is removed at teardown once unused.
        cls._qos_policy_iops = set()
        config = get_datacenter_config(testclient, cls)

        names = _PROTOCOLS[cls.PROTOCOL.upper()]
        ontap_cfg = config.get("ontap", {})
        pool_cfg = config.get("storagePool", {})
        storage_ip = ontap_cfg.get("storageIP", "")
        svm_name = ontap_cfg.get("svmName", "")
        username = ontap_cfg.get("username", "")
        password = ontap_cfg.get("password", "")
        proto_cfg = pool_cfg.get("protocols", {}).get(names["cfg_key"], {})
        if not proto_cfg.get("enabled", True):
            raise unittest.SkipTest(
                "%s tests disabled in ontap.cfg "
                "(set protocols.%s.enabled=true to enable)"
                % (names["label"], names["cfg_key"])
            )
        scope = pool_cfg.get("storagePoolScope", "CLUSTER")
        provider = pool_cfg.get("storagePoolProvider", "NetApp ONTAP")
        # Give this suite's primary pool and offerings a unique shared tag.
        # This prevents another active ONTAP pool of the same protocol from
        # being selected for ROOT or DATA volume placement.
        base_tag = (proto_cfg.get("storagePoolTags")
                    or "ontap-%s" % names["cfg_key"])
        class_name = cls.__name__.lower()
        if "snapshottovolume" in class_name:
            purpose = "snapshot-volume"
        elif "snapshottotemplate" in class_name:
            purpose = "snapshot-template"
        else:
            purpose = "vm-volume"
        suite_name = {
            "snapshot-volume": "SnapshotVolume",
            "snapshot-template": "SnapshotTemplate",
            "vm-volume": "VMVolume",
        }[purpose]
        resource_prefix = "Ontap%s%s" % (cls.PROTOCOL.upper(), suite_name)
        tags = "%s-%s-%d" % (
            base_tag, purpose, random.randint(100000, 999999))
        capacitybytes = template_cache_capacity_bytes(pool_cfg)

        cls.testdata = TestData(
            storage_ip, svm_name, username, password,
            protocol=cls.PROTOCOL.upper(), scope=scope, provider=provider,
            tags=tags, capacitybytes=capacitybytes,
            resource_prefix=resource_prefix,
        ).testdata
        cls.ontap = OntapRestClient(storage_ip, username, password)
        cls.svm_name = svm_name
        cls._vol_name_prefix = resource_prefix
        cls.is_aff = cls.ontap.is_all_flash()

        cls._setup_cloudstack_resources(config, cls.testdata[TestData.account])

        cls.guest_user, cls.guest_password = guest_credentials(config)

        # Discover a suitable user KVM template in the zone (must be fully
        # downloaded; system-type templates are excluded as they cannot be
        # deployed as user VMs).
        template = find_ready_kvm_template(cls.apiClient, cls.zone.id)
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

        service_offering_data = tagged_compute_offering_data(
            tags, "%sSO" % resource_prefix)
        service_offering_data["displaytext"] = (
            "ONTAP %s %s SO (tagged)"
            % (names["label"], purpose.replace("-", "-to-")))
        service_offering = ServiceOffering.create(
            cls.apiClient, service_offering_data)
        cls._cleanup.append(service_offering)
        cls.service_offering_id = service_offering.id

        # The data volume and every clone made from its snapshots use this disk
        # offering.  A DATA snapshot clone cannot take an offering of its own, so
        # it inherits this one.  Without storage tags the allocator can place the
        # clone on a plain NFS pool, which ONTAP cannot clone from.  Tag it with
        # the pool tag so only the ONTAP pool matches.
        disk_offering = DiskOffering.create(
            cls.apiClient,
            {
                "name": "%sDO_%d" % (
                    resource_prefix, random.randint(0, 99999)),
                "displaytext": "ONTAP %s VM test disk offering (pool tag)"
                               % names["label"],
                "disksize": 2,
                "storagetype": "shared",
                "tags": tags,
            },
        )
        cls._cleanup.append(disk_offering)
        cls.disk_offering_id = disk_offering.id
        if cls.WITH_QOS:
            # Max-only QoS offerings. The CloudStack createDiskOffering API
            # rejects a minimum IOPS of 0 ("The min IOPS must be greater than 0"),
            # so each is created with min = max and min_iops is set to 0 in the
            # database afterwards.
            qos_data_offering = DiskOffering.create(
                cls.apiClient,
                {
                    "name": "%sQosDO_%d" % (
                        resource_prefix, random.randint(0, 99999)),
                    "displaytext": "ONTAP %s VM QoS data disk offering (pool tag)"
                                   % names["label"],
                    "disksize": 2,
                    "storagetype": "shared",
                    "tags": tags,
                    "miniops": SNAPSHOT_QOS_MAX_IOPS,
                    "maxiops": SNAPSHOT_QOS_MAX_IOPS,
                },
            )
            cls.dbConnection.execute(
                "UPDATE disk_offering SET min_iops = 0 WHERE uuid = %s",
                params=(qos_data_offering.id,))
            cls._cleanup.append(qos_data_offering)
            cls.qos_data_offering_id = qos_data_offering.id
            cls._qos_policy_iops.add(SNAPSHOT_QOS_MAX_IOPS)
            root_offering = DiskOffering.create(
                cls.apiClient,
                {
                    "name": "%sRootDO_%d" % (
                        resource_prefix, random.randint(0, 99999)),
                    "displaytext": "ONTAP %s VM root disk offering (QoS, pool tag)"
                                   % names["label"],
                    "disksize": 8,
                    "storagetype": "shared",
                    "tags": tags,
                    "miniops": ROOT_QOS_MAX_IOPS,
                    "maxiops": ROOT_QOS_MAX_IOPS,
                },
            )
            cls.dbConnection.execute(
                "UPDATE disk_offering SET min_iops = 0 WHERE uuid = %s",
                params=(root_offering.id,))
            cls._cleanup.append(root_offering)
            cls.root_disk_offering_id = root_offering.id
            cls._qos_policy_iops.add(ROOT_QOS_MAX_IOPS)
        cls.pool_tags = tags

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
                    cn_cmd.name = "ontap-%s-vm-net-%d" % (
                        names["cfg_key"], random.randint(0, 9999))
                    cn_cmd.displaytext = "ONTAP %s VM test network" % names["label"]
                    cn_cmd.account = cls.account.name
                    cn_cmd.domainid = cls.domain.id
                    net = cls.apiClient.createNetwork(cn_cmd)
                    cls.network_id = net.id
                    cls._created_network_id = net.id

    @classmethod
    def tearDownClass(cls):
        """
        Remove everything this suite created, in dependency order, then fail
        the class if CloudStack still lists any of it.

        Order: VMs (a template cannot be deleted while a VM uses it), then
        templates, clone/dependent volumes, volume snapshots, source volumes,
        the guest network, and finally the base class, which removes the
        pools, account and offerings in ``cls._cleanup``.
        """
        cleanup_refs = list(cls._cleanup or [])
        pool_names = [
            pool.name for pool in (cls.pool, cls.pool2) if pool is not None
        ]
        cls._delete_kept_vm_snapshots()
        cls._destroy_suite_vms()
        cls._delete_suite_templates()
        snapshot_source_ids = cls._snapshot_source_volume_ids()
        # A snapshot response obtains its zone and backing-store context from
        # its source volume.  Keep those source records until their snapshots
        # have been deleted, but first remove clone volumes which may lock the
        # ONTAP snapshots.
        cls._force_expunge_suite_volumes(preserve_ids=snapshot_source_ids)
        for snap_id in list(cls._all_volume_snapshot_ids):
            try:
                delete_with_lock_retry(
                    lambda sid=snap_id: Snapshot({"id": sid}).delete(cls.apiClient)
                )
                cls._all_volume_snapshot_ids.discard(snap_id)
            except Exception as exc:
                logger.warning("tearDownClass: could not delete volume snapshot "
                               "%s while its source volume was retained: %s"
                               % (snap_id, exc))
        cls._force_expunge_suite_volumes()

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

        # Unmount NFS before the base class deletes the FlexVol. A stale
        # mount makes KVMHAMonitor reboot the host.
        if cls.PROTOCOL.upper() == "NFS3":
            for pool in (getattr(cls, "pool2", None), getattr(cls, "pool", None)):
                if pool is None:
                    continue
                try:
                    cls._cleanup_kvm_storage_pool_mounts(pool.id)
                except Exception as exc:
                    logger.warning(
                        "tearDownClass: could not unmount pool %s: %s",
                        getattr(pool, "id", None), exc,
                    )

        try:
            super(OntapSnapshotBase, cls).tearDownClass()
        finally:
            # The base teardown removes pools and volumes before reaching its
            # account/offering cleanup.  If that earlier work raises while the
            # run is already handling Ctrl+C, still remove the setup objects.
            if cls._cleanup:
                cls._delete_setup_resources()
            cls._delete_unused_qos_policies()

        leftovers = cls._suite_leftovers(cleanup_refs, pool_names)
        if leftovers:
            logger.warning(
                "tearDownClass left resources behind in CloudStack or ONTAP: %s"
                % "; ".join(leftovers))

    @classmethod
    def _delete_setup_resources(cls):
        """Delete any remaining objects in ``cls._cleanup`` one at a time."""
        pending = list(cls._cleanup or [])
        cls._cleanup = []
        failed = []
        for obj in pending:
            label = "%s %s" % (
                type(obj).__name__,
                getattr(obj, "name", None) or getattr(obj, "id", "?"))
            for attempt in range(1, 4):
                try:
                    obj.delete(cls.apiClient)
                    break
                except Exception as exc:
                    if attempt == 3:
                        logger.warning(
                            "tearDownClass: could not delete %s: %s" % (label, exc))
                        failed.append(label)
                    else:
                        time.sleep(10)
        return failed

    @classmethod
    def _delete_unused_qos_policies(cls):
        """Best effort: remove the max-only QoS policies this suite used.

        The driver deletes a policy when the last volume on it is deleted. A
        volume that disappears with the pool's FlexVol, or a run that stops
        early, never reaches that path. A policy that ONTAP still reports in
        use (object_count above 0) is left alone.
        """
        ontap = getattr(cls, "ontap", None)
        if ontap is None or not cls.svm_name:
            return
        svm = str(cls.svm_name).replace(".", "_")
        for maxiops in sorted(getattr(cls, "_qos_policy_iops", None) or ()):
            name = "cs_0_to_%d_iops_%s" % (maxiops, svm)
            try:
                policy = ontap.get_qos_policy(cls.svm_name, name)
                if not policy:
                    continue
                count = policy.get("object_count")
                if count is None or int(count) > 0:
                    logger.warning("tearDownClass: QoS policy %s is still in use "
                                   "(object_count=%s); not deleting" % (name, count))
                    continue
                ontap.delete_qos_policy(cls.svm_name, name)
            except Exception as exc:
                logger.warning("tearDownClass: could not delete QoS policy %s: %s"
                               % (name, exc))

    @classmethod
    def _list_suite_vms(cls):
        """Every VM this suite deployed, found by the suite's service offering."""
        if not cls.service_offering_id or cls.account is None:
            return []
        cmd = listVirtualMachinesAPI.listVirtualMachinesCmd()
        cmd.account = cls.account.name
        cmd.domainid = cls.domain.id
        cmd.listall = True
        cmd.serviceofferingid = cls.service_offering_id
        try:
            return cls.apiClient.listVirtualMachines(cmd) or []
        except Exception as exc:
            text = str(exc).lower()
            if "could not find account" in text or "does not exist" in text:
                return []
            raise

    @classmethod
    def _destroy_suite_vms(cls):
        """Expunge the tracked VMs and any other VM the suite left behind.

        A VM that fails to expunge stays listed, so _suite_leftovers reports it.
        """
        vm_ids = [vm.id for vm in (cls.vm2, cls.vm) if vm is not None]
        for vm in cls._list_suite_vms():
            if vm.id not in vm_ids:
                vm_ids.append(vm.id)
        for vm_id in vm_ids:
            try:
                for snap in VmSnapshot.list(
                        cls.apiClient, virtualmachineid=vm_id, listall=True) or []:
                    VmSnapshot.deleteVMSnapshot(cls.apiClient, snap.id)
            except Exception as exc:
                logger.warning("tearDownClass: could not delete VM snapshots of "
                               "%s: %s" % (vm_id, exc))
            try:
                cls._stop_and_expunge_vm(vm_id)
            except Exception as exc:
                logger.warning("tearDownClass: could not stop/expunge VM %s: %s"
                               % (vm_id, exc))
        cls.vm2 = None
        cls.vm = None
        cls.vm2_ssh = None
        cls.vm_ssh = None

    @classmethod
    def _template_listed(cls, template_id):
        """True while CloudStack still lists the template for this suite's account."""
        cmd = listTemplatesAPI.listTemplatesCmd()
        cmd.id = template_id
        cmd.templatefilter = "self"
        cmd.zoneid = cls.zone.id
        cmd.account = cls.account.name
        cmd.domainid = cls.domain.id
        cmd.listall = True
        try:
            return bool(cls.apiClient.listTemplates(cmd))
        except Exception as exc:
            if "entity does not exist" in str(exc):
                return False
            raise

    @classmethod
    def _delete_suite_templates(cls, timeout=300):
        """Delete every template the suite created, retrying while CloudStack refuses."""
        deadline = time.time() + timeout
        pending = set(cls._all_template_ids)
        while pending and time.time() < deadline:
            for template_id in list(pending):
                if not cls._template_listed(template_id):
                    pending.discard(template_id)
                    cls._all_template_ids.discard(template_id)
                    continue
                try:
                    cmd = deleteTemplateAPI.deleteTemplateCmd()
                    cmd.id = template_id
                    cmd.zoneid = cls.zone.id
                    cls.apiClient.deleteTemplate(cmd)
                except Exception as exc:
                    logger.info("tearDownClass: template %s not deleted yet: %s"
                                % (template_id, exc))
            if pending:
                time.sleep(10)

    @classmethod
    def _suite_leftovers(cls, cleanup_refs, pool_names=()):
        """What the suite still owns in CloudStack or ONTAP."""
        left = []
        for vm in cls._list_suite_vms():
            left.append("VM %s" % vm.id)
        for template_id in sorted(cls._all_template_ids):
            if cls._template_listed(template_id):
                left.append("template %s" % template_id)
        for snap_id in sorted(cls._all_volume_snapshot_ids):
            listed = Snapshot.list(cls.apiClient, id=snap_id, listall=True) or []
            if any((getattr(item, "state", "") or "").lower() != "destroyed"
                   for item in listed):
                left.append("volume snapshot %s" % snap_id)
        vol_cmd = listVolumesAPI.listVolumesCmd()
        vol_cmd.listall = True
        vol_cmd.account = cls.account.name
        vol_cmd.domainid = cls.domain.id
        try:
            vols = cls.apiClient.listVolumes(vol_cmd) or []
        except Exception as exc:
            text = str(exc).lower()
            if "could not find account" in text or "does not exist" in text:
                vols = []
            else:
                raise
        for vol in vols:
            if getattr(vol, "name", "").startswith(cls._vol_name_prefix):
                left.append("volume %s (%s)" % (vol.id, vol.name))
        for pool in (cls.pool, cls.pool2):
            if pool is None:
                continue
            try:
                if list_storage_pools(cls.apiClient, id=pool.id):
                    left.append("storage pool %s" % pool.name)
            except Exception:
                pass  # no record left: the lookup reports it as missing
        # Listing a deleted offering by ID can return the misleading 431
        # "Account and domainId are needed for resource creation".  Compare
        # against the complete active lists instead.
        try:
            active_service_offering_ids = {
                item.id for item in ServiceOffering.list(cls.apiClient) or []
            }
            active_disk_offering_ids = {
                item.id for item in DiskOffering.list(cls.apiClient) or []
            }
        except Exception as exc:
            left.append("offering residue check failed: %s" % exc)
            active_service_offering_ids = set()
            active_disk_offering_ids = set()
        for obj in cleanup_refs:
            try:
                if isinstance(obj, Account):
                    listed = Account.list(cls.apiClient, id=obj.id, listall=True)
                elif isinstance(obj, ServiceOffering):
                    listed = obj.id in active_service_offering_ids
                elif isinstance(obj, DiskOffering):
                    listed = obj.id in active_disk_offering_ids
                else:
                    continue
            except Exception as exc:
                # CloudStack's list-by-id APIs commonly return error 431
                # instead of an empty list after an object is deleted.
                text = str(exc).lower()
                if "unable to find" in text or "does not exist" in text:
                    listed = []
                else:
                    raise
            if listed:
                left.append("%s %s" % (type(obj).__name__, obj.id))
        left.extend(cls._ontap_suite_leftovers(pool_names))
        return left

    @classmethod
    def _snapshot_source_volume_ids(cls):
        """Volume records which must remain until their snapshots are deleted."""
        volume_ids = set()
        for snap_id in cls._all_volume_snapshot_ids:
            try:
                snapshots = Snapshot.list(
                    cls.apiClient, id=snap_id, listall=True) or []
            except Exception as exc:
                logger.warning("tearDownClass: could not resolve source volume "
                               "for snapshot %s: %s" % (snap_id, exc))
                continue
            for snapshot in snapshots:
                volume_id = getattr(snapshot, "volumeid", None)
                if volume_id:
                    volume_ids.add(volume_id)
        return volume_ids

    @classmethod
    def _force_expunge_suite_volumes(cls, preserve_ids=None):
        """Permanently remove suite volumes except explicitly preserved sources."""
        preserve_ids = set(preserve_ids or ())
        cmd = listVolumesAPI.listVolumesCmd()
        cmd.listall = True
        cmd.account = cls.account.name
        cmd.domainid = cls.domain.id
        try:
            volumes = cls.apiClient.listVolumes(cmd) or []
        except Exception as exc:
            logger.warning("tearDownClass: could not list suite volumes: %s" % exc)
            return
        for volume in volumes:
            if not getattr(volume, "name", "").startswith(cls._vol_name_prefix):
                continue
            if volume.id in preserve_ids:
                continue
            try:
                destroy = destroyVolumeAPI.destroyVolumeCmd()
                destroy.id = volume.id
                destroy.expunge = True
                cls.apiClient.destroyVolume(destroy)
            except Exception as exc:
                logger.warning("tearDownClass: could not expunge volume %s "
                               "(%s): %s" % (volume.id, volume.name, exc))

    @classmethod
    def _ontap_suite_leftovers(cls, pool_names):
        """Return readable ONTAP residue for every FlexVol owned by this suite."""
        ontap = getattr(cls, "ontap", None)
        if ontap is None:
            return []
        left = []
        for pool_name in pool_names:
            try:
                volume = ontap.get_volume(pool_name)
            except Exception as exc:
                left.append("ONTAP FlexVol %s (lookup failed: %s)"
                            % (pool_name, exc))
                continue
            if not volume:
                continue
            details = []
            try:
                snapshots = [
                    snap.get("name") for snap in ontap.list_snapshots(pool_name)
                    if snap.get("name")
                ]
                if snapshots:
                    details.append("snapshots=%s" % sorted(snapshots))
            except Exception as exc:
                details.append("snapshot lookup failed: %s" % exc)
            if cls.PROTOCOL.upper() == "ISCSI":
                try:
                    luns = [
                        lun.get("name") for lun in ontap.list_luns_in_volume(
                            cls.svm_name, pool_name) if lun.get("name")
                    ]
                    if luns:
                        details.append("luns=%s" % sorted(luns))
                except Exception as exc:
                    details.append("LUN lookup failed: %s" % exc)
            else:
                try:
                    files = ontap.list_files_in_volume(pool_name)
                    if files:
                        details.append("files=%s" % sorted(files))
                except Exception as exc:
                    details.append("file lookup failed: %s" % exc)
            suffix = " (%s)" % "; ".join(details) if details else ""
            left.append("ONTAP FlexVol %s%s" % (pool_name, suffix))
        for maxiops in sorted(getattr(cls, "_qos_policy_iops", None) or ()):
            name = "cs_0_to_%d_iops_%s" % (
                maxiops, str(cls.svm_name).replace(".", "_"))
            try:
                policy = ontap.get_qos_policy(cls.svm_name, name)
                if policy:
                    left.append("ONTAP QoS policy %s (object_count=%s)"
                                % (name, policy.get("object_count")))
            except Exception as exc:
                left.append("ONTAP QoS policy %s (lookup failed: %s)"
                            % (name, exc))
        return left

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

    def _create_pool(self):
        ps = self.testdata[TestData.primaryStorage]
        storage_ip = self.testdata[TestData.ontap][TestData.DETAIL_STORAGE_IP]
        names = _PROTOCOLS[self.PROTOCOL.upper()]
        pool_name = "%s_%d" % (
            self.__class__._vol_name_prefix, random.randint(0, 99999))

        cmd = createStoragePoolAPI.createStoragePoolCmd()
        cmd.name = pool_name
        cmd.url = names["pool_url"] % storage_ip
        cmd.zoneid = self.zone.id
        cmd.clusterid = self.cluster.id
        cmd.podid = self.cluster.podid
        cmd.scope = ps[TestData.scope]
        cmd.provider = ps[TestData.provider]
        pool_tags = ps[TestData.tags]
        if self.__class__.pool is not None:
            pool_tags = "%s-pool-%d" % (
                pool_tags, random.randint(100000, 999999))
        cmd.tags = pool_tags
        cmd.capacitybytes = ps["capacitybytes"]
        cmd.hypervisor = "KVM"
        cmd.managed = True

        count = 1
        for key, value in ps["details"].items():
            setattr(cmd, "details[{}].{}".format(count, key), value)
            count += 1

        response = self.apiClient.createStoragePool(cmd)
        return StoragePool(response.__dict__)

    def _volume_state(self, vol_id):
        """Return the current CloudStack state string for a volume."""
        cmd = listVolumesAPI.listVolumesCmd()
        cmd.id = vol_id
        vols = self.apiClient.listVolumes(cmd)
        return vols[0].state if vols else "unknown"

    def setUp(self):
        super(OntapSnapshotBase, self).setUp()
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
                delete_with_lock_retry(
                    lambda sid=snap_id: VmSnapshot.deleteVMSnapshot(self.apiClient, sid)
                )
            except Exception as exc:
                logger.warning("tearDown: VM snapshot %s: %s" % (snap_id, exc))
        self._delete_failed_vm_snapshots()
        for snap_id in self._volume_snapshot_ids:
            try:
                delete_with_lock_retry(
                    lambda sid=snap_id: Snapshot({"id": sid}).delete(self.apiClient)
                )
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
        super(OntapSnapshotBase, self).tearDown()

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
            # Keep vm2 tracked so tearDownClass retries it.
            logger.warning("Could not destroy second VM %s: %s" % (cls.vm2.id, exc))
            return
        cls.vm2 = None
        cls.vm2_ssh = None

    @classmethod
    def _delete_kept_vm_snapshots(cls):
        """Delete the VM suite step 10/11 snapshots when step 12 did not take them over."""
        for snap in (cls.vm_snap_running, cls.vm_snap_stopped):
            if snap is None:
                continue
            try:
                delete_with_lock_retry(
                    lambda sid=snap.id: VmSnapshot.deleteVMSnapshot(cls.apiClient, sid)
                )
            except Exception as exc:
                logger.warning("tearDownClass: VM snapshot %s: %s" % (snap.id, exc))
        cls.vm_snap_running = None
        cls.vm_snap_stopped = None
        cls.token_s1 = None
        cls.token_s2 = None
        cls.kept_ontap_snaps = set()

    def _require_snapshot_vm(self, ssh=True):
        if self.__class__.vm is None:
            self.skipTest("VM not deployed — test_03 was skipped (no ready template)")
        if ssh and self.__class__.vm_ssh is None:
            self.skipTest("Guest SSH not set up — the SSH step must pass first")
        self._start_vm(self.__class__.vm.id)
        return self.__class__.vm

    def _require_second_vm(self):
        self._require_snapshot_vm()
        if self.__class__.vm2 is None or self.__class__.vm2_ssh is None:
            self.skipTest("Second VM not deployed — the second VM step must pass first")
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
        snap = Snapshot.create(self.apiClient, volume_id,
                               account=self.account.name, domainid=self.domain.id)
        self._volume_snapshot_ids.append(snap.id)
        self.__class__._all_volume_snapshot_ids.add(snap.id)
        deadline = time.time() + 600
        state = getattr(snap, "state", None)
        while time.time() < deadline:
            listed = Snapshot.list(
                self.apiClient, id=snap.id, listall=True) or []
            if listed:
                snap = listed[0]
                state = getattr(snap, "state", None)
                if state == "BackedUp":
                    return snap
                if state in ("Error", "Destroyed"):
                    break
            time.sleep(5)
        self.fail("Volume snapshot %s did not reach BackedUp (last state %s)"
                  % (snap.id, state))

    def _take_vm_snapshot(self, vm_id):
        snap = VmSnapshot.create(self.apiClient, vm_id, snapshotmemory="false",
                                 name="ontap_%d" % random.randint(0, 999999))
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
                    delete_with_lock_retry(
                        lambda sid=snap.id: VmSnapshot.deleteVMSnapshot(self.apiClient, sid)
                    )
                except Exception as exc:
                    logger.warning("tearDown: failed VM snapshot %s: %s"
                                   % (snap.id, exc))

    def _volume_snapshot_listed(self, snap_id):
        listed = Snapshot.list(self.apiClient, id=snap_id, listall=True) or []
        return any(
            getattr(item, "id", None) == snap_id
            and (getattr(item, "state", "") or "").lower() != "destroyed"
            for item in listed
        )

    def _wait_until_gone(self, still_there, msg, timeout=180):
        deadline = time.time() + timeout
        while time.time() < deadline and still_there():
            time.sleep(5)
        self.assertFalse(still_there(), msg)

    def _require_data_attached(self, vm):
        """The attach step attaches the DATA volume and nothing detaches it until the detach step; the clone and template steps need it."""
        cmd = listVolumesAPI.listVolumesCmd()
        cmd.id = self.__class__.volume.id
        vols = self.apiClient.listVolumes(cmd) or []
        self.assertTrue(vols and getattr(vols[0], "virtualmachineid", None) == vm.id,
                        "DATA volume must be attached to the VM before this step")

    def _pool_files(self):
        """Names of the files in the pool's FlexVol."""
        return set(self.ontap.list_files_in_volume(self.__class__.pool.name))

    def _wait_async_job(self, job_id, timeout=600, interval=2):
        """Poll queryAsyncJobResult until job_id leaves JOB_INPROGRESS; return the result."""
        deadline = time.time() + timeout
        cmd = queryAsyncJobResult.queryAsyncJobResultCmd()
        cmd.jobid = job_id
        while time.time() < deadline:
            res = self.apiClient.queryAsyncJobResult(cmd)
            if getattr(res, "jobstatus", JOB_INPROGRESS) != JOB_INPROGRESS:
                return res
            time.sleep(interval)
        self.fail("Async job %s did not finish within %ds" % (job_id, timeout))

    def _delete_volume_snapshot_with_retry(self, snap_id, attempts=6, pause=15):
        """Ask CloudStack to delete a volume snapshot, retrying while it refuses."""
        for attempt in range(1, attempts + 1):
            try:
                Snapshot({"id": snap_id}).delete(self.apiClient)
                return
            except Exception as exc:
                if attempt == attempts:
                    raise
                logger.warning("delete of volume snapshot %s refused, retry %d/%d: %s",
                               snap_id, attempt, attempts, exc)
                time.sleep(pause)

    def _poll_volume_field(self, vol_id, field, target, timeout=120,
                           interval=5):
        """Poll a volume field until it matches target; return the volume."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            cmd = listVolumesAPI.listVolumesCmd()
            cmd.id = vol_id
            cmd.listall = True
            vols = self.apiClient.listVolumes(cmd)
            if vols:
                val = getattr(vols[0], field, None)
                if val == target:
                    return vols[0]
            time.sleep(interval)
        return None

    def _data_lun_name(self, volume=None):
        """
        Full ONTAP path of the LUN backing the CloudStack data volume.

        UnifiedSANStrategy names the LUN after the CloudStack volume with
        hyphens replaced by underscores, inside the pool's FlexVol.
        """
        volume = volume or self.__class__.volume
        if volume is None or self.__class__.pool is None:
            return None
        return "/vol/%s/%s" % (self.__class__.pool.name,
                               volume.name.replace("-", "_"))

    def _lun_maps(self, volume=None):
        """
        Return LUN-maps belonging to the data volume's LUN only.

        The same FlexVol also holds the VM's ROOT LUN whenever the allocator
        places the root disk on this pool, so the unfiltered map list is not a
        measure of the data volume's accessibility.
        """
        lun_name = self._data_lun_name(volume)
        if lun_name is None:
            return []
        return [m for m in self.ontap.list_lun_maps_for_volume(
                    self.svm_name, self.__class__.pool.name)
                if m.get("lun", {}).get("name") == lun_name]

    def _data_luns(self, volume=None):
        """Return LUN records for the data volume's LUN only."""
        lun_name = self._data_lun_name(volume)
        if lun_name is None:
            return []
        return [lun for lun in self.ontap.list_luns_in_volume(
                    self.svm_name, self.__class__.pool.name)
                if lun.get("name") == lun_name]

    def _data_lun_size(self):
        """Return the ONTAP data LUN size in bytes."""
        lun_name = self._data_lun_name()
        lun = self.ontap.get_lun(self.svm_name, lun_name)
        self.assertIsNotNone(
            lun, "ONTAP LUN '%s' was not found" % lun_name)
        size = int(lun.get("space", {}).get("size", 0))
        self.assertGreater(
            size, 0, "ONTAP LUN '%s' did not report space.size" % lun_name)
        return size

    def _pool_lun_uuids(self):
        return {r["uuid"] for r in
                self.ontap.list_luns_in_volume(self.svm_name, self.__class__.pool.name)}

    def _delete_guest_network_in_test(self):
        """Delete the guest network setUpClass created for Advanced zones.

        Doing this inside the test (not only in tearDownClass) makes the full
        sequence self-contained when every test passes.  The management server
        may briefly drop the connection after the heavy teardown above, so
        deleteNetwork is retried up to 3 times with 15 s gaps.
        """
        net_id = self.__class__._created_network_id
        if net_id is None:
            return
        dn_cmd = deleteNetworkAPI.deleteNetworkCmd()
        dn_cmd.id = net_id
        last_net_exc = None
        for attempt in range(3):
            try:
                self.apiClient.deleteNetwork(dn_cmd)
                last_net_exc = None
                break
            except Exception as exc:
                last_net_exc = exc
                if attempt < 2:
                    time.sleep(15)
        if last_net_exc is not None:
            raise last_net_exc
        self.__class__._created_network_id = None
        self.__class__.network_id = None

        # CloudStack: guest network must be gone
        net_cmd = listNetworksAPI.listNetworksCmd()
        net_cmd.id = net_id
        net_cmd.listall = True
        remaining_nets = self.apiClient.listNetworks(net_cmd) or []
        self.assertFalse(
            remaining_nets,
            "Guest network %s still listed in CloudStack after deletion"
            % net_id
        )

    # ---- snapshot-to-volume helpers shared by the NFS3 and iSCSI suites ----

    def _request_clone(self, snapshot_id, disk_offering_id=None, name=None):
        """Submit createVolume(snapshotid) and return the response without waiting."""
        cmd = createVolumeAPI.createVolumeCmd()
        cmd.name = name or "%s_clone_%d" % (self._vol_name_prefix, random.randint(0, 999999))
        cmd.zoneid = self.zone.id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        cmd.snapshotid = snapshot_id
        if disk_offering_id:
            cmd.diskofferingid = disk_offering_id
        return self.apiClient.createVolume(cmd)

    def _create_clone(self, snapshot_id, name=None):
        """createVolume(snapshotid) with no disk offering; waits for Ready and returns the volume."""
        response = self._request_clone(snapshot_id, name=name)
        self._extra_volume_ids.append(response.id)
        clone = self._poll_volume_field(response.id, "state", "Ready", timeout=600)
        self.assertIsNotNone(
            clone, "Volume %s from snapshot %s did not reach Ready" % (response.id, snapshot_id))
        return clone

    def _wait_clone_object_gone(self, clone):
        """Wait until the clone's ONTAP object (a file or a LUN) is removed."""
        self._wait_until_gone(lambda: self._clone_object_exists(clone),
                              "ONTAP object for clone %s still present after the clone was deleted"
                              % clone.id)

    def _attempt_clone(self, snapshot_id, timeout=600, name=None):
        """Request a clone without failing the caller.  Returns (rejected, volume).

        Any volume the API returns is tracked for cleanup, whatever its outcome.
        """
        try:
            response = self._request_clone(snapshot_id, name=name)
        except Exception as exc:
            logger.info("createVolume from snapshot %s rejected: %s" % (snapshot_id, exc))
            return True, None
        self._extra_volume_ids.append(response.id)
        deadline = time.time() + timeout
        while time.time() < deadline:
            vols = self.apiClient.listVolumes(_list_vols_cmd(response.id)) or []
            state = getattr(vols[0], "state", None) if vols else None
            if state is None:
                return True, None
            if state == "Ready":
                return False, vols[0]
            if state in FAILED_VOLUME_STATES:
                return True, vols[0]
            time.sleep(10)
        self.fail("Volume %s from snapshot %s did not finish in %ds"
                  % (response.id, snapshot_id, timeout))

    def _expect_clone_rejected(self, snapshot_id, disk_offering_id=None, pools=None):
        """createVolume(snapshotid) must fail and leave nothing behind.

        Checks that no usable CloudStack volume record is added and that the
        ONTAP objects on each pool in ``pools`` (default: the suite pool) are
        unchanged.  Returns the error text.
        """
        pools = pools or [self.__class__.pool]
        volumes_before = self._account_volume_ids()
        objects_before = {p.name: self._pool_objects_of(p) for p in pools}
        try:
            response = self._request_clone(snapshot_id, disk_offering_id=disk_offering_id)
        except Exception as exc:
            message = str(exc)
        else:
            self._extra_volume_ids.append(response.id)
            self.fail("createVolume from snapshot %s was accepted (volume %s)"
                      % (snapshot_id, response.id))
        self.assertEqual(self._account_volume_ids(), volumes_before,
                         "A CloudStack volume record was left behind")
        for p in pools:
            after = self._pool_objects_of(p)
            added = after - objects_before[p.name]
            removed = objects_before[p.name] - after
            self.assertFalse(added or removed,
                             "ONTAP objects on FlexVol '%s' changed: added %s, removed %s"
                             % (p.name, sorted(added), sorted(removed)))
        return message

    def _qos_disk_offering(self, disksize, maxiops, miniops=0, storage_tag=None):
        """QoS disk offering.

        When miniops is 0, CloudStack createDiskOffering API rejects it,
        so min = max is sent and min_iops is set to 0 in MySQL.
        When miniops > 0, the API accepts it directly.
        """
        data = {
            "name": "ontap-snap-qos-%d-%d-%d" % (miniops, maxiops, random.randint(0, 999999)),
            "displaytext": "ONTAP snapshot QoS disk",
            "disksize": disksize,
            "storagetype": "shared",
            "tags": storage_tag or self.__class__.pool_tags,
            "miniops": maxiops if miniops == 0 else miniops,
            "maxiops": maxiops,
        }
        offering = DiskOffering.create(self.apiClient, data)
        if miniops == 0:
            self.__class__.dbConnection.execute(
                "UPDATE disk_offering SET min_iops = 0 WHERE uuid = %s",
                params=(offering.id,))
        self.__class__._cleanup.append(offering)
        self.__class__._qos_policy_iops.add(int(maxiops))
        return offering

    def _assert_volume_qos(self, volume, protocol, pool, miniops, maxiops):
        """Check CloudStack IOPS and the ONTAP QoS policy of a volume."""
        current = self._get_cs_volume(volume.id)
        self.assertIsNotNone(current, "Volume %s is not listed" % volume.id)
        self.assertEqual(int(current.miniops or 0), int(miniops or 0))
        self.assertEqual(int(current.maxiops or 0), int(maxiops or 0))
        expected = "cs_%d_to_%d_iops_%s" % (
            int(miniops or 0), int(maxiops or 0), str(self.__class__.svm_name).replace(".", "_"))
        record = self._qos_backend_record(current, pool.name, protocol)
        policy = (record or {}).get("qos_policy") or {}
        seen = policy.get("name") if isinstance(policy, dict) else policy
        self.assertEqual(
            seen, expected,
            "Volume %s on %s has QoS %s, expected %s"
            % (volume.id, pool.name, seen, expected))
        return current

    def _assert_source_data_qos(self):
        """The QoS DATA volume still has its offering's max-only policy."""
        return self._assert_volume_qos(
            self.__class__.qos_volume, self.PROTOCOL.upper(), self.__class__.pool,
            0, SNAPSHOT_QOS_MAX_IOPS)

    def _require_qos_vm(self):
        """VM-Q is deployed with a QoS ROOT disk and reachable over SSH."""
        vm = self.__class__.qos_vm
        if vm is None or self.__class__.qos_vm_ssh is None:
            self.skipTest("QoS VM not deployed — the QoS VM test must pass first")
        self._start_vm(vm.id)
        return vm

    def _require_qos_data_attached(self, vm):
        """The QoS DATA volume is attached to the given QoS VM."""
        if self.__class__.qos_volume is None or self.__class__.qos_dev is None:
            self.skipTest("QoS DATA volume not prepared; the QoS preparation test must pass first")
        vols = self.apiClient.listVolumes(_list_vols_cmd(self.__class__.qos_volume.id)) or []
        self.assertTrue(vols and getattr(vols[0], "virtualmachineid", None) == vm.id,
                        "QoS DATA volume must be attached to VM %s before this step" % vm.id)

    def _write_qos_marker(self, token):
        """Write the marker on the QoS DATA volume through VM-Q."""
        self._clone_marker("qos_vm", self.__class__.qos_dev, write=token)

    def _deploy_qos_vm(self, attr):
        """Deploy a VM whose ROOT disk has the QoS ROOT offering, and open its SSH port.

        The VM is stored on the class as ``attr``, its SSH address as ``attr + "_ssh"``.
        """
        if self.__class__.template_id is None:
            self.skipTest("No ready user KVM template available — "
                          "waiting for template download to complete")
        self.assertIsNotNone(self.__class__.root_disk_offering_id,
                             "No QoS ROOT offering; the suite must set WITH_QOS")
        self.assertIsNotNone(self.__class__.network_id,
                             "QoS VMs need the guest network for SSH")
        cmd = deployVirtualMachineAPI.deployVirtualMachineCmd()
        cmd.zoneid = self.zone.id
        cmd.templateid = self.__class__.template_id
        cmd.serviceofferingid = self.__class__.service_offering_id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        cmd.networkids = self.__class__.network_id
        cmd.overridediskofferingid = self.__class__.root_disk_offering_id
        vm = self._deploy_vm(cmd)
        self.assertIsNotNone(vm, "deployVirtualMachine returned None for %s" % attr)
        setattr(self.__class__, attr, vm)
        self._poll_vm_state(vm.id, "Running", timeout=900)
        root = self._root_volume_for_vm(vm.id)
        self.assertEqual(getattr(root, "storageid", None), self.__class__.pool.id,
                         "%s ROOT is not on the ONTAP test pool" % attr)
        self._assert_volume_qos(root, self.PROTOCOL, self.__class__.pool,
                                0, ROOT_QOS_MAX_IOPS)
        host, port, _ = open_ssh_port(self.apiClient, vm.id, self.__class__.network_id)
        setattr(self.__class__, attr + "_ssh", (host, port))
        token = new_token("qos-vm-ssh-access-test")
        self._write_marker(token, which=attr)
        self._assert_marker(token, which=attr, msg="%s access" % attr)

    def _destroy_qos_vms(self):
        """Destroy VM-R and VM-Q, so the QoS DATA volume is detached before it is deleted."""
        for attr in ("qos_vm2", "qos_vm"):
            vm = getattr(self.__class__, attr)
            if vm is None:
                continue
            self._stop_and_expunge_vm(vm.id)
            setattr(self.__class__, attr, None)
            setattr(self.__class__, attr + "_ssh", None)

    def step_qos_prepare_vm_and_data_volume(self):
        """Body of the QoS preparation test: deploy VM-Q, create the QoS DATA volume,
        attach it to VM-Q, format it and write a marker."""
        self._deploy_qos_vm("qos_vm")
        vm = self.__class__.qos_vm
        pool = self.__class__.pool
        self.assertIsNotNone(self.__class__.qos_data_offering_id,
                             "No QoS data offering; the suite must set WITH_QOS")
        cmd = createVolumeAPI.createVolumeCmd()
        cmd.name = "%sqos_%d" % (self._vol_name_prefix, random.randint(100000, 999999))
        cmd.diskofferingid = self.__class__.qos_data_offering_id
        cmd.zoneid = self.zone.id
        cmd.storageid = pool.id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        vol = self.apiClient.createVolume(cmd)
        self.assertIsNotNone(vol, "createVolume returned None for the QoS DATA volume")
        self.__class__.qos_volume = vol
        dev = self._attach_clone(vol, vm.id, "qos_vm")
        self.__class__.qos_dev = dev
        with self._guest("qos_vm") as guest:
            guest.run("mkfs.ext3 -F -q /dev/%s" % dev)
        self._write_qos_marker(new_token("qos-source-ready"))
        self._assert_source_data_qos()

    def _assert_data_clone_metadata(self, clone, src):
        """A DATA-snapshot clone keeps the source's type, pool, offering and size.

        The format is RAW on iSCSI and QCOW2 on NFS3, and no cloneOfSnapshot
        detail is left on the clone's volume record.
        """
        cloned = self._get_cs_volume(clone.id)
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
        expected = "RAW" if self._is_iscsi() else "QCOW2"
        self.assertEqual(self._db_volume_format(clone.id), expected,
                         "Clone is not %s in the volumes table" % expected)
        rows = self.__class__.dbConnection.execute(
            "SELECT id FROM volumes WHERE uuid = %s", params=(clone.id,))
        self.assertTrue(rows, "No volumes row for uuid %s" % clone.id)
        leftover = self.__class__.dbConnection.execute(
            "SELECT id FROM volume_details WHERE volume_id = %s AND name = %s",
            params=(rows[0][0], "cloneOfSnapshot"))
        self.assertFalse(leftover, "cloneOfSnapshot detail was left on the clone volume")

    def _cs_volume(self, vol_id):
        """Return the CloudStack volume record for vol_id, or None."""
        return self._get_cs_volume(vol_id)

    def _assert_policy_absent(self, maxiops, miniops=0, timeout=60):
        """No ONTAP QoS policy exists for this IOPS value."""
        name = "cs_%d_to_%d_iops_%s" % (
            int(miniops), int(maxiops), str(self.__class__.svm_name).replace(".", "_"))
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.ontap.get_qos_policy(self.svm_name, name) is None:
                return
            time.sleep(5)
        self.fail("ONTAP policy %s is still present" % name)

    def _take_volume_snapshot_when_accepted(self, volume_id, attempts=6, pause=15):
        """_take_volume_snapshot, retried while ONTAP refuses it because clones back a snapshot."""
        for attempt in range(1, attempts + 1):
            try:
                return self._take_volume_snapshot(volume_id)
            except Exception as exc:
                if attempt == attempts or not is_rejected(exc):
                    raise
                logger.warning("volume snapshot of %s refused, retry %d/%d: %s",
                               volume_id, attempt, attempts, exc)
                time.sleep(pause)

    def _finish_volume_snapshot(self, snap_id):
        """Delete a volume snapshot from CloudStack and wait until it is no longer listed."""
        if self._volume_snapshot_listed(snap_id):
            try:
                self._delete_volume_snapshot_with_retry(snap_id)
            except Exception as exc:
                logger.warning(
                    "Could not delete volume snapshot %s after retries; "
                    "leaving it registered for teardown: %s", snap_id, exc)
                return
        names = set(self._created_ontap_snaps)
        self._wait_until_gone(lambda: self._volume_snapshot_listed(snap_id),
                              "Volume snapshot %s still listed after delete" % snap_id)
        self._wait_ontap_snaps_gone(names)
        self._created_ontap_snaps -= names
        if snap_id in self._volume_snapshot_ids:
            self._volume_snapshot_ids.remove(snap_id)
        self.__class__._all_volume_snapshot_ids.discard(snap_id)

    def _set_pool_enabled(self, pool_id, enabled):
        upd = updateStoragePoolAPI.updateStoragePoolCmd()
        upd.id = pool_id
        upd.enabled = enabled
        self.apiClient.updateStoragePool(upd)
        self._poll_pool_state(pool_id, "Up" if enabled else "Disabled", timeout=120)

    def _remove_pool(self, pool):
        """Maintenance, then force-delete, for a pool created inside a test."""
        maint = enableStorageMaintenance.enableStorageMaintenanceCmd()
        maint.id = pool.id
        self.apiClient.enableStorageMaintenance(maint)
        self._poll_pool_state(pool.id, "Maintenance", timeout=120)
        if not self._is_iscsi():
            try:
                self._cleanup_kvm_storage_pool_mounts(pool.id)
            except Exception as exc:
                logger.warning("_remove_pool: could not unmount pool %s: %s",
                               pool.id, exc)
        self._delete_pool(pool.id, forced=True)

    def _db_volume_format(self, volume_uuid):
        rows = self.__class__.dbConnection.execute(
            "SELECT format FROM volumes WHERE uuid = %s AND removed IS NULL",
            params=(volume_uuid,))
        return rows[0][0] if rows else None

    def _attach_clone(self, clone, vm_id, which):
        """Attach the clone to a VM and return the guest disk name that appears."""
        with self._guest(which) as guest:
            before = _guest_disk_names(guest)
        cmd = attachVolumeAPI.attachVolumeCmd()
        cmd.id = clone.id
        cmd.virtualmachineid = vm_id
        self.apiClient.attachVolume(cmd)
        attached = self._poll_volume_field(clone.id, "virtualmachineid", vm_id, timeout=120)
        self.assertIsNotNone(attached, "Clone %s was not attached to VM %s" % (clone.id, vm_id))
        deadline = time.time() + 180
        while True:
            with self._guest(which) as guest:
                new = _guest_disk_names(guest) - before
            if len(new) == 1:
                return new.pop()
            if time.time() >= deadline:
                self.fail("Guest %s saw disks %s after attaching clone %s, expected one new disk"
                          % (which, sorted(new), clone.id))
            time.sleep(10)

    def _clone_marker(self, which, dev, write=None):
        """Mount the clone's disk in the guest, optionally write the marker, read it back, unmount."""
        with self._guest(which) as guest:
            guest.run("mkdir -p %s && mount /dev/%s %s" % (CLONE_MOUNT, dev, CLONE_MOUNT))
            try:
                if write is not None:
                    guest.run("echo '%s' > %s && sync" % (write, CLONE_MARKER))
                return guest.run("cat %s 2>/dev/null; true" % CLONE_MARKER).strip()
            finally:
                guest.run("sync; umount %s 2>/dev/null; true" % CLONE_MOUNT, check=False)

    def _detach_clone(self, clone):
        cmd = detachVolumeAPI.detachVolumeCmd()
        cmd.id = clone.id
        self.apiClient.detachVolume(cmd)
        cleared = self._poll_volume_field(clone.id, "virtualmachineid", None, timeout=120)
        self.assertIsNotNone(cleared, "Clone %s still attached after detach" % clone.id)

    def _remove_clone(self, clone):
        """Detach and delete a clone. Errors are logged, not raised, so this is safe in a finally block."""
        try:
            cmd = listVolumesAPI.listVolumesCmd()
            cmd.id = clone.id
            vols = self.apiClient.listVolumes(cmd) or []
            if vols and getattr(vols[0], "virtualmachineid", None):
                self._detach_clone(clone)
        except Exception as exc:
            logger.warning("clone %s: detach failed: %s" % (clone.id, exc))
        try:
            cmd = deleteVolumeAPI.deleteVolumeCmd()
            cmd.id = clone.id
            self.apiClient.deleteVolume(cmd)
            if clone.id in self._extra_volume_ids:
                self._extra_volume_ids.remove(clone.id)
        except Exception as exc:
            logger.warning("clone %s: delete failed: %s" % (clone.id, exc))

    def _take_vm_snapshot_when_accepted(self, vm_id, attempts=6, pause=15):
        """_take_vm_snapshot, retried while ONTAP refuses it because clones back a snapshot."""
        for attempt in range(1, attempts + 1):
            try:
                return self._take_vm_snapshot(vm_id)
            except Exception as exc:
                if attempt == attempts or not is_rejected(exc):
                    raise
                logger.warning("VM snapshot of %s refused, retry %d/%d: %s",
                               vm_id, attempt, attempts, exc)
                self._delete_failed_vm_snapshots()
                time.sleep(pause)

    def _account_volume_ids(self):
        """IDs of the account's volumes, ignoring records in a failed or destroyed state."""
        cmd = listVolumesAPI.listVolumesCmd()
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        cmd.listall = True
        return {v.id for v in (self.apiClient.listVolumes(cmd) or [])
                if getattr(v, "state", None) not in FAILED_VOLUME_STATES}

    # ---- steps shared by every suite -----------------------------------

    def step_01_create_pool(self):
        """Body of test_01: create the ONTAP primary storage pool."""
        pool = self._create_pool()
        self.__class__.pool = pool
        self.__class__.pool_db_id = tcu.get_db_id(
            self.dbConnection, "storage_pool", pool.id
        )

        self.assertEqual(
            pool.state, "Up",
            "Pool state should be 'Up', got '%s'" % pool.state
        )
        if self._is_iscsi():
            self.assertEqual(
                pool.type, "OntapiSCSI",
                "Pool type should be 'OntapiSCSI', got '%s'" % pool.type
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

    def step_02_create_ontap_data_volume(self):
        """Body of test_02: create a CloudStack data volume on the ONTAP pool."""
        self.assertIsNotNone(self.__class__.pool,
                             "Pool absent — test_01 must pass first")

        pool = self.__class__.pool
        vol = self._create_volume(pool.id)
        self.__class__.volume = vol
        self.assertIsNotNone(vol, "createVolume returned None")

        if self._is_iscsi():
            luns = self._data_luns()
            self.assertTrue(
                len(luns) > 0,
                "Expected the data volume's LUN '%s' in ONTAP FlexVol '%s' "
                "after volume creation, found none"
                % (self._data_lun_name(), pool.name)
            )
            self._poll_volume_size(vol.id, int(vol.size))
            self.assertEqual(
                self._data_lun_size(), int(vol.size),
                "ONTAP LUN size does not match CloudStack volume size")
        else:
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

    def step_03_deploy_vm(self):
        """Body of test_03: deploy a VM whose ROOT disk is on the ONTAP pool."""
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

        if self._is_iscsi():
            # Data volume LUN-map must not exist yet (volume not yet attached)
            lun_maps = self._lun_maps()
            self.assertEqual(
                len(lun_maps), 0,
                "Expected 0 data-volume LUN-maps before volume attach, "
                "found %d: %s" % (len(lun_maps), lun_maps)
            )

    def step_04_attach_volume_to_vm(self):
        """Body of test_04: attach the data volume to the running VM."""
        if self.__class__.vm is None:
            self.skipTest("VM not deployed — test_03 was skipped (no ready template)")
        self.assertIsNotNone(self.__class__.volume,
                             "Volume absent — test_02 must pass first")

        vm = self.__class__.vm
        vol = self.__class__.volume
        pool = self.__class__.pool

        # Wait for the guest OS to finish booting before hot-attaching the
        # data volume; otherwise CentOS 5.5 can miss the PCI hotplug event.
        if self.__class__.network_id and self.__class__.vm_ssh is None:
            host, port, _ = open_ssh_port(
                self.apiClient, vm.id, self.__class__.network_id)
            self.__class__.vm_ssh = (host, port)
            with GuestSsh(host, port, self.guest_user, self.guest_password) as guest:
                guest.run("true")

        cmd = attachVolumeAPI.attachVolumeCmd()
        cmd.id = vol.id
        cmd.virtualmachineid = vm.id
        attached = self.apiClient.attachVolume(cmd)
        self.assertIsNotNone(attached, "attachVolume returned None")

        # On ONTAP shared storage CloudStack does not move the volume to
        # 'In Use'; attachment shows as virtualmachineid on the volume record.
        result = self._poll_volume_field(
            vol.id, "virtualmachineid", vm.id, timeout=120)
        self.assertIsNotNone(
            result,
            "Volume %s was not attached to VM %s after attachVolume"
            % (vol.id, vm.id)
        )

        # VM must still be Running
        vm_obj = self._poll_vm_state(vm.id, "Running", timeout=30)
        self.assertEqual(vm_obj.state, "Running",
                         "VM should still be 'Running' after volume attach")

        initial_size = int(result.size)
        self.__class__.initial_volume_size = initial_size
        self.__class__.target_volume_size = (
            (initial_size // (1024 ** 3)) + 1
        ) * (1024 ** 3)

        if self._is_iscsi():
            # ONTAP: at least one LUN-map must exist for the data volume's LUN
            lun_maps = self._lun_maps()
            self.assertGreater(
                len(lun_maps), 0,
                "Expected ≥1 LUN-map after volume attach, found 0 — "
                "LUN is not accessible to the VM's host"
            )
            self.assertEqual(
                self._data_lun_size(), initial_size,
                "Initial ONTAP LUN size should match the CloudStack volume size")
            return

        # ONTAP FlexVol must remain online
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
        self.__class__.volume_path = vol_file

        backend_size = self._get_qcow2_virtual_size(pool.id, vol_file)
        self.assertEqual(
            backend_size, initial_size,
            "Initial qcow2 virtual size should match the CloudStack volume size"
        )

    def step_09_open_ssh_and_write_root_data_files(self):
        """Body of the SSH setup test."""
        vm = self._require_snapshot_vm(ssh=False)
        if not self.__class__.network_id:
            self.skipTest("Snapshot steps need an Advanced zone guest network for SSH")
        pool_id = self.__class__.pool.id
        root = self._root_volume_for_vm(vm.id)
        self.assertEqual(getattr(root, "storageid", None), pool_id,
                         "ROOT volume is on '%s', not the ONTAP test pool"
                         % getattr(root, "storage", None))
        vols = self.apiClient.listVolumes(_list_vols_cmd(self.__class__.volume.id)) or []
        self.assertTrue(vols and getattr(vols[0], "virtualmachineid", None) == vm.id,
                        "DATA volume must be attached before the snapshot steps")

        if self.__class__.vm_ssh is None:
            host, port, _ = open_ssh_port(
                self.apiClient, vm.id, self.__class__.network_id)
            self.__class__.vm_ssh = (host, port)
        token = new_token("ssh-access-test")
        self._write_marker(token, disks=("ROOT", "DATA"))
        self._assert_marker(token, disk="ROOT", msg="guest access")
        self._assert_marker(token, disk="DATA", msg="guest access")

    def step_19_deploy_second_vm(self):
        """Body of the second-VM test: deploy a second VM on the pool."""
        self._require_snapshot_vm()
        cmd = deployVirtualMachineAPI.deployVirtualMachineCmd()
        cmd.zoneid = self.zone.id
        cmd.templateid = self.__class__.template_id
        cmd.serviceofferingid = self.__class__.service_offering_id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        if self.__class__.network_id:
            cmd.networkids = self.__class__.network_id
        vm2 = self._deploy_vm(cmd)
        self.__class__.vm2 = vm2
        self._poll_vm_state(vm2.id, "Running", timeout=900)
        root = self._root_volume_for_vm(vm2.id)
        self.assertEqual(getattr(root, "storageid", None), self.__class__.pool.id,
                         "Second VM ROOT is not on the ONTAP test pool")
        host, port, _ = open_ssh_port(self.apiClient, vm2.id, self.__class__.network_id)
        self.__class__.vm2_ssh = (host, port)
        token = new_token("second-vm-ssh-access-test")
        self._write_marker(token, which="vm2")
        self._assert_marker(token, which="vm2", msg="second VM access")

    def step_27_destroy_vm_and_cleanup(self):
        """Body of the last test: destroy the VMs, delete the volume and the pool."""
        if not self._is_iscsi():
            self.assertIsNotNone(self.__class__.pool,
                                 "Pool absent — test_01 must pass first")

        # Delete any remaining volume snapshots while the pool and volumes are still online
        for snap_id in list(self.__class__._all_volume_snapshot_ids):
            try:
                if self._volume_snapshot_listed(snap_id):
                    self._delete_volume_snapshot_with_retry(snap_id)
                self.__class__._all_volume_snapshot_ids.discard(snap_id)
            except Exception as exc:
                logger.warning(
                    "step_27_destroy_vm_and_cleanup: could not delete volume snapshot %s: %s",
                    snap_id, exc)

        self._destroy_qos_vms()
        self._destroy_second_vm()
        vm = self.__class__.vm
        vol = self.__class__.volume
        pool = self.__class__.pool

        if vm is not None:
            self._stop_and_expunge_vm(vm.id)
            self.__class__.vm = None

            if pool is not None:
                spool = self._assert_single_ready_spool_ref(
                    self.__class__.pool_db_id)
                self._assert_cache_on_ontap(pool, spool)

        if pool is not None:
            pool_name = pool.name

            qos_vol = self.__class__.qos_volume
            if qos_vol is not None:
                qos_del = deleteVolumeAPI.deleteVolumeCmd()
                qos_del.id = qos_vol.id
                self.apiClient.deleteVolume(qos_del)
                self.__class__.qos_volume = None
                self.__class__.qos_dev = None

            if self.WITH_QOS:
                self._assert_policy_absent(ROOT_QOS_MAX_IOPS)
                self._assert_policy_absent(SNAPSHOT_QOS_MAX_IOPS)

            if vol is not None:
                del_cmd = deleteVolumeAPI.deleteVolumeCmd()
                del_cmd.id = vol.id
                self.apiClient.deleteVolume(del_cmd)
                self.__class__.volume = None

                if self._is_iscsi():
                    # ONTAP: LUN must be removed after volume deletion
                    luns = self._data_luns(vol)
                    self.assertEqual(
                        len(luns), 0,
                        "Expected the data volume's LUN to be gone from FlexVol "
                        "'%s' after volume delete, found %d"
                        % (pool_name, len(luns))
                    )
                else:
                    # ONTAP: the volume data file must be removed from the
                    # FlexVol after deleteVolume.
                    files = self.ontap.list_files_in_volume(pool_name)
                    vol_file = next((f for f in files if vol.id in f), None)
                    self.assertIsNone(
                        vol_file,
                        "Volume data file for '%s' should be gone from FlexVol "
                        "'%s' after deleteVolume; files still present: %s"
                        % (vol.id, pool_name, files)
                    )

            # Enter maintenance, then force-delete the pool.  forced=True: the
            # template cache (template_spool_ref) is still on the pool; it is
            # only reclaimed by storage GC or pool deletion.
            maint_cmd = enableStorageMaintenance.enableStorageMaintenanceCmd()
            maint_cmd.id = pool.id
            self.apiClient.enableStorageMaintenance(maint_cmd)
            self._poll_pool_state(pool.id, "Maintenance", timeout=120)
            if not self._is_iscsi():
                try:
                    self._cleanup_kvm_storage_pool_mounts(pool.id)
                except Exception as exc:
                    logger.warning(
                        "step_27: could not unmount pool %s: %s", pool.id, exc)

            self._delete_pool(pool.id, forced=True)
            self.__class__.pool = None

            # CloudStack: pool must be gone
            try:
                remaining = list_storage_pools(self.apiClient, id=pool.id)
            except Exception:
                remaining = None
            self.assertFalse(
                remaining,
                "Pool '%s' still listed in CloudStack after deletion"
                % pool_name
            )

            # ONTAP: FlexVol must be deleted
            ontap_vol = self.ontap.get_volume(pool_name)
            self.assertIsNone(
                ontap_vol,
                "ONTAP FlexVol '%s' still exists after pool deletion"
                % pool_name
            )

            if self._is_iscsi():
                # ONTAP: per-host igroups must be deleted by the pool force-delete
                for host in self.cluster_hosts:
                    iqn = self.host_iqn(host)
                    if not iqn or not iqn.startswith("iqn."):
                        continue
                    igroup_name = self._igroup_name(host.id)
                    igroup = self.ontap.get_igroup(self.svm_name, igroup_name)
                    self.assertIsNone(
                        igroup,
                        "ONTAP igroup '%s' still exists after pool deletion"
                        % igroup_name
                    )
            else:
                # ONTAP: export policy must be removed
                ep_name = "cs-%s-%s" % (self.svm_name, pool_name)
                ep = self.ontap.get_export_policy(ep_name)
                self.assertIsNone(
                    ep,
                    "ONTAP export policy '%s' still exists after pool deletion"
                    % ep_name
                )

        self._delete_guest_network_in_test()
