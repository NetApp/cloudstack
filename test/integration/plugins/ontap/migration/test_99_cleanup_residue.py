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

"""Remove what the migration suites left behind, then check it is gone.

Every migration suite cleans up after its last case. This file is for what
an earlier run left because it was killed before its own cleanup ran.

It removes only what this environment created, and it never touches objects
that another machine may have created on a shared filer. Ownership is proven
from this CloudStack's database (see helpers/residue_cleanup.py).

Tag: cleanup_residue. It is not part of the migration batch.

Usage (from the cloudstack root):
  nose_compat.py --with-marvin --marvin-config=<ontap.cfg> \\
      test/integration/plugins/ontap/migration/test_99_cleanup_residue.py \\
      -a tags=cleanup_residue
"""

import logging
import time
from urllib.parse import urlparse

from nose.plugins.attrib import attr

from marvin.lib.common import get_zone

from migration_test_base import OntapMigrationTestBase
from ontap_test_base import OntapRestClient, get_datacenter_config

logger = logging.getLogger("OntapMigrationResidueCleanup")


class TestOntapMigrationResidueCleanup(OntapMigrationTestBase):
    """Runs the shared residue sweep on its own."""

    @classmethod
    def setUpClass(cls):
        # The normal setUpClass creates an account, pools and VMs. This one
        # needs only what the sweep reads.
        testclient = cls.getClsTestClient()
        cls.apiClient = testclient.getApiClient()
        cls.dbConnection = testclient.getDbConnection()
        cls.config_data = get_datacenter_config(testclient, cls)
        ontap_cfg = cls.config_data.get("ontap", {})
        cls.ontap = OntapRestClient(
            ontap_cfg.get("storageIP", ""),
            ontap_cfg.get("username", ""),
            ontap_cfg.get("password", ""),
        )
        cls.svm_name = ontap_cfg.get("svmName", "")
        cls.zone = get_zone(
            cls.apiClient, cls.config_data["zones"][0]["name"]
        )
        cls.created_pools = []
        cls.created_volumes = []
        cls.created_vms = []
        cls._cleanup = []
        cls.account = None
        cls.kvm_hosts_ssh_creds = []
        for zone in cls.config_data.get("zones", []):
            for pod in zone.get("pods", []):
                for cluster in pod.get("clusters", []):
                    for host_cfg in cluster.get("hosts", []):
                        host_ip = urlparse(
                            host_cfg.get("url", "")).hostname or ""
                        if host_ip:
                            cls.kvm_hosts_ssh_creds.append({
                                "host": host_ip,
                                "user": host_cfg.get("username", "root"),
                                "password": host_cfg.get("password", ""),
                            })

    @classmethod
    def tearDownClass(cls):
        # Nothing was created here, so only the sweep is needed.
        cls._cleanup_all_residue()

    @attr(tags=["ontap_migration", "cleanup_residue"],
          required_hardware=True)
    def test_01_remove_residue(self):
        """Remove our leftovers, then check that none remain."""
        cls = self.__class__
        cls._cleanup_all_residue()

        # Deleting a pool is asynchronous. Give CloudStack a moment to drop
        # it from the list before judging the result.
        deadline = time.time() + 180
        while True:
            pools = [
                pool for pool in (cls._list_pools() or [])
                if str(getattr(pool, "name", "")).startswith(cls.POOL_PREFIX)
            ]
            if not pools or time.time() >= deadline:
                break
            time.sleep(5)
        self.assertEqual(
            [], [pool.name for pool in pools],
            "OntapMigration pools remain in CloudStack",
        )
        self.assertEqual(
            [], [vm.name for vm in cls._test_vms()],
            "Test VMs remain in CloudStack",
        )

    @classmethod
    def _list_pools(cls):
        from marvin.lib.common import list_storage_pools
        return list_storage_pools(cls.apiClient, zoneid=cls.zone.id)
