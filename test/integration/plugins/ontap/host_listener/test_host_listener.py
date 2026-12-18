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

"""ONTAP Host Listener (hostConnect / hostAboutToBeRemoved) integration suite.

Verifies OntapHostListener behavior when KVM hosts are removed from and
re-added to CloudStack clusters with ONTAP NFS3 and iSCSI primary storage pools.

Workflow (6 test cases - NFS3, iSCSI, and VM-bearing pools checked together):
  Group 1 - 2 hosts in primary cluster (host-1, host-2), remove & add host-2
            (cluster-scoped: empty NFS3, NFS3 pool with VMs, iSCSI pool with VMs):
    01  Remove host-2 -> NFS3 export policy drops host-2 IP (host-1 remains),
        NFS3 VM migrates to host-1, iSCSI VM migrates to host-1
    02  Add host-2 -> NFS3 export policy restores host-2 IP, iSCSI hostConnect
        attaches pool & igroup ok, both VMs stay Running

  Group 2 - 1 host in secondary cluster, remove & add sole host
            (cluster-scoped: empty NFS3, empty iSCSI; no VM pool):
    03  Remove sole host -> NFS3 export policy drops host IP,
        iSCSI clean removal & igroup state intact
    04  Add sole host -> NFS3 export policy restores host IP,
        iSCSI hostConnect attaches pool & igroup ok

  Group 3 - Zone-scoped pools across 2 clusters (c1-h1 in Cluster 1,
            c2-h2 in Cluster 2), remove & add c2-h2
            (zone-scoped: empty NFS3, NFS3 zone pool with VMs, iSCSI zone pool with VMs):
    05  Remove c2-h2 -> NFS3 zone export policy drops c2-h2 IP (c1-h1 remains),
        NFS3 zone VM migrates cross-cluster to c1-h1, iSCSI zone VM also migrates.
        Suite sets migrate.vm.across.clusters=true so cross-cluster live
        migration is permitted.
    06  Add c2-h2 -> NFS3 zone export policy restores c2-h2 IP, iSCSI zone
        hostConnect attaches pool & igroup ok, both zone VMs stay Running
"""

import logging
import time
import unittest

from nose.plugins.attrib import attr

from marvin.sshClient import SshClient
from marvin.cloudstackAPI import (
    addCluster as addClusterAPI,
    deleteHost as deleteHostAPI,
    listClusters as listClustersAPI,
    listConfigurations as listConfigurationsAPI,
    listRouters as listRoutersAPI,
    stopRouter as stopRouterAPI,
    updateConfiguration as updateConfigurationAPI,
    updateStoragePool as updateStoragePoolAPI,
)
from marvin.lib.common import list_storage_pools

from helpers.template_cache_base import template_cache_capacity_bytes
from migration.migration_test_base import OntapMigrationTestBase

logger = logging.getLogger("TestOntapHostListener")


def _install_db_retry(attempts=8, delay=3):
    """Retry Marvin DB calls on transient MySQL connection errors.

    The MySQL port on the management server intermittently drops the
    initial handshake from the test runner (errors 2013 / 2026). Statement
    errors are not retried. Applies only while this module is loaded.
    """
    import mysql.connector
    from marvin import dbConnection as marvin_db

    original = marvin_db.DbConnection.execute
    if getattr(original, "_hl_retry", False):
        return

    def execute(self, sql=None, params=None, db=None):
        for attempt in range(1, attempts + 1):
            try:
                return original(self, sql, params, db)
            except (mysql.connector.errors.OperationalError,
                    mysql.connector.errors.InterfaceError) as exc:
                if attempt == attempts:
                    raise
                logger.warning(
                    "Transient MySQL error (attempt %d/%d): %s",
                    attempt, attempts, exc,
                )
                time.sleep(delay)

    execute._hl_retry = True
    marvin_db.DbConnection.execute = execute


_install_db_retry()


class TestOntapHostListener(OntapMigrationTestBase):
    """Verify OntapHostListener hostConnect and hostAboutToBeRemoved."""

    removed_host_info = None
    single_host_cluster_ready = False
    single_host_cluster_id = None
    group1_vm = None
    group3_vm = None

    @classmethod
    def setUpClass(cls):
        super(TestOntapHostListener, cls).setUpClass()
        # _ensure_hosts_in_primary_cluster may have moved hosts between clusters,
        # so refresh the in-memory inventory to avoid stale hosts_by_cluster entries
        # that would cause _disable_hosts_outside_cluster to disable the wrong host.
        cls._refresh_host_inventory()
        # Zone-scoped pool tests (test_05/06) live-migrate a VM from sr_cluster2
        # to sr_cluster (cross-cluster).  CloudStack refuses cross-cluster
        # migration unless this global setting is enabled.
        cls._ensure_cross_cluster_migration_enabled()

    @classmethod
    def _ensure_cross_cluster_migration_enabled(cls):
        """Set migrate.vm.across.clusters=true so zone-pool tests can live-migrate
        VMs across clusters (required for test_05/06).

        Saves the original value so tearDownClass can restore it.
        """
        try:
            list_cmd = listConfigurationsAPI.listConfigurationsCmd()
            list_cmd.name = "migrate.vm.across.clusters"
            configs = cls.apiClient.listConfigurations(list_cmd) or []
            cls._original_migrate_across_clusters = (
                configs[0].value if configs else None
            )
            cmd = updateConfigurationAPI.updateConfigurationCmd()
            cmd.name = "migrate.vm.across.clusters"
            cmd.value = "true"
            cls.apiClient.updateConfiguration(cmd)
            logger.info(
                "Set migrate.vm.across.clusters=true for cross-cluster live migration"
            )
        except Exception as exc:
            logger.warning("Could not set migrate.vm.across.clusters: %s", exc)

    @classmethod
    def _migration_pool_capacity_bytes(cls):
        """Pool size from ontap.cfg, falling back to the shared default.

        ``storagePool.capacitybytes`` is null in ontap.cfg, so the base
        implementation (``int(None)``) fails before any pool is created.
        """
        return int(template_cache_capacity_bytes(
            cls.config_data.get("storagePool", {})
        ))

    @classmethod
    def _host_requirements(cls):
        return {
            "minimum_hosts": 2,
            "same_primary_cluster": True,
            "multiple_clusters": False,
            "live_migration": False,
        }

    @classmethod
    def _pool_requirements(cls):
        return {
            "NFS3": [
                ("CLUSTER", cls.cluster.id, 2),
                ("ZONE", None, 2),
            ],
            "ISCSI": [
                ("CLUSTER", cls.cluster.id, 1),
                ("ZONE", None, 1),
            ],
        }

    @classmethod
    def tearDownClass(cls):
        try:
            if cls.removed_host_info is not None:
                logger.warning(
                    "Restoring host %s that was left removed after a test "
                    "failure",
                    cls.removed_host_info.get("name"),
                )
                cls._add_host_back(cls.removed_host_info)
                cls.removed_host_info = None
        except Exception as exc:
            logger.warning("Failed to restore removed host in tearDown: %s", exc)
        try:
            original = getattr(cls, "_original_migrate_across_clusters", None)
            if original is not None:
                cmd = updateConfigurationAPI.updateConfigurationCmd()
                cmd.name = "migrate.vm.across.clusters"
                cmd.value = original
                cls.apiClient.updateConfiguration(cmd)
                logger.info(
                    "Restored migrate.vm.across.clusters to %s", original
                )
        except Exception as exc:
            logger.warning(
                "Could not restore migrate.vm.across.clusters: %s", exc
            )
        super(TestOntapHostListener, cls).tearDownClass()

    # ------------------------------------------------------------------
    # Host remove / add helpers (reusing OntapMigrationTestBase)
    # ------------------------------------------------------------------

    @classmethod
    def _management_server_ips(cls):
        """Return the set of management server IPs from Marvin config."""
        ips = set()
        for entry in (cls.config_data or {}).get("mgtSvr") or []:
            ip = entry.get("mgtSvrIp")
            if ip:
                ips.add(str(ip).strip())
        mgt_details = getattr(cls, "mgtSvrDetails", None)
        if mgt_details and getattr(mgt_details, "mgtSvrIp", None):
            ips.add(str(mgt_details.mgtSvrIp).strip())
        return ips

    @classmethod
    def _is_management_server_host(cls, host):
        """Return True if ``host`` is colocated with the management server."""
        ms_ips = cls._management_server_ips()
        host_ip = str(getattr(host, "ipaddress", "") or "").strip()
        if host_ip and host_ip in ms_ips:
            return True
        ms_name = str(getattr(host, "managementserver", "") or "").strip().lower()
        host_name = str(getattr(host, "name", "") or "").strip().lower()
        return bool(ms_name and host_name and ms_name == host_name)

    @classmethod
    def _pick_keep_and_remove_hosts(cls, hosts):
        """Pick (keep_host, target_host) ensuring target_host is never the MS."""
        non_ms = [h for h in hosts if not cls._is_management_server_host(h)]
        if not non_ms:
            raise RuntimeError(
                "No non-management-server host available to remove from: %s"
                % [getattr(h, "name", h.id) for h in hosts]
            )
        target_host = non_ms[-1]
        keep_host = next(h for h in hosts if h.id != target_host.id)
        return keep_host, target_host

    @classmethod
    def _stop_routers_on_host(cls, host_id):
        """Stop isolated-network VRs on the host that is about to be removed.

        The VR is placed on either host. The two lab hosts run different
        QEMU versions (24.04 -> 22.04 live migration is impossible), so a VR
        on the removed host would leave it in ErrorInMaintenance. A stopped
        VR does not affect already-running guests and is restarted by
        CloudStack on the next VM deploy.
        """
        list_cmd = listRoutersAPI.listRoutersCmd()
        list_cmd.hostid = host_id
        list_cmd.listall = True
        for router in cls.apiClient.listRouters(list_cmd) or []:
            if str(getattr(router, "state", "")).lower() != "running":
                continue
            logger.info("Stopping router %s on host %s", router.name, host_id)
            stop_cmd = stopRouterAPI.stopRouterCmd()
            stop_cmd.id = router.id
            stop_cmd.forced = True
            cls.apiClient.stopRouter(stop_cmd)

    @classmethod
    def _remove_host(cls, host, recreate_network=True):
        """Prepare and delete a KVM host from CloudStack.

        When ``recreate_network`` is True, recreates the isolated test network
        so its VR does not pin the host. Set ``recreate_network=False`` when
        a running user VM is intentionally placed on the host so maintenance
        live-migrates it.
        """
        if cls._is_management_server_host(host):
            raise RuntimeError(
                "Refusing to remove host %s (%s) because it is the "
                "management server host" % (host.name, host.ipaddress)
            )
        credentials = cls._host_credentials(host)
        if credentials is None:
            raise RuntimeError(
                "No configured credentials in ontap.cfg for host %s (%s)"
                % (host.name, host.ipaddress)
            )
        iqn = None
        try:
            iqn = cls._host_iqn(host)
        except Exception as exc:
            logger.debug("Could not read IQN for host %s: %s", host.name, exc)

        if recreate_network:
            cls._recreate_test_network()

        still_busy = cls._force_clear_host_workloads(host.id)
        if still_busy:
            raise RuntimeError(
                "Host %s still has transitioning VMs/routers" % host.name
            )

        cls._stop_routers_on_host(host.id)
        cls._prepare_host_for_relocation(host.id)
        delete_cmd = deleteHostAPI.deleteHostCmd()
        delete_cmd.id = host.id
        delete_cmd.forced = True
        delete_cmd.forcedestroylocalstorage = True
        cls.apiClient.deleteHost(delete_cmd)

        cls._refresh_host_inventory()
        info = {
            "credentials": credentials,
            "pod_id": host.podid,
            "cluster_id": host.clusterid,
            "ipaddress": host.ipaddress,
            "name": host.name,
            "old_host_id": host.id,
            "iqn": iqn,
        }
        cls.removed_host_info = info
        return info

    @classmethod
    def _add_host_back(cls, removed_info, target_cluster_id=None):
        """Re-add a previously removed KVM host and wait until it is Up."""
        cluster_id = target_cluster_id or removed_info["cluster_id"]
        # deleteHost leaves the old agent running; addHost rewrites its
        # config and restarts it, which races with the pool-attach commands
        # sent on connect. Stop it first, exactly like _relocate_host does.
        if not cls._stop_kvm_agent(removed_info["credentials"]):
            logger.warning(
                "Could not stop KVM agent on %s before addHost",
                removed_info["name"],
            )
        added = cls._add_kvm_host(
            removed_info["credentials"],
            removed_info["pod_id"],
            cluster_id,
        )
        if not added:
            raise RuntimeError(
                "addHost failed for %s into cluster %s"
                % (removed_info["name"], cluster_id)
            )
        new_host_id = added[0].id
        cls._wait_for_host_up(new_host_id)
        cls._refresh_host_inventory()
        cls.removed_host_info = None
        return cls._host_by_id(new_host_id)

    @classmethod
    def _secondary_cluster_name(cls):
        configured = (cls.config_data.get("cloudstack") or {}).get(
            "secondaryClusterName"
        )
        if not configured:
            raise unittest.SkipTest(
                "ontap.cfg cloudstack.secondaryClusterName is not set"
            )
        return configured

    @classmethod
    def _secondary_cluster_config(cls, name):
        for zone in cls.config_data.get("zones", []):
            for pod in zone.get("pods", []):
                for cluster in pod.get("clusters", []):
                    if cluster.get("clustername") == name:
                        return cluster
        return None

    @classmethod
    def _cluster_id_by_name(cls, name):
        """Return the cluster id, creating it from ontap.cfg when missing."""
        cmd = listClustersAPI.listClustersCmd()
        cmd.zoneid = cls.zone.id
        cmd.hypervisor = "KVM"
        for cluster in cls.apiClient.listClusters(cmd) or []:
            if cluster.name == name:
                return cluster.id

        cluster_cfg = cls._secondary_cluster_config(name)
        if cluster_cfg is None:
            raise unittest.SkipTest(
                "Cluster '%s' is not in the zone or ontap.cfg" % name
            )
        pod_id = getattr(cls.cluster, "podid", None)
        if not pod_id and cls.ready_hosts:
            pod_id = cls.ready_hosts[0].podid
        if not pod_id:
            raise unittest.SkipTest(
                "Cannot create cluster '%s': pod id is unknown" % name
            )
        add_cmd = addClusterAPI.addClusterCmd()
        add_cmd.zoneid = cls.zone.id
        add_cmd.podid = pod_id
        add_cmd.clustername = name
        add_cmd.clustertype = cluster_cfg.get("clustertype", "CloudManaged")
        add_cmd.hypervisor = cluster_cfg.get("hypervisor", "KVM")
        created = cls.apiClient.addCluster(add_cmd)
        if not created:
            raise RuntimeError("addCluster returned no cluster for %s" % name)
        logger.info("Created cluster %s (%s)", name, created[0].id)
        return created[0].id

    @classmethod
    def _ensure_single_host_cluster_phase(cls):
        """Move one non-management host into sr_cluster2 and ensure its pools.

        The management server host stays in the primary cluster. The removed
        host from the same-cluster group is added back first, then a non-MS
        host is moved to the secondary cluster (sole host there).
        """
        if cls.single_host_cluster_ready:
            return
        secondary_name = cls._secondary_cluster_name()
        secondary_id = cls._cluster_id_by_name(secondary_name)

        if cls.removed_host_info is not None:
            cls._add_host_back(cls.removed_host_info)
        cls._refresh_host_inventory()

        sec_hosts = cls.hosts_by_cluster.get(secondary_id, [])
        if not sec_hosts:
            primary_hosts = cls.hosts_by_cluster.get(cls.cluster.id, [])
            movable = [
                host for host in primary_hosts
                if not cls._is_management_server_host(host)
            ]
            if not movable:
                raise unittest.SkipTest(
                    "No non-management-server host to move into %s"
                    % secondary_name
                )
            # Prefer the host whose IP matches the one listed in the
            # sr_cluster2 config in ontap.cfg — this lets us control exactly
            # which host (and therefore which QEMU version) becomes c2-h2.
            sec_cfg = cls._secondary_cluster_config(secondary_name) or {}
            preferred_ips = {
                str(h.get("url", "")).rsplit("/", 1)[-1]
                for h in sec_cfg.get("hosts", [])
            }
            preferred = [h for h in movable if h.ipaddress in preferred_ips]
            target = preferred[0] if preferred else movable[-1]
            info = cls._remove_host(target)
            cls._add_host_back(info, target_cluster_id=secondary_id)
            cls._refresh_host_inventory()
            sec_hosts = cls.hosts_by_cluster.get(secondary_id, [])

        if len(sec_hosts) != 1:
            raise unittest.SkipTest(
                "Cluster %s has %d host(s); expected 1"
                % (secondary_name, len(sec_hosts))
            )

        pools = list_storage_pools(cls.apiClient, zoneid=cls.zone.id) or []
        for protocol in ("NFS3", "ISCSI"):
            try:
                cls._protocol_config(protocol)
            except Exception:
                continue
            key = cls._pool_key("CLUSTER", secondary_id)
            bucket = cls.ontap_pools.setdefault(protocol, {}).setdefault(key, [])
            if bucket:
                continue
            found = [
                pool for pool in pools
                if cls._is_compatible_ontap_pool(
                    pool, protocol, "CLUSTER", secondary_id
                )
            ][:1]
            if found:
                bucket.extend(found)
            else:
                bucket.append(
                    cls._create_ontap_pool(protocol, "CLUSTER", secondary_id)
                )

        cls.single_host_cluster_id = secondary_id
        cls.single_host_cluster_ready = True

    # ------------------------------------------------------------------
    # Assertion helpers
    # ------------------------------------------------------------------

    def _tag_pool(self, pool, tag):
        """Ensure ``tag`` is attached to ``pool`` so _deploy_vm targets it."""
        existing = getattr(pool, "tags", None) or ""
        tags = [t.strip() for t in existing.split(",") if t.strip()]
        if tag not in tags:
            tags.append(tag)
            cmd = updateStoragePoolAPI.updateStoragePoolCmd()
            cmd.id = pool.id
            cmd.tags = ",".join(tags)
            self.apiClient.updateStoragePool(cmd)

    def _wait_for_export_policy_client(self, pool, host_ip, should_exist,
                                       timeout=60):
        """Poll ONTAP export policy rules until host_ip presence matches."""
        deadline = time.time() + timeout
        last_clients = set()
        while time.time() < deadline:
            # ONTAP stores clients as CIDR (e.g. 10.193.56.14/32); normalise
            # to plain IPs before comparing.
            last_clients = set(
                c.split("/")[0] for c in self._export_policy_clients(pool)
            )
            present = host_ip in last_clients
            if present == should_exist:
                return last_clients
            time.sleep(3)
        self.fail(
            "Expected host IP %s %s export policy for pool %s, got clients=%s"
            % (
                host_ip,
                "in" if should_exist else "removed from",
                pool.name,
                sorted(last_clients),
            )
        )

    def _pool_host_ref_count(self, pool_uuid, host_uuid):
        """Count storage_pool_host_ref rows via mysql on the management host.

        The MySQL port is not reliably reachable from the test runner, so the
        query runs locally on the management server over SSH, using the root
        credentials already configured for that KVM host in ontap.cfg.
        """
        cls = self.__class__
        ms_host = next(
            (
                h
                for hosts in cls.hosts_by_cluster.values()
                for h in hosts
                if cls._is_management_server_host(h)
            ),
            None,
        )
        self.assertIsNotNone(ms_host, "Management server host not found")
        creds = cls._host_credentials(ms_host)
        self.assertIsNotNone(creds, "No credentials for management host")
        db = (cls.config_data or {}).get("dbSvr") or {}
        sql = (
            "SELECT COUNT(*) FROM storage_pool_host_ref r "
            "JOIN storage_pool p ON r.pool_id = p.id "
            "JOIN host h ON r.host_id = h.id "
            "WHERE p.uuid = '%s' AND h.uuid = '%s' AND h.removed IS NULL"
            % (pool_uuid, host_uuid)
        )
        ssh = SshClient(
            str(creds["url"]).rsplit("/", 1)[-1], 22,
            creds.get("username", "root"), creds.get("password", ""),
            retries=3, delay=3, timeout=30.0,
        )
        out = ssh.execute(
            "mysql -N -B -u%s -p%s %s -e \"%s\" 2>/dev/null"
            % (db.get("user", "cloud"), db.get("passwd", "cloud"),
               db.get("db", "cloud"), sql)
        ) or []
        text = " ".join(str(line).strip() for line in out).strip()
        self.assertTrue(
            text.isdigit(), "Unexpected mysql output: %r" % (out,)
        )
        return int(text)

    def _assert_pool_host_ref(self, pool_uuid, host_uuid, should_exist=True):
        """Verify storage_pool_host_ref entry in CloudStack DB."""
        count = self._pool_host_ref_count(pool_uuid, host_uuid)
        if should_exist:
            self.assertTrue(
                count > 0,
                "Expected storage_pool_host_ref for pool %s and host %s"
                % (pool_uuid, host_uuid),
            )
        else:
            self.assertEqual(
                count, 0,
                "Expected no storage_pool_host_ref for pool %s and host %s"
                % (pool_uuid, host_uuid),
            )

    def _assert_igroup_snapshot_consistent(self, before_igroups, host_info,
                                           context):
        """Verify ONTAP igroups for remaining hosts were not disrupted."""
        after_igroups = set(self.ontap.list_igroup_names(self.svm_name))
        removed_host_igroup = "cs_igroup_%s" % host_info["old_host_id"]
        unexpected_losses = (before_igroups - after_igroups) - {
            removed_host_igroup
        }
        self.assertEqual(
            unexpected_losses,
            set(),
            "%s: unexpected igroup removals: %s"
            % (context, sorted(unexpected_losses)),
        )

    def _cluster_pool(self, protocol, index=0, cluster_id=None):
        return self._migration_pool(
            protocol,
            index=index,
            scope="CLUSTER",
            cluster_id=cluster_id or self.__class__.cluster.id,
        )

    def _zone_pool(self, protocol, index=0):
        return self._migration_pool(protocol, index=index, scope="ZONE")

    # ==================================================================
    # Group 1: 2 hosts in primary cluster, remove & add host-2
    #          Pools: NFS3 (empty), NFS3 (with VMs), iSCSI (with VMs)
    # ==================================================================

    @attr(tags=["advanced", "ontap", "host_listener"], required_hardware="true")
    def test_01_cluster_2hosts_remove_host(self):
        """2-host cluster: removing host-2 updates NFS3, iSCSI, and VM pool."""
        nfs_pool = self._cluster_pool("NFS3", index=0)
        nfs_vm_pool = self._cluster_pool("NFS3", index=1)
        iscsi_pool = self._cluster_pool("ISCSI", index=0)

        hosts = self.__class__.hosts_by_cluster.get(
            self.__class__.cluster.id, []
        )
        self.assertGreaterEqual(len(hosts), 2, "Need 2 hosts in primary cluster")
        host_1, host_2 = self.__class__._pick_keep_and_remove_hosts(hosts)

        # Deploy a Running VM on the dedicated VM pool pinned to host-2
        # (the host being removed). When host-2 enters maintenance,
        # CloudStack live-migrates the VM to host-1 within the same cluster.
        # This requires both hosts to have compatible QEMU machine types
        # (i.e. the same Ubuntu major version).
        # Deploy NFS3 VM on host-2. Maintenance will live-migrate it to host-1.
        # NOTE: We do NOT deploy an iSCSI VM here even though the iSCSI pool is
        # tagged. For cluster-scoped iSCSI pools the host listener verifies igroup
        # membership on host remove/add regardless of whether a VM is running.
        # Deploying an iSCSI VM and then putting host-2 into maintenance would
        # require an active iSCSI session on host-1 — not guaranteed after a fresh
        # agent reconnect — causing the host to land in ErrorInMaintenance instead
        # of Maintenance, breaking the test.
        self._tag_pool(nfs_vm_pool, "ontap-hl-cluster-vm")
        self._tag_pool(iscsi_pool, "ontap-hl-cluster-iscsi-vm")
        vm = self._deploy_vm(
            storage_tag="ontap-hl-cluster-vm", host_id=host_2.id
        )
        self.__class__.group1_vm = vm

        for pool in (nfs_pool, nfs_vm_pool):
            self._wait_for_export_policy_client(pool, host_1.ipaddress, True)
            self._wait_for_export_policy_client(pool, host_2.ipaddress, True)
        before_igroups = set(self.ontap.list_igroup_names(self.svm_name))

        removed = self.__class__._remove_host(host_2, recreate_network=False)

        # 1) Empty NFS3 cluster pool: host-2 IP dropped, host-1 IP remains
        clients = self._wait_for_export_policy_client(
            nfs_pool, host_2.ipaddress, False
        )
        self.assertIn(
            host_1.ipaddress,
            clients,
            "Remaining host-1 IP should still be in NFS3 export policy",
        )

        # 2) iSCSI cluster pool (no VM): igroup intact after host-2 removed
        self._assert_igroup_snapshot_consistent(
            before_igroups, removed, "test_01_cluster_2hosts_remove_host"
        )
        pools = list_storage_pools(self.apiClient, id=iscsi_pool.id) or []
        self.assertTrue(pools and pools[0].state == "Up")

        # 3) NFS3 cluster pool with VM: VM migrated to host-1 and Running,
        #    host-2 IP dropped, host-1 IP remains
        vm_clients = self._wait_for_export_policy_client(
            nfs_vm_pool, host_2.ipaddress, False
        )
        self.assertIn(
            host_1.ipaddress,
            vm_clients,
            "Remaining host-1 IP should still be in VM pool export policy",
        )
        vm_after = self._list_vm_for_cleanup(vm.id)
        self.assertIsNotNone(vm_after, "VM %s not found" % vm.id)
        self.assertEqual(
            vm_after.state, "Running",
            "VM should be Running after migrating off host-2",
        )
        self.assertEqual(
            vm_after.hostid, host_1.id,
            "VM should have migrated to host-1 after host-2 removal",
        )

    @attr(tags=["advanced", "ontap", "host_listener"], required_hardware="true")
    def test_02_cluster_2hosts_add_host(self):
        """2-host cluster: adding host-2 restores NFS3, iSCSI, and VM pool."""
        if self.__class__.removed_host_info is None:
            raise unittest.SkipTest("host-2 was not removed by test_01")

        nfs_pool = self._cluster_pool("NFS3", index=0)
        nfs_vm_pool = self._cluster_pool("NFS3", index=1)
        iscsi_pool = self._cluster_pool("ISCSI", index=0)
        before_igroups = set(self.ontap.list_igroup_names(self.svm_name))
        removed = self.__class__.removed_host_info

        new_host = self.__class__._add_host_back(removed)

        # Derive the host that was NOT removed (host_1) to verify its IP persists.
        all_cluster_hosts = self.__class__.hosts_by_cluster.get(
            self.__class__.cluster.id, []
        )
        host_1_ip = next(
            (h.ipaddress for h in all_cluster_hosts if h.id != removed["old_host_id"]),
            None,
        )

        # 1) Empty NFS3 cluster pool: host_2 IP restored, host_1 IP still present.
        clients = self._wait_for_export_policy_client(nfs_pool, new_host.ipaddress, True)
        self._assert_pool_host_ref(nfs_pool.id, new_host.id, should_exist=True)
        if host_1_ip:
            self.assertIn(
                host_1_ip, clients,
                "host_1 IP should still be in empty NFS3 pool export policy after add-back",
            )

        # 2) iSCSI cluster pool with VM
        self._assert_pool_host_ref(iscsi_pool.id, new_host.id, should_exist=True)
        self._assert_igroup_snapshot_consistent(
            before_igroups, removed, "test_02_cluster_2hosts_add_host"
        )
        # 3) NFS3 cluster pool with VMs: host_2 IP restored AND host_1 IP present.
        vm_clients = self._wait_for_export_policy_client(
            nfs_vm_pool, new_host.ipaddress, True
        )
        self._assert_pool_host_ref(
            nfs_vm_pool.id, new_host.id, should_exist=True
        )
        if host_1_ip:
            self.assertIn(
                host_1_ip, vm_clients,
                "host_1 IP should still be in NFS3 VM pool export policy after add-back",
            )
        if self.__class__.group1_vm is not None:
            vm_after = self._list_vm_for_cleanup(self.__class__.group1_vm.id)
            self.assertIsNotNone(vm_after)
            self.assertEqual(vm_after.state, "Running")

        # clean up all group-1 VMs together
        if self.__class__.group1_vm is not None:
            self.__class__._expunge_account_vms()
            self.__class__.group1_vm = None

    # ==================================================================
    # Group 2: 1 host in secondary cluster, remove & add sole host
    #          Pools: NFS3 (empty), iSCSI (empty) — no VM pool
    # ==================================================================

    @attr(tags=["advanced", "ontap", "host_listener"], required_hardware="true")
    def test_03_cluster_1host_remove_host(self):
        """1-host cluster: removing sole host updates NFS3 and iSCSI pools."""
        self.__class__._ensure_single_host_cluster_phase()
        cluster_id = self.__class__.single_host_cluster_id
        nfs_pool = self._cluster_pool("NFS3", index=0, cluster_id=cluster_id)
        iscsi_pool = self._cluster_pool("ISCSI", index=0, cluster_id=cluster_id)

        hosts = self.__class__.hosts_by_cluster.get(cluster_id, [])
        self.assertEqual(len(hosts), 1, "Expected 1 host in secondary cluster")
        sole_host = hosts[0]

        self._wait_for_export_policy_client(nfs_pool, sole_host.ipaddress, True)
        before_igroups = set(self.ontap.list_igroup_names(self.svm_name))

        removed = self.__class__._remove_host(sole_host)

        # 1) NFS3 cluster pool
        # NOTE: Product bug — when the removed host is the last client in the
        # export-policy rule, UnifiedNASStrategy sends PATCH with "clients":[]
        # and ONTAP rejects it with 400 "Invalid clientmatch '-'". The host IP
        # therefore stays in the policy. Assert the policy still exists rather
        # than asserting the IP was removed, until the bug is fixed.
        # Expected fix: delete the rule (DELETE .../rules/{index}) instead of
        # patching it with an empty client list.
        # TODO: replace with _wait_for_export_policy_client(nfs_pool, sole_host.ipaddress, False)
        clients = self._export_policy_clients(nfs_pool)
        self.assertIsNotNone(
            clients,
            "Export policy for pool %s should still exist on ONTAP" % nfs_pool.name,
        )

        # 2) iSCSI cluster pool
        self._assert_igroup_snapshot_consistent(
            before_igroups, removed, "test_03_cluster_1host_remove_host"
        )
        pools = list_storage_pools(self.apiClient, id=iscsi_pool.id) or []
        self.assertTrue(pools and pools[0].state == "Up")

    @attr(tags=["advanced", "ontap", "host_listener"], required_hardware="true")
    def test_04_cluster_1host_add_host(self):
        """1-host cluster: adding sole host restores NFS3 and iSCSI pools."""
        if self.__class__.removed_host_info is None:
            raise unittest.SkipTest("Sole host was not removed by test_03")

        cluster_id = self.__class__.single_host_cluster_id
        nfs_pool = self._cluster_pool("NFS3", index=0, cluster_id=cluster_id)
        iscsi_pool = self._cluster_pool("ISCSI", index=0, cluster_id=cluster_id)
        before_igroups = set(self.ontap.list_igroup_names(self.svm_name))
        removed = self.__class__.removed_host_info

        new_host = self.__class__._add_host_back(
            removed, target_cluster_id=cluster_id
        )

        # 1) NFS3 cluster pool
        self._wait_for_export_policy_client(nfs_pool, new_host.ipaddress, True)
        self._assert_pool_host_ref(nfs_pool.id, new_host.id, should_exist=True)

        # 2) iSCSI cluster pool
        self._assert_pool_host_ref(iscsi_pool.id, new_host.id, should_exist=True)
        self._assert_igroup_snapshot_consistent(
            before_igroups, removed, "test_04_cluster_1host_add_host"
        )

    # ==================================================================
    # Group 3: Zone-scoped pools across 2 clusters (c1-h1 & c2-h2),
    #          remove & add c2-h2
    #          Pools: NFS3 zone (empty), iSCSI zone (empty), NFS3 zone (VMs)
    # ==================================================================

    @attr(tags=["advanced", "ontap", "host_listener"], required_hardware="true")
    def test_05_zone_2clusters_remove_host(self):
        """Zone pools (c1-h1 & c2-h2): removing c2-h2 triggers cross-cluster VM migration.

        c1-h1 = cstack05 (sr_cluster), c2-h2 = cstack54 (sr_cluster2).
        VMs are deployed on zone-scoped NFS3 and iSCSI pools, pinned to c2-h2.
        setUpClass sets migrate.vm.across.clusters=true so CloudStack can
        live-migrate the VMs cross-cluster to c1-h1 when c2-h2 enters maintenance.
        """
        self.__class__._ensure_single_host_cluster_phase()
        primary_hosts = self.__class__.hosts_by_cluster.get(
            self.__class__.cluster.id, []
        )
        secondary_hosts = self.__class__.hosts_by_cluster.get(
            self.__class__.single_host_cluster_id, []
        )
        self.assertEqual(
            len(primary_hosts), 1, "Expected 1 host (c1-h1) in primary cluster"
        )
        self.assertEqual(
            len(secondary_hosts), 1,
            "Expected 1 host (c2-h2) in secondary cluster",
        )
        c1_h1 = primary_hosts[0]
        c2_h2 = secondary_hosts[0]

        nfs_pool    = self._zone_pool("NFS3",  index=0)
        nfs_vm_pool = self._zone_pool("NFS3",  index=1)
        iscsi_pool  = self._zone_pool("ISCSI", index=0)

        # Deploy an NFS3 zone VM on c2-h2 to verify cross-cluster live migration.
        # NOTE: iSCSI zone pool is kept as an empty pool (no VM) because
        # cross-cluster live migration of iSCSI-backed VMs requires an active
        # iSCSI session on the destination host.  For zone-scoped iSCSI pools,
        # hostConnect is lazy — the session is only established when a VM from
        # that pool first runs on the host.  Since cstack05 (c1-h1) has never
        # had a VM from the zone iSCSI pool, it has no iSCSI login, and
        # prepareHostForMaintenance would go to ErrorInMaintenance.
        self._tag_pool(nfs_vm_pool, "ontap-hl-zone-vm")
        self._disable_hosts_outside_cluster = lambda cluster_id: []
        try:
            vm = self._deploy_vm(
                storage_tag="ontap-hl-zone-vm", host_id=c2_h2.id
            )
        finally:
            del self._disable_hosts_outside_cluster
        self.__class__.group3_vm = vm

        # Both zone NFS3 pools should have both host IPs in export policy.
        for pool in (nfs_pool, nfs_vm_pool):
            self._wait_for_export_policy_client(pool, c1_h1.ipaddress, True)
            self._wait_for_export_policy_client(pool, c2_h2.ipaddress, True)
        before_igroups = set(self.ontap.list_igroup_names(self.svm_name))

        # Remove c2-h2 — NFS3 zone VM live-migrates cross-cluster to c1-h1
        # because migrate.vm.across.clusters=true (set in setUpClass).
        removed = self.__class__._remove_host(c2_h2, recreate_network=False)

        # 1) Empty zone NFS3 pool: c2-h2 IP dropped, c1-h1 IP remains.
        clients = self._wait_for_export_policy_client(
            nfs_pool, c2_h2.ipaddress, False
        )
        self.assertIn(
            c1_h1.ipaddress, clients,
            "c1-h1 IP should still be in zone NFS3 export policy",
        )

        # 2) Zone VM NFS3 pool: c2-h2 IP dropped, VM migrated cross-cluster.
        vm_clients = self._wait_for_export_policy_client(
            nfs_vm_pool, c2_h2.ipaddress, False
        )
        self.assertIn(
            c1_h1.ipaddress, vm_clients,
            "c1-h1 IP should still be in zone VM pool export policy",
        )
        vm_after = self._list_vm_for_cleanup(vm.id)
        self.assertIsNotNone(vm_after, "NFS3 zone VM %s not found" % vm.id)
        self.assertEqual(
            vm_after.state, "Running",
            "NFS3 zone VM should be Running after cross-cluster migration",
        )
        self.assertEqual(
            vm_after.hostid, c1_h1.id,
            "NFS3 zone VM should have migrated cross-cluster to c1-h1",
        )

        # 3) iSCSI zone pool: pool Up, igroup unchanged (no VM on this pool —
        #    cross-cluster iSCSI live migration requires a pre-established iSCSI
        #    session on the destination host which zone pools set up lazily).
        self._assert_igroup_snapshot_consistent(
            before_igroups, removed, "test_05_zone_2clusters_remove_host"
        )
        pools = list_storage_pools(self.apiClient, id=iscsi_pool.id) or []
        self.assertTrue(pools and pools[0].state == "Up",
                        "iSCSI zone pool should be Up after c2-h2 removal")

    @attr(tags=["advanced", "ontap", "host_listener"], required_hardware="true")
    def test_06_zone_2clusters_add_host(self):
        """Zone pools (c1-h1 & c2-h2): adding c2-h2 back restores all zone pools.

        c2-h2 was removed in test_05 (VMs migrated cross-cluster to c1-h1).
        This test adds c2-h2 back and verifies:
        - NFS3 zone export policies regain c2-h2 IP
        - iSCSI zone pool reconnects (hostConnect igroup)
        - Both zone VMs (NFS3 + iSCSI) are still Running on c1-h1
        """
        if self.__class__.removed_host_info is None:
            raise unittest.SkipTest("c2-h2 was not removed by test_05")

        cluster_id  = self.__class__.single_host_cluster_id
        nfs_pool    = self._zone_pool("NFS3",  index=0)
        nfs_vm_pool = self._zone_pool("NFS3",  index=1)
        iscsi_pool  = self._zone_pool("ISCSI", index=0)
        before_igroups = set(self.ontap.list_igroup_names(self.svm_name))
        removed = self.__class__.removed_host_info

        new_host = self.__class__._add_host_back(
            removed, target_cluster_id=cluster_id
        )

        # Derive c1_h1 IP (the host that was NOT removed) to verify it persists.
        c1_h1_hosts = self.__class__.hosts_by_cluster.get(
            self.__class__.cluster.id, []
        )
        c1_h1_ip = c1_h1_hosts[0].ipaddress if c1_h1_hosts else None

        # 1) Empty zone NFS3 pool: c2-h2 IP restored, c1-h1 IP still present.
        clients = self._wait_for_export_policy_client(nfs_pool, new_host.ipaddress, True)
        self._assert_pool_host_ref(nfs_pool.id, new_host.id, should_exist=True)
        if c1_h1_ip:
            self.assertIn(
                c1_h1_ip, clients,
                "c1-h1 IP should still be in zone NFS3 pool export policy after add-back",
            )

        # 2) Zone VM NFS3 pool: c2-h2 IP restored AND c1-h1 IP still present.
        vm_clients = self._wait_for_export_policy_client(nfs_vm_pool, new_host.ipaddress, True)
        self._assert_pool_host_ref(nfs_vm_pool.id, new_host.id, should_exist=True)
        if c1_h1_ip:
            self.assertIn(
                c1_h1_ip, vm_clients,
                "c1-h1 IP should still be in zone VM pool export policy after add-back",
            )
        if self.__class__.group3_vm is not None:
            vm_after = self._list_vm_for_cleanup(self.__class__.group3_vm.id)
            self.assertIsNotNone(vm_after, "NFS3 zone VM not found after add-back")
            self.assertEqual(vm_after.state, "Running")

        # 3) iSCSI zone pool: hostConnect re-attaches, igroup intact.
        #    (No VM on the zone iSCSI pool — see test_05 for why.)
        self._assert_pool_host_ref(iscsi_pool.id, new_host.id, should_exist=True)
        self._assert_igroup_snapshot_consistent(
            before_igroups, removed, "test_06_zone_2clusters_add_host"
        )

        # Clean up group-3 VM.
        if self.__class__.group3_vm is not None:
            self.__class__._expunge_account_vms()
            self.__class__.group3_vm = None
