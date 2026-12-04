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
QoS offering coverage for a NetApp ONTAP NFS3 primary pool.

Disk offerings cover no IOPS, max only, min and max, min only, custom
size, custom IOPS, thin/sparse/fat, a shared policy, and resize. Compute
offerings cover a fixed offering, an offering that carries its own IOPS,
one bound to a disk offering, a strict offering, a custom offering, and
custom IOPS supplied at deploy. Root and data disks are also checked
together.

Minimum IOPS run on AFF. On FAS those creates are rejected and no QoS
policy is left behind. Each test removes its CloudStack volumes and VMs,
then the ONTAP file and any unused QoS policy. tearDownClass unmounts the
pool, then force-deletes the pool, the FlexVol, and the export policy.

Workflow:
  01  Fixed disk, no IOPS
  02  Fixed disk, maximum IOPS only
  03  Fixed disk, minimum and maximum IOPS
  04  Fixed disk, minimum IOPS only
  05  Custom-size disk with fixed IOPS
  06  Custom IOPS, maximum only
  07  Custom IOPS, minimum and maximum
  08  Custom size and custom IOPS
  09  Thin, sparse, and fat disks keep maximum IOPS
  10  Two volumes share one policy until the last delete
  11  Resize onto a disk offering with a higher maximum
  12  Resize onto a disk offering without IOPS
  13  Reject a disk offering whose minimum exceeds its maximum
  14  Reject a disk offering whose minimum is zero
  15  Reject custom IOPS whose minimum exceeds the maximum
  16  Reject a minimum that exceeds the pool IOPS capacity
  17  Fixed compute offering with an override QoS disk
  18  Compute offering that carries its own maximum IOPS
  19  Compute offering bound to a QoS disk
  20  Strict compute offering rejects a different override disk
  21  Custom compute offering with a bound QoS disk
  22  Custom compute offering with a custom-size, custom-IOPS root disk
  23  Compute offering with custom IOPS supplied at deploy
  24  Root disk without IOPS and a data disk with IOPS
  25  Root and data disks use different policies
  26  Hypervisor rate limits do not create an ONTAP policy
  27  Constrained custom compute with a fixed-IOPS root disk
  28  Constrained custom compute with custom IOPS at deploy
  29  Rejected resize keeps the original policy and IOPS

Prerequisites:
  - CloudStack management server with the NetApp ONTAP plugin deployed
  - KVM cluster and a ready KVM template for the compute-offering cases
  - ONTAP SVM with NFS enabled
  - ontap.cfg populated

Running:
  PYTHONPATH=test/integration/plugins/ontap nosetests --with-marvin \\
      --marvin-config=test/integration/plugins/ontap/ontap.cfg \\
      test/integration/plugins/ontap/nfs3/qos/test_qos_offerings.py -v
"""

import base64
import logging
import random
import unittest

from nose.plugins.attrib import attr

from marvin.cloudstackAPI import listVolumes as listVolumesAPI
from marvin.cloudstackException import CloudstackAPIException
from marvin.lib.base import DiskOffering

# Import the module, not the base class: nose would otherwise collect the
# unparameterised base as a second test class in this file.
from helpers import qos_offerings as qos
from helpers.qos_offerings import (
    MIN_ABOVE_MAX,
    MIN_NOT_POSITIVE,
    POOL_IOPS_EXCEEDED,
    STRICT_DISK_OVERRIDE,
)
from helpers.template_cache_base import template_cache_capacity_bytes
from ontap_test_base import OntapRestClient, get_datacenter_config

logger = logging.getLogger("TestOntapNFS3QosOfferings")


class TestOntapNFS3QosOfferings(qos.OntapQosOfferingsBase):

    PROTOCOL = "NFS3"
    PROTOCOL_CFG_KEY = "nfs3"
    POOL_URL_SCHEME = "nfs"
    _vol_name_prefix = "QosNfs"

    @classmethod
    def setUpClass(cls):
        super(TestOntapNFS3QosOfferings, cls).setUpClass()
        testclient = super(
            TestOntapNFS3QosOfferings, cls
        ).getClsTestClient()
        cls.apiClient = testclient.getApiClient()
        cls.dbConnection = testclient.getDbConnection()
        config = get_datacenter_config(testclient, cls)

        ontap_cfg = config.get("ontap", {})
        pool_cfg = config.get("storagePool", {})
        nfs3_cfg = pool_cfg.get("protocols", {}).get("nfs3", {})
        if not nfs3_cfg.get("enabled", True):
            raise unittest.SkipTest(
                "NFS3 tests disabled in ontap.cfg "
                "(set protocols.nfs3.enabled=true to enable)"
            )

        cls.config_data = config
        cls.svm_name = ontap_cfg.get("svmName", "")
        cls.ontap = OntapRestClient(
            ontap_cfg.get("storageIP", ""),
            ontap_cfg.get("username", ""),
            ontap_cfg.get("password", ""),
        )
        cls.pool_tag = "%s-qos-%d" % (
            nfs3_cfg.get("storagePoolTags", "ontap"),
            random.randint(0, 99999),
        )
        cls.volume = None
        cls.volume2 = None
        cls.extra_volumes = []
        cls.vm = None
        cls._account_spec = {
            "email": "ontap-qos@test.com",
            "firstname": "ONTAP",
            "lastname": "QoS",
            "username": "ontap_qos_%d" % random.randint(0, 99999),
            "password": "password",
        }
        cls.testdata = {
            "primaryStorage": {
                "scope": pool_cfg.get("storagePoolScope", "CLUSTER"),
                "provider": pool_cfg.get("storagePoolProvider", "NetApp ONTAP"),
                "capacitybytes": template_cache_capacity_bytes(pool_cfg),
                "details": {
                    "username": ontap_cfg.get("username", ""),
                    "password": base64.b64encode(
                        ontap_cfg.get("password", "").encode()
                    ).decode(),
                    "svmName": cls.svm_name,
                    "protocol": "NFS3",
                    "storageIP": ontap_cfg.get("storageIP", ""),
                },
            },
        }
        cls._setup_cloudstack_resources(config, cls._account_spec)
        cls._discover_vm_deploy_resources()
        cls.is_aff = cls.ontap.is_all_flash()
        logger.info(
            "ONTAP QoS platform for NFS3 is %s",
            "AFF" if cls.is_aff else "FAS",
        )
        cls.pool = cls._create_qos_pool()

    @classmethod
    def tearDownClass(cls):
        cls._destroy_vm_if_present()
        for volume in cls._all_tracked_volumes():
            cls._cleanup_tracked_volume(volume)
        cls.volume = None
        cls.volume2 = None
        cls.extra_volumes = []
        # Unmount NFS before the base class deletes the FlexVol. A stale
        # mount makes KVMHAMonitor reboot the host.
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
        super(TestOntapNFS3QosOfferings, cls).tearDownClass()

    # ------------------------------------------------------------------
    # Disk offerings
    # ------------------------------------------------------------------

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_01_fixed_disk_without_iops(self):
        """A fixed disk with no IOPS creates the volume and no ONTAP policy."""
        offering = self._disk_offering()
        volume = self._create_volume(self.__class__.pool.id, offering=offering)
        self._assert_no_qos(volume)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_02_fixed_disk_max_iops_only(self):
        """A fixed disk with only a maximum maps to cs_0_to_{max}."""
        offering = self._disk_offering(miniops=0, maxiops=410, zero_min=True)
        volume = self._create_volume(self.__class__.pool.id, offering=offering)
        self._assert_qos(volume, 0, 410)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_03_fixed_disk_min_and_max_iops(self):
        """Min and max IOPS are applied on AFF and rejected on FAS."""
        offering = self._disk_offering(miniops=120, maxiops=460)
        self._create_min_iops_volume(offering, 120, 460)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_04_fixed_disk_min_iops_only(self):
        """A minimum with no maximum is applied on AFF and rejected on FAS."""
        offering = self._disk_offering(miniops=180, maxiops=180, zero_max=True)
        self._create_min_iops_volume(offering, 180, 0)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_05_custom_size_disk_with_fixed_iops(self):
        """A custom-size disk keeps the IOPS written on the offering."""
        offering = self._disk_offering(
            custom_size=True, miniops=0, maxiops=470, zero_min=True
        )
        volume = self._create_volume(self.__class__.pool.id, offering=offering, size=1)
        self._assert_qos(volume, 0, 470)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_06_custom_iops_disk_max_only(self):
        """Custom IOPS with a zero minimum stores only the maximum."""
        offering = self._disk_offering(custom_iops=True)
        volume = self._create_volume(
            self.__class__.pool.id, offering=offering, miniops=0, maxiops=480,
        )
        self._assert_qos(volume, 0, 480)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_07_custom_iops_disk_min_and_max(self):
        """Custom min and max IOPS are applied on AFF and rejected on FAS."""
        offering = self._disk_offering(custom_iops=True)
        self._create_min_iops_volume(
            offering, 130, 490, custom_miniops=130, custom_maxiops=490
        )

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_08_custom_size_and_custom_iops(self):
        """Size and IOPS can both be chosen when the volume is created."""
        offering = self._disk_offering(custom_size=True, custom_iops=True)
        volume = self._create_volume(
            self.__class__.pool.id, offering=offering,
            size=1, miniops=0, maxiops=500,
        )
        self._assert_qos(volume, 0, 500)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_09_provisioning_types_keep_iops(self):
        """Thin, sparse, and fat disks still receive a max-only QoS policy."""
        for provisioning, max_iops in (("thin", 511), ("sparse", 512), ("fat", 513)):
            offering = self._disk_offering(
                miniops=0, maxiops=max_iops, zero_min=True,
                provisioningtype=provisioning,
            )
            volume = self._create_volume(self.__class__.pool.id, offering=offering)
            self._assert_qos(volume, 0, max_iops)
            self._delete_volume(volume)
            self._assert_policy_absent(0, max_iops)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_10_shared_policy_survives_until_last_volume(self):
        """Two volumes with the same IOPS share a policy until both are gone."""
        offering = self._disk_offering(miniops=0, maxiops=610, zero_min=True)
        first = self._create_volume(self.__class__.pool.id, offering=offering)
        second = self._create_volume(self.__class__.pool.id, offering=offering)
        self._assert_qos(first, 0, 610)
        self._assert_qos(second, 0, 610)
        policy = self.ontap.get_qos_policy(self.svm_name, self._policy_name(0, 610))
        if policy is not None and policy.get("object_count") is not None:
            self.assertGreaterEqual(int(policy["object_count"]), 2)
        self._delete_volume(first)
        survivor = self._assert_qos(second, 0, 610)
        self.assertIsNotNone(survivor)
        self._delete_volume(second)
        self._assert_policy_absent(0, 610)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_11_resize_replaces_qos_policy(self):
        """Resizing onto another disk offering replaces the QoS policy."""
        original = self._disk_offering(disksize=1, miniops=0, maxiops=415, zero_min=True)
        resized = self._disk_offering(disksize=2, miniops=0, maxiops=825, zero_min=True)
        volume = self._create_volume(self.__class__.pool.id, offering=original)
        self._assert_qos(volume, 0, 415)
        self._resize_volume(volume.id, disk_offering=resized)
        self._wait_ready(volume.id, timeout=120)
        self._assert_qos(volume, 0, 825)
        self._assert_policy_absent(0, 415)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_12_resize_clears_qos_policy(self):
        """Resizing onto a disk offering without IOPS removes the policy."""
        original = self._disk_offering(disksize=1, miniops=0, maxiops=430, zero_min=True)
        cleared = self._disk_offering(disksize=2)
        volume = self._create_volume(self.__class__.pool.id, offering=original)
        self._assert_qos(volume, 0, 430)
        self._resize_volume(volume.id, disk_offering=cleared)
        self._wait_ready(volume.id, timeout=120)
        self._assert_no_qos(volume)
        self._assert_policy_absent(0, 430)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_13_reject_disk_offering_min_above_max(self):
        """A disk offering whose minimum exceeds its maximum is rejected."""
        with self.assertRaises(Exception) as caught:
            DiskOffering.create(self.apiClient, {
                "name": "ontap-qos-bad-%d" % random.randint(0, 999999),
                "displaytext": "invalid QoS disk",
                "disksize": 1,
                "storagetype": "shared",
                "miniops": 500,
                "maxiops": 100,
            })
        self.assertIn(MIN_ABOVE_MAX, str(caught.exception))

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_14_reject_disk_offering_min_iops_zero(self):
        """The disk-offering API rejects a minimum of zero when a maximum is set."""
        with self.assertRaises(Exception) as caught:
            DiskOffering.create(self.apiClient, {
                "name": "ontap-qos-zero-%d" % random.randint(0, 999999),
                "displaytext": "zero min QoS disk",
                "disksize": 1,
                "storagetype": "shared",
                "miniops": 0,
                "maxiops": 100,
            })
        self.assertIn(MIN_NOT_POSITIVE, str(caught.exception))

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_15_reject_custom_iops_min_above_max(self):
        """Custom IOPS on the volume are rejected when min is above max."""
        offering = self._disk_offering(custom_iops=True)
        name = self._new_volume_name()
        with self.assertRaises(Exception) as caught:
            self._create_volume(
                self.__class__.pool.id, offering=offering, name=name,
                miniops=400, maxiops=100,
            )
        self.assertIn(MIN_ABOVE_MAX, str(caught.exception))
        self._delete_volumes_named(name)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_16_reject_pool_iops_capacity(self):
        """A minimum above the pool IOPS capacity is rejected on AFF."""
        if not self.__class__.is_aff:
            self.skipTest("Pool IOPS capacity is enforced on minimum IOPS, which FAS rejects earlier")
        offering = self._disk_offering(miniops=200, maxiops=200, tagged=True)
        pool = None
        try:
            pool = self.__class__._create_qos_pool(
                capacityiops=100,
                name="QosIopsCap_%d" % random.randint(0, 99999),
            )
            self.__class__.pool2 = pool
            name = self._new_volume_name()
            with self.assertRaises(Exception) as caught:
                self._create_volume(pool.id, offering=offering, name=name)
            error = str(caught.exception)
            self.assertIn("Failed to create volume", error)
            self.assertIn(name, error)

            cmd = listVolumesAPI.listVolumesCmd()
            cmd.name = name
            cmd.listall = True
            cmd.zoneid = self.zone.id
            matches = [v for v in (self.apiClient.listVolumes(cmd) or [])
                       if getattr(v, "name", None) == name]
            self.assertTrue(matches, "rejected volume %s was not recorded" % name)
            self.assertIn(str(matches[0].state).lower(),
                          ("destroy", "destroyed", "expunging", "expunged"))

            self._delete_volumes_named(name)
            self._assert_policy_absent(200, 200)
        finally:
            self._force_delete_pool(pool)

    # ------------------------------------------------------------------
    # Compute offerings choose the root disk
    # ------------------------------------------------------------------

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_17_fixed_compute_override_qos_disk(self):
        """A fixed compute offering plus an override disk applies that disk's QoS."""
        root_disk = self._disk_offering(disksize=8, miniops=0, maxiops=440, zero_min=True)
        compute = self._fixed_compute()
        vm = self._deploy(compute, root_disk=root_disk)
        self._assert_qos(self._root_volume(vm), 0, 440)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_18_compute_offering_with_its_own_iops(self):
        """IOPS set on the compute offering are applied to its implicit root disk."""
        compute = self._fixed_compute(miniops=0, maxiops=450)
        vm = self._deploy(compute)
        self._assert_qos(self._root_volume(vm), 0, 450)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_19_compute_bound_to_qos_disk(self):
        """A compute offering bound to a disk offering uses that disk's QoS."""
        root_disk = self._disk_offering(disksize=8, miniops=0, maxiops=455, zero_min=True)
        compute = self._fixed_compute(disk=root_disk)
        vm = self._deploy(compute)
        self._assert_qos(self._root_volume(vm), 0, 455)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_20_strict_compute_rejects_disk_override(self):
        """A strict compute offering rejects a different disk at deploy."""
        bound = self._disk_offering(disksize=8, miniops=0, maxiops=465, zero_min=True)
        override = self._disk_offering(disksize=8, miniops=0, maxiops=475, zero_min=True)
        compute = self._fixed_compute(disk=bound, strict=True)
        with self.assertRaises(CloudstackAPIException) as caught:
            self._deploy(compute, root_disk=override)
        error = str(caught.exception)
        self.assertIn("errorCode: 431", error)
        self.assertIn(STRICT_DISK_OVERRIDE, error)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_21_custom_compute_with_qos_disk(self):
        """A custom compute offering deploys with the QoS of its bound disk."""
        root_disk = self._disk_offering(disksize=8, miniops=0, maxiops=485, zero_min=True)
        compute = self._custom_compute(root_disk)
        vm = self._deploy(compute, details={
            "cpuNumber": "1",
            "cpuSpeed": "500",
            "memory": "512",
        })
        self._assert_qos(self._root_volume(vm), 0, 485)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_22_custom_compute_custom_root_disk(self):
        """Custom CPU and a custom root disk apply the IOPS given at deploy."""
        root_disk = self._disk_offering(custom_size=True, custom_iops=True)
        compute = self._custom_compute(root_disk)
        vm = self._deploy(
            compute, rootdisksize=8,
            details={
                "cpuNumber": "1",
                "cpuSpeed": "500",
                "memory": "512",
                "minIops": "0",
                "maxIops": "540",
            },
        )
        self._assert_qos(self._root_volume(vm), 0, 540)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_23_custom_iops_on_compute_offering(self):
        """A compute offering with custom IOPS takes min and max from deploy details."""
        compute = self._fixed_compute(custom_iops=True)
        vm = self._deploy(compute, details={
            "minIops": "0",
            "maxIops": "530",
        })
        self._assert_qos(self._root_volume(vm), 0, 530)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_24_root_without_iops_and_qos_data_disk(self):
        """A plain root disk stays unlimited while the attached data disk has a policy."""
        root_disk = self._disk_offering(disksize=8)
        data_disk = self._disk_offering(miniops=0, maxiops=545, zero_min=True)
        compute = self._fixed_compute()
        vm = self._deploy(compute, root_disk=root_disk)
        self._assert_no_qos(self._root_volume(vm))
        data = self._create_volume(self.__class__.pool.id, offering=data_disk)
        self._attach(vm, data)
        self._assert_qos(data, 0, 545)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_25_root_and_data_use_different_policies(self):
        """Root and data disks keep the different policies from their offerings."""
        root_disk = self._disk_offering(disksize=8, miniops=0, maxiops=550, zero_min=True)
        data_disk = self._disk_offering(miniops=0, maxiops=560, zero_min=True)
        compute = self._fixed_compute()
        vm = self._deploy(compute, root_disk=root_disk)
        self._assert_qos(self._root_volume(vm), 0, 550)
        data = self._create_volume(self.__class__.pool.id, offering=data_disk)
        self._attach(vm, data)
        self._assert_qos(data, 0, 560)
        self._assert_qos(self._root_volume(vm), 0, 550)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_26_hypervisor_rate_limits_do_not_create_ontap_policy(self):
        """Hypervisor byte and IOPS rates are not an ONTAP QoS policy."""
        offering = self._disk_offering(bytesreadrate=1048576)
        volume = self._create_volume(self.__class__.pool.id, offering=offering)
        self._assert_no_qos(volume)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_27_constrained_compute_fixed_iops(self):
        """Constrained CPU and memory deploy with the bound disk's fixed IOPS.

        CPU speed is saved on the offering. The deployer picks a CPU count
        and memory inside the offering's minimum and maximum.
        """
        root_disk = self._disk_offering(
            disksize=8, miniops=0, maxiops=570, zero_min=True
        )
        compute = self._constrained_compute(root_disk)
        self._assert_constrained_offering(
            compute, min_cpu=1, max_cpu=2, min_memory=512,
            max_memory=1024, cpu_speed=500,
        )
        vm = self._deploy(compute, details={
            "cpuNumber": "2",
            "memory": "1024",
        })
        self._assert_vm_compute(vm, cpu=2, speed=500, memory=1024)
        self._assert_qos(self._root_volume(vm), 0, 570)

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_28_constrained_compute_custom_iops(self):
        """Constrained CPU and memory deploy with IOPS chosen at deploy.

        CPU speed stays the value saved on the offering. The deployer picks
        a CPU count and memory inside the range, and the root disk's IOPS.
        """
        root_disk = self._disk_offering(disksize=8, custom_iops=True)
        compute = self._constrained_compute(root_disk)
        self._assert_constrained_offering(
            compute, min_cpu=1, max_cpu=2, min_memory=512,
            max_memory=1024, cpu_speed=500,
        )
        vm = self._deploy(compute, details={
            "cpuNumber": "1",
            "memory": "768",
            "minIops": "0",
            "maxIops": "580",
        })
        self._assert_vm_compute(vm, cpu=1, speed=500, memory=768)
        self._assert_qos(self._root_volume(vm), 0, 580)

    # ------------------------------------------------------------------
    # A rejected resize changes nothing
    # ------------------------------------------------------------------

    @attr(tags=["nfs3_qos"], required_hardware=True)
    def test_29_rejected_resize_keeps_original_qos(self):
        """A resize the driver rejects keeps the original policy and IOPS.

        The volume sits on a pool whose IOPS capacity (100) is below the
        minimum of the target offering (200), so the driver refuses the
        resize. Afterwards CloudStack still reports the original IOPS, the
        ONTAP object still carries the original policy, and no policy for
        the target offering exists. Skipped on FAS, where a minimum IOPS
        is rejected before the capacity check.
        """
        if not self.__class__.is_aff:
            self.skipTest(
                "Pool IOPS capacity is enforced on minimum IOPS, "
                "which FAS rejects earlier"
            )
        original = self._disk_offering(disksize=1, miniops=50, maxiops=500)
        rejected = self._disk_offering(disksize=2, miniops=200, maxiops=500)
        pool = None
        volume = None
        try:
            pool = self.__class__._create_qos_pool(
                capacityiops=100,
                name="QosResizeCap_%d" % random.randint(0, 99999),
            )
            self.__class__.pool2 = pool
            volume = self._create_volume(pool.id, offering=original)
            self._assert_qos(volume, 50, 500, pool=pool)

            with self.assertRaises(Exception) as caught:
                self._resize_volume(volume.id, disk_offering=rejected)
            self.assertIn(POOL_IOPS_EXCEEDED, str(caught.exception))

            self._assert_qos(volume, 50, 500, pool=pool)
            self._assert_policy_absent(200, 500)
        finally:
            if volume is not None:
                self._delete_volume(volume, pool=pool)
            self._force_delete_pool(pool)
            self._delete_unused_qos_policy(self._policy_name(50, 500))
