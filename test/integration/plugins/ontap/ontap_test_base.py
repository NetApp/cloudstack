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
Shared base class and helper utilities for NetApp ONTAP Marvin integration tests.

Provides:
  OntapRestClient    - thin wrapper around the ONTAP REST API (NFS + iSCSI methods)
  _parse_pool_details - converts a StoragePool details attribute to a plain dict
  OntapTestBase      - base cloudstackTestCase with common tearDownClass,
                       _poll_pool_state, _poll_vm_state, _create_volume,
                       _delete_pool and the template-cache assertions (every
                       ONTAP ROOT volume on KVM is cloned from the primary
                       template cache)
"""

import logging
import os
import random
import re
import requests
import shlex
import socket
import sys
import time
import urllib3
import uuid
from unittest import SkipTest
from urllib.parse import quote, urlparse

from marvin.cloudstackAPI import (
    cancelStorageMaintenance,
    createNetwork as createNetworkAPI,
    createVolume as createVolumeAPI,
    deleteNetwork as deleteNetworkAPI,
    deleteStoragePool as deleteStoragePoolAPI,
    deleteVolume as deleteVolumeAPI,
    deployVirtualMachine as deployVirtualMachineAPI,
    destroyVirtualMachine as destroyVirtualMachineAPI,
    destroyVolume as destroyVolumeAPI,
    detachVolume as detachVolumeAPI,
    enableStorageMaintenance,
    listDiskOfferings as listDiskOfferingsAPI,
    listNetworkOfferings as listNetworkOfferingsAPI,
    listNetworks as listNetworksAPI,
    listRouters as listRoutersAPI,
    listServiceOfferings as listServiceOfferingsAPI,
    listTemplates as listTemplatesAPI,
    listVirtualMachines as listVirtualMachinesAPI,
    listVolumes as listVolumesAPI,
    startVirtualMachine as startVirtualMachineAPI,
    stopVirtualMachine as stopVirtualMachineAPI,
    resizeVolume as resizeVolumeAPI,
    updateServiceOffering as updateServiceOfferingAPI,
    updateStoragePool as updateStoragePoolAPI,
)
from marvin.cloudstackAPI import listHosts as listHostsAPI
from marvin.cloudstackException import CloudstackAPIException
from marvin.cloudstackTestCase import cloudstackTestCase
from marvin.jsonHelper import jsonDump
from marvin.lib.base import Account, DiskOffering, ServiceOffering
from marvin.sshClient import SshClient
from marvin.lib.common import (
    get_domain, get_zone, list_clusters, list_storage_pools,
)
from marvin.lib.utils import cleanup_resources

from helpers import kvm_host
from helpers import template_cache_util as tcu

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger("OntapTestBase")


def configure_console_logging(log, level=logging.INFO):
    """Send INFO/WARNING/ERROR from *log* to stdout for live test-run visibility."""
    if any(isinstance(h, logging.StreamHandler) for h in log.handlers):
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
    ))
    handler.setLevel(level)
    log.addHandler(handler)
    if log.level == logging.NOTSET or log.level > level:
        log.setLevel(level)
    log.propagate = False


def enable_live_logging(test_cls):
    """Attach stdout handlers to OntapTestBase and the test module logger."""
    configure_console_logging(logger)
    if test_cls is not None:
        mod = sys.modules.get(test_cls.__module__)
        if mod is not None:
            mod_logger = getattr(mod, "logger", None)
            if mod_logger is not None:
                configure_console_logging(mod_logger)


def log_progress(log, level, msg, *args):
    """Log to Marvin files and stdout so long polls remain visible."""
    text = msg % args if args else msg
    getattr(log, level)(text)
    print("[%s] %s" % (level.upper(), text), flush=True)


def get_datacenter_config(testclient, test_cls):
    """
    Return the --marvin-config file (e.g. ontap.cfg) as a plain dict.

    Marvin injects the datacenter config as ``test_cls.config``.  The separate
    ``getParsedTestDataConfig()`` API defaults to test_data.py and does not
    contain ontap/cloudstack/zones sections from ontap.cfg.
    """
    if getattr(test_cls, "config", None):
        return jsonDump.dump(test_cls.config)
    cfg = testclient.getParsedTestDataConfig() or {}
    if cfg.get("ontap") or cfg.get("cloudstack") or cfg.get("zones"):
        return cfg
    return cfg


def is_configured(value):
    """Return whether a config value is non-empty and not a placeholder."""
    return value is not None and str(value).strip() != "" and not (
        str(value).startswith("<<") and str(value).endswith(">>")
    )


def normalize_template_name(name):
    """Normalize common KVM template name variants for comparison."""
    if not name:
        return ""
    normalized = " ".join(name.lower().strip().split())
    return normalized.replace("(64 bit)", "(64-bit)").replace(
        "(64bit)", "(64-bit)"
    )


def list_kvm_templates(api_client, zone_id):
    """Return every KVM template visible in a zone."""
    cmd = listTemplatesAPI.listTemplatesCmd()
    cmd.templatefilter = "all"
    cmd.listall = True
    cmd.zoneid = zone_id
    return [
        template for template in (api_client.listTemplates(cmd) or [])
        if str(getattr(template, "hypervisor", "")).lower() == "kvm"
    ]


def find_kvm_template(api_client, zone_id, template_name):
    """Find a KVM template by normalized name."""
    target = normalize_template_name(template_name)
    for template in list_kvm_templates(api_client, zone_id):
        if normalize_template_name(template.name) == target:
            return template
    return None


def host_aliases(url):
    """Return the DNS name and resolved IP represented by a host URL."""
    hostname = urlparse(url).hostname or url
    aliases = {hostname}
    try:
        aliases.add(socket.gethostbyname(hostname))
    except (socket.error, UnicodeError):
        pass
    return {alias for alias in aliases if alias}


def map_hosts_by_address(hosts):
    """Index CloudStack hosts by both reported IP address and name."""
    addresses = {}
    for host in hosts or []:
        for attribute in ("ipaddress", "name"):
            value = getattr(host, attribute, None)
            if value:
                addresses[value] = host
    return addresses


def get_ready_hosts(hosts):
    """Return hosts that are Up and enabled for resource allocation."""
    return [
        host for host in (hosts or [])
        if str(getattr(host, "state", "")).lower() == "up"
        and str(getattr(host, "resourcestate", "Enabled")).lower() == "enabled"
    ]


# ---------------------------------------------------------------------------
# Pool detail helper
# ---------------------------------------------------------------------------

def _parse_pool_details(pool):
    details_raw = getattr(pool, "details", None)
    if not details_raw:
        return {}
    if isinstance(details_raw, dict):
        return details_raw
    if isinstance(details_raw, list):
        return {d.name: d.value for d in details_raw}
    return {
        k: v for k, v in vars(details_raw).items()
        if not k.startswith("_") and k != "typeInfo"
    }


def _list_vms_cmd(vm_id):
    cmd = listVirtualMachinesAPI.listVirtualMachinesCmd()
    cmd.id = vm_id
    cmd.listall = True
    return cmd


def _list_vols_for_vm(vm_id):
    cmd = listVolumesAPI.listVolumesCmd()
    cmd.virtualmachineid = vm_id
    cmd.listall = True
    return cmd


# ---------------------------------------------------------------------------
# ONTAP REST helper
# ---------------------------------------------------------------------------

class OntapRestClient:
    """Thin wrapper around the ONTAP REST API for backend validation."""

    def __init__(self, storage_ip, username, password, port=443):
        self._base = "https://%s:%d/api" % (storage_ip, port)
        self._auth = (username, password)

    def _get(self, path, params=None):
        url = self._base + path
        for attempt in range(1, 4):
            try:
                resp = requests.get(url, auth=self._auth, params=params,
                                    verify=False, timeout=30)
                break
            except (requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout):
                if attempt == 3:
                    raise
                logger.warning(
                    "Transient ONTAP REST GET failure for %s; retrying "
                    "(attempt %d of 3)", path, attempt + 1,
                )
                time.sleep(attempt)
        resp.raise_for_status()
        return resp.json()

    def _delete(self, path, params=None):
        url = self._base + path
        resp = requests.delete(url, auth=self._auth, params=params,
                               verify=False, timeout=30)
        self._raise_http(resp)
        return self._response_data(resp)

    @staticmethod
    def _response_data(resp):
        """Return response JSON, including async job UUID from Location."""
        if resp.content:
            try:
                return resp.json()
            except ValueError:
                pass
        location = resp.headers.get("Location", "")
        marker = "/cluster/jobs/"
        if marker in location:
            return {"job": {"uuid": location.split(marker, 1)[1].split("?", 1)[0]}}
        return None

    def _raise_http(self, resp):
        if resp.ok:
            return
        body = ""
        try:
            body = resp.text
        except Exception:
            body = ""
        raise requests.HTTPError(
            "%s Client Error: %s for url: %s body: %s"
            % (resp.status_code, resp.reason, resp.url, body),
            response=resp,
        )

    def _patch(self, path, payload=None, params=None, json_body=None, timeout=60):
        url = self._base + path
        body = json_body if json_body is not None else payload
        resp = requests.patch(
            url, auth=self._auth, params=params, json=body,
            verify=False, timeout=timeout,
        )
        self._raise_http(resp)
        return self._response_data(resp)

    def _post(self, path, params=None, data=None, json_body=None, timeout=60,
              headers=None, files=None):
        url = self._base + path
        resp = requests.post(
            url, auth=self._auth, params=params, data=data, json=json_body,
            headers=headers, files=files, verify=False, timeout=timeout,
        )
        self._raise_http(resp)
        return self._response_data(resp)

    def _volume_uuid(self, vol_name):
        vol = self.get_volume(vol_name)
        return (vol or {}).get("uuid")

    def _files_path(self, vol_uuid, filename):
        encoded = quote("/" + filename.lstrip("/"), safe="")
        return "/storage/volumes/%s/files/%s" % (vol_uuid, encoded)

    def _wait_for_job(self, response, timeout=120):
        """Wait for an asynchronous ONTAP response, if it contains a job."""
        job = (response or {}).get("job") or {}
        job_uuid = job.get("uuid")
        if not job_uuid:
            return response
        deadline = time.time() + timeout
        while time.time() < deadline:
            current = self._get("/cluster/jobs/%s" % job_uuid)
            state = (current.get("state") or "").lower()
            if state == "success":
                return current
            if state in ("failure", "failed", "error"):
                message = current.get("message") or "unknown ONTAP job failure"
                raise RuntimeError("ONTAP job %s failed: %s" % (job_uuid, message))
            time.sleep(2)
        raise RuntimeError("Timed out waiting for ONTAP job %s" % job_uuid)

    def _svm_aggregates(self, svm_name):
        """Return detailed aggregate records assigned to an SVM."""
        svms = self._get(
            "/svm/svms",
            params={"name": svm_name, "fields": "aggregates"},
        ).get("records", [])
        if not svms:
            raise RuntimeError("ONTAP SVM '%s' was not found" % svm_name)
        aggregates = []
        for aggregate in svms[0].get("aggregates", []):
            uuid = aggregate.get("uuid")
            if not uuid:
                continue
            aggregates.append(self._get(
                "/storage/aggregates/%s" % uuid,
                params={"fields": "name,uuid,state,space.block_storage.available"},
            ))
        return aggregates

    def max_online_aggregate_available_bytes(self, svm_name):
        """Return the largest free-space value among assigned online aggregates."""
        available = []
        for aggregate in self._svm_aggregates(svm_name):
            if (aggregate.get("state") or "").lower() != "online":
                continue
            free = (aggregate.get("space", {})
                    .get("block_storage", {}).get("available"))
            if free is not None:
                available.append(int(float(free)))
        if not available:
            raise RuntimeError(
                "SVM '%s' has no online aggregate with space data" % svm_name
            )
        return max(available)

    def create_flexvol(self, svm_name, volume_name, size_bytes, nas_path=True):
        """Create a thin FlexVol directly on a suitable SVM aggregate."""
        suitable = []
        for aggregate in self._svm_aggregates(svm_name):
            free = (aggregate.get("space", {})
                    .get("block_storage", {}).get("available"))
            if ((aggregate.get("state") or "").lower() == "online"
                    and free is not None and int(float(free)) > int(size_bytes)):
                suitable.append((int(float(free)), aggregate))
        if not suitable:
            raise RuntimeError(
                "No ONTAP aggregate can hold FlexVol '%s'" % volume_name
            )
        aggregate = max(suitable, key=lambda item: item[0])[1]
        request = {
            "name": volume_name,
            "svm": {"name": svm_name},
            "size": int(size_bytes),
            "aggregates": [{"name": aggregate.get("name")}],
            "guarantee": {"type": "none"},
        }
        if nas_path:
            request["nas"] = {"path": "/" + volume_name}
        response = self._post(
            "/storage/volumes",
            params={"return_timeout": 15},
            json_body=request,
        )
        self._wait_for_job(response)
        deadline = time.time() + 120
        while time.time() < deadline:
            volume = self.get_volume(volume_name)
            if volume is not None:
                return volume
            time.sleep(2)
        raise RuntimeError(
            "FlexVol '%s' was not visible after creation" % volume_name
        )

    def offline_and_delete_volume(self, name):
        """Offline and delete a FlexVol directly; no-op when already absent."""
        volume = self.get_volume(name)
        if not volume:
            return
        uuid = volume.get("uuid")
        if not uuid:
            raise RuntimeError("FlexVol '%s' has no UUID" % name)
        if (volume.get("nas") or {}).get("path"):
            response = self._patch(
                "/storage/volumes/%s" % uuid,
                params={"return_timeout": 15},
                json_body={"nas": {"path": ""}},
            )
            self._wait_for_job(response)
        if (volume.get("state") or "").lower() != "offline":
            response = self._patch(
                "/storage/volumes/%s" % uuid,
                params={"return_timeout": 15},
                json_body={"state": "offline"},
            )
            self._wait_for_job(response)
        response = self._delete(
            "/storage/volumes/%s" % uuid,
            params={"return_timeout": 15},
        )
        self._wait_for_job(response)
        deadline = time.time() + 120
        while time.time() < deadline:
            if self.get_volume(name) is None:
                return
            time.sleep(2)
        raise RuntimeError("FlexVol '%s' still exists after deletion" % name)

    def reassign_volume_export_policy(self, volume_name, policy_name="default"):
        """Assign a FlexVol to another export policy before deleting its policy."""
        volume = self.get_volume(volume_name)
        if not volume:
            raise RuntimeError("FlexVol '%s' was not found" % volume_name)
        uuid = volume.get("uuid")
        if not uuid:
            raise RuntimeError("FlexVol '%s' has no UUID" % volume_name)
        response = self._patch(
            "/storage/volumes/%s" % uuid,
            params={"return_timeout": 15},
            json_body={"nas": {"export_policy": {"name": policy_name}}},
        )
        self._wait_for_job(response)

    def create_igroup(self, svm_name, igroup_name, initiator_iqn):
        """Create an ONTAP igroup holding a single initiator."""
        self._post(
            "/protocols/san/igroups",
            json_body={
                "svm": {"name": svm_name},
                "name": igroup_name,
                "os_type": "linux",
                "protocol": "iscsi",
                "initiators": [{"name": initiator_iqn}],
            },
        )
        igroup = self.get_igroup(svm_name, igroup_name)
        if igroup is None:
            raise RuntimeError(
                "ONTAP igroup '%s' absent right after creation" % igroup_name
            )
        return igroup

    def delete_igroup(self, svm_name, igroup_name):
        """Delete an ONTAP igroup by name; no-op when already absent."""
        igroup = self.get_igroup(svm_name, igroup_name)
        if not igroup:
            return
        uuid = igroup.get("uuid")
        if not uuid:
            raise RuntimeError("ONTAP igroup '%s' has no UUID" % igroup_name)
        self._delete("/protocols/san/igroups/%s" % uuid)

    def create_lun_map(self, svm_name, lun_path, igroup_name):
        """Map an existing LUN to an existing igroup."""
        response = self._post(
            "/protocols/san/lun-maps",
            params={"return_timeout": 15},
            json_body={
                "svm": {"name": svm_name},
                "lun": {"name": lun_path},
                "igroup": {"name": igroup_name},
            },
        )
        self._wait_for_job(response)

    def delete_lun_map(self, lun_map):
        """Delete one LUN map returned by list_lun_maps_for_volume."""
        lun_uuid = lun_map.get("lun", {}).get("uuid")
        igroup_uuid = lun_map.get("igroup", {}).get("uuid")
        if not lun_uuid or not igroup_uuid:
            raise RuntimeError("ONTAP LUN map is missing LUN or igroup UUID")
        self._delete(
            "/protocols/san/lun-maps/%s/%s" % (lun_uuid, igroup_uuid)
        )

    def check_connection(self):
        """Return basic cluster data when the ONTAP REST endpoint is ready."""
        return self._get("/cluster", params={"fields": "name,uuid"})

    def delete_volume(self, name):
        """Delete the ONTAP FlexVol with the given name. No-op if not found."""
        data = self._get("/storage/volumes", params={"name": name})
        records = data.get("records", [])
        if not records:
            return
        uuid = records[0].get("uuid")
        if uuid:
            self._delete("/storage/volumes/%s" % uuid)

    def delete_export_policy(self, name):
        """Delete the NFS export policy with the given name. No-op if not found."""
        data = self._get("/protocols/nfs/export-policies", params={"name": name})
        records = data.get("records", [])
        if not records:
            return
        policy_id = records[0].get("id")
        if policy_id:
            self._delete("/protocols/nfs/export-policies/%s" % policy_id)

    # -- SVM-scoped helpers used by helpers/residue_cleanup.py -------------
    # They always pass svm.name, so an object with the same name in another
    # SVM on a shared filer can never be matched.

    def list_volumes(self, svm_name, name_glob):
        """[{"name", "create_time"}] of the FlexVols of one SVM matching a glob."""
        data = self._get("/storage/volumes",
                         params={"svm.name": svm_name, "name": name_glob,
                                 "fields": "name,create_time",
                                 "max_records": 1000})
        return [{"name": r.get("name"), "create_time": r.get("create_time")}
                for r in data.get("records", []) if r.get("name")]

    def list_lun_paths_in_volume(self, svm_name, volume_name):
        """Full paths of the LUNs inside one FlexVol of one SVM."""
        return [lun.get("name") for lun in
                self.list_luns_in_volume(svm_name, volume_name)
                if lun.get("name")]

    def delete_flexvol_in_svm(self, svm_name, name):
        """Unmount, offline and delete one FlexVol of one SVM. No-op if gone."""
        data = self._get("/storage/volumes",
                         params={"svm.name": svm_name, "name": name,
                                 "fields": "uuid,state,nas.path"})
        records = data.get("records", [])
        if not records:
            return
        volume = records[0]
        uuid = volume.get("uuid")
        if not uuid:
            raise RuntimeError("FlexVol '%s' has no UUID" % name)
        if (volume.get("nas") or {}).get("path"):
            self._wait_for_job(self._patch(
                "/storage/volumes/%s" % uuid,
                params={"return_timeout": 15},
                json_body={"nas": {"path": ""}},
            ))
        if (volume.get("state") or "").lower() != "offline":
            self._wait_for_job(self._patch(
                "/storage/volumes/%s" % uuid,
                params={"return_timeout": 15},
                json_body={"state": "offline"},
            ))
        self._wait_for_job(self._delete(
            "/storage/volumes/%s" % uuid, params={"return_timeout": 15},
        ))

    def list_export_policy_names(self, svm_name, name_glob):
        """Names of the NFS export policies of one SVM that match a glob."""
        data = self._get("/protocols/nfs/export-policies",
                         params={"svm.name": svm_name, "name": name_glob,
                                 "max_records": 1000})
        return [r.get("name") for r in data.get("records", [])
                if r.get("name")]

    def export_policy_clients(self, svm_name, name):
        """Client matches in the rules of one export policy, or None if absent."""
        data = self._get("/protocols/nfs/export-policies",
                         params={"svm.name": svm_name, "name": name})
        records = data.get("records", [])
        if not records or records[0].get("id") is None:
            return None
        rules = self._get(
            "/protocols/nfs/export-policies/%s/rules" % records[0]["id"],
            params={"fields": "clients.match", "max_records": 1000},
        )
        clients = set()
        for rule in rules.get("records", []):
            for client in rule.get("clients") or []:
                if client.get("match"):
                    clients.add(str(client["match"]))
        return clients

    def delete_export_policy_in_svm(self, svm_name, name):
        """Delete one NFS export policy of one SVM. No-op if gone."""
        data = self._get("/protocols/nfs/export-policies",
                         params={"svm.name": svm_name, "name": name})
        records = data.get("records", [])
        if records and records[0].get("id") is not None:
            self._delete("/protocols/nfs/export-policies/%s"
                         % records[0]["id"])

    def list_igroup_names(self, svm_name):
        """Names of the igroups of one SVM."""
        data = self._get("/protocols/san/igroups",
                         params={"svm.name": svm_name, "fields": "name",
                                 "max_records": 1000})
        return [r.get("name") for r in data.get("records", [])
                if r.get("name")]

    def igroup_lun_map_count(self, svm_name, igroup_name):
        """How many LUN maps one igroup of one SVM has."""
        data = self._get("/protocols/san/lun-maps",
                         params={"svm.name": svm_name,
                                 "igroup.name": igroup_name,
                                 "fields": "lun.name", "max_records": 1000})
        return len(data.get("records", []))

    def lun_wwids(self, svm_name):
        """WWIDs ("600a0980...") of every LUN in one SVM."""
        data = self._get("/storage/luns",
                         params={"svm.name": svm_name,
                                 "fields": "serial_number",
                                 "max_records": 5000})
        return {
            "600a0980%s" % str(r["serial_number"]).encode("utf-8").hex()
            for r in data.get("records", []) if r.get("serial_number")
        }

    def get_volume(self, name):
        """Return the ONTAP FlexVol record for the given name, or None."""
        data = self._get("/storage/volumes", params={"name": name})
        records = data.get("records", [])
        if not records:
            return None
        uuid = records[0].get("uuid")
        if uuid:
            return self._get("/storage/volumes/%s" % uuid,
                             params={
                                 "fields": (
                                     "name,uuid,state,space.size,space.used,"
                                     "space.snapshot.reserve_percent,"
                                     "nas.path,nas.export_policy"
                                 )
                             })
        return records[0]

    # -- NFS helpers ---------------------------------------------------------

    def get_export_policy(self, name):
        """Return the ONTAP NFS export policy record for the given name, or None."""
        data = self._get("/protocols/nfs/export-policies", params={"name": name})
        records = data.get("records", [])
        if not records:
            return None
        policy_id = records[0].get("id")
        if policy_id:
            return self._get(
                "/protocols/nfs/export-policies/%s" % policy_id,
                params={"fields": "name,svm,rules"}
            )
        return records[0]

    def get_data_lifs(self, svm_name):
        """Return a list of NFS data LIF IP addresses for the given SVM."""
        data = self._get(
            "/network/ip/interfaces",
            params={"svm.name": svm_name, "services": "data-nfs",
                    "fields": "ip,name"}
        )
        records = data.get("records", [])
        return [r.get("ip", {}).get("address")
                for r in records if r.get("ip", {}).get("address")]

    def get_iscsi_data_lifs(self, svm_name):
        """Return iSCSI data LIF addresses for the given SVM."""
        data = self._get(
            "/network/ip/interfaces",
            params={"svm.name": svm_name, "services": "data-iscsi",
                    "fields": "ip,name"}
        )
        return [r.get("ip", {}).get("address")
                for r in data.get("records", [])
                if r.get("ip", {}).get("address")]

    def get_iscsi_target_iqn(self, svm_name):
        """Return the SVM iSCSI target IQN, or None when the service is absent."""
        data = self._get(
            "/protocols/san/iscsi/services",
            params={"svm.name": svm_name, "fields": "target",
                    "max_records": 1}
        )
        records = data.get("records", [])
        if not records:
            return None
        return (records[0].get("target") or {}).get("name")

    # -- iSCSI helpers -------------------------------------------------------

    def get_igroup(self, svm_name, igroup_name):
        """Return the ONTAP igroup record, or None if not found."""
        data = self._get("/protocols/san/igroups",
                         params={"svm.name": svm_name, "name": igroup_name,
                                 "fields": "name,uuid,initiators"})
        records = data.get("records", [])
        return records[0] if records else None

    def get_lun(self, svm_name, lun_path):
        """Return the ONTAP LUN record for the given full path, or None."""
        data = self._get("/storage/luns",
                         params={"svm.name": svm_name, "name": lun_path,
                                 "fields": "name,uuid,serial_number,qos_policy,enabled,status,space.size"})
        records = data.get("records", [])
        return records[0] if records else None

    def list_luns_in_volume(self, svm_name, vol_name):
        """Return all LUN records whose path starts with /vol/{vol_name}/."""
        prefix = "/vol/%s/" % vol_name
        data = self._get("/storage/luns",
                         params={"svm.name": svm_name,
                                 "fields": "name,uuid,enabled,status,space.size,serial_number"})
        return [r for r in data.get("records", [])
                if r.get("name", "").startswith(prefix)]

    def list_luns_with_clone(self, svm_name, vol_name):
        """Return LUN records in the FlexVol, including ``clone`` when supported.

        Some ONTAP builds reject ``clone`` in the ``fields`` query parameter on
        ``/storage/luns``; fall back to ``list_luns_in_volume`` in that case.
        """
        prefix = "/vol/%s/" % vol_name
        try:
            data = self._get("/storage/luns",
                             params={"svm.name": svm_name,
                                     "fields": "name,uuid,clone,space.size"})
            return [r for r in data.get("records", [])
                    if r.get("name", "").startswith(prefix)]
        except Exception:
            return self.list_luns_in_volume(svm_name, vol_name)

    def delete_snapshot(self, vol_name, snap_name):
        """Delete one FlexVol snapshot by name.  Returns False if not found."""
        vol = self.get_volume(vol_name)
        if not vol:
            return False
        for snap in self.list_snapshots(vol_name):
            if snap.get("name") == snap_name:
                self._delete("/storage/volumes/%s/snapshots/%s"
                             % (vol["uuid"], snap["uuid"]))
                return True
        return False

    def list_lun_maps_for_volume(self, svm_name, vol_name):
        """Return all LUN-map records for LUNs residing in the given FlexVol."""
        prefix = "/vol/%s/" % vol_name
        data = self._get("/protocols/san/lun-maps",
                         params={"svm.name": svm_name,
                                 "fields": "lun.name,lun.uuid,igroup.name,"
                                           "igroup.uuid,logical_unit_number"})
        return [r for r in data.get("records", [])
                if r.get("lun", {}).get("name", "").startswith(prefix)]

    def list_lun_maps_for_igroup(self, svm_name, igroup_name):
        """Return the names of all LUNs currently mapped to the igroup."""
        data = self._get("/protocols/san/lun-maps",
                         params={"svm.name": svm_name,
                                 "igroup.name": igroup_name,
                                 "fields": "lun.name"})
        return [r.get("lun", {}).get("name", "")
                for r in data.get("records", [])]

    # -- NFS file helpers ----------------------------------------------------

    def list_files_in_volume(self, vol_name, path="/"):
        """Return a list of file names at ``path`` inside the named FlexVol.

        Uses the ONTAP REST file-system API:
          GET /api/storage/volumes/{uuid}/files/{url_encoded_path}

        The path must appear in the URL (not as a query parameter).  The root
        directory is represented as ``%2F``.

        Returns an empty list if the volume does not exist, the path is empty,
        or the request fails.
        """
        vol = self.get_volume(vol_name)
        if not vol:
            return []
        vol_uuid = vol.get("uuid", "")
        if not vol_uuid:
            return []
        # URL-encode the path component (/ → %2F) and embed it in the URL.
        encoded_path = quote(path, safe="")
        try:
            resp = self._get(
                "/storage/volumes/%s/files/%s" % (vol_uuid, encoded_path),
                params={"fields": "name,type", "max_records": "500"}
            )
        except Exception:
            return []
        return [r.get("name", "") for r in resp.get("records", [])
                if r.get("name") not in (".", "..")]

    def get_nfs_file(self, vol_name, file_name):
        """Return one file record, including its QoS policy, or None.

        Listing the FlexVol root returns no children on this ONTAP, so a
        name match there looks like a missing policy. Reading the file
        path returns one record whose path is the file name.
        """
        vol = self.get_volume(vol_name)
        if not vol or not vol.get("uuid"):
            return None
        encoded = quote(str(file_name), safe="")
        try:
            resp = self._get(
                "/storage/volumes/%s/files/%s" % (vol["uuid"], encoded),
                params={
                    "fields": "name,path,qos_policy",
                    "return_metadata": "true",
                },
            )
        except Exception:
            resp = None
        record = self._nfs_file_record(resp, file_name)
        if record is not None:
            return record
        try:
            resp = self._get(
                "/storage/volumes/%s/files" % vol["uuid"],
                params={
                    "path": "/",
                    "name": str(file_name),
                    "fields": "name,path,qos_policy",
                    "max_records": "20",
                },
            )
        except Exception:
            return None
        return self._nfs_file_record(resp, file_name)

    def _nfs_file_record(self, resp, file_name):
        if not isinstance(resp, dict):
            return None
        records = resp.get("records")
        if records is None and (
            resp.get("path") or resp.get("name") or resp.get("qos_policy")
        ):
            records = [resp]
        wanted = str(file_name).strip("/")
        for record in records or []:
            candidates = []
            for value in (record.get("name"), record.get("path")):
                if not value:
                    continue
                text = str(value).strip("/")
                candidates.extend((text, text.rsplit("/", 1)[-1]))
            if wanted in candidates:
                return record
        return None

    def get_qos_policy(self, svm_name, policy_name):
        """Return the named SVM QoS policy, or None when ONTAP has no match."""
        data = self._get(
            "/storage/qos/policies",
            params={
                "svm.name": svm_name,
                "name": policy_name,
                "fields": "name,uuid,object_count,fixed",
            },
        )
        records = data.get("records", [])
        return records[0] if records else None

    def delete_qos_policy(self, svm_name, policy_name):
        """Delete one SVM QoS policy by name. No-op when it is already gone."""
        policy = self.get_qos_policy(svm_name, policy_name)
        if not policy:
            return
        policy_uuid = policy.get("uuid")
        if not policy_uuid:
            return
        self._delete("/storage/qos/policies/%s" % policy_uuid)

    def is_all_flash(self):
        """True when every cluster node reports is_all_flash_optimized."""
        data = self._get(
            "/cluster/nodes",
            params={"fields": "name,is_all_flash_optimized"},
        )
        records = [r for r in data.get("records", []) if r]
        if not records:
            raise RuntimeError(
                "ONTAP returned no cluster nodes; cannot tell AFF from FAS"
            )
        return all(bool(node.get("is_all_flash_optimized")) for node in records)

    def _unmap_lun(self, svm_name, lun_uuid):
        """Best-effort removal of all lun-maps for a LUN UUID."""
        try:
            maps = self._get(
                "/protocols/san/lun-maps",
                params={
                    "svm.name": svm_name,
                    "lun.uuid": lun_uuid,
                    "fields": "lun.uuid,igroup.uuid",
                },
            )
            for lun_map in maps.get("records", []):
                mapped_lun = lun_map.get("lun", {}).get("uuid") or lun_uuid
                igroup_uuid = lun_map.get("igroup", {}).get("uuid")
                if not igroup_uuid:
                    continue
                try:
                    self._delete(
                        "/protocols/san/lun-maps/%s/%s"
                        % (mapped_lun, igroup_uuid)
                    )
                except Exception:
                    pass
        except Exception:
            pass

    def _offline_lun(self, svm_name, lun_path, lun_uuid):
        """Take LUN offline. Lab ONTAP rejects allow_delete_online."""
        try:
            self._patch(
                "/storage/luns/%s" % lun_uuid,
                payload={"enabled": False, "status": {"state": "offline"}},
            )
        except Exception:
            try:
                self._patch(
                    "/storage/luns/%s" % lun_uuid,
                    payload={"enabled": False},
                )
            except Exception:
                return
        deadline = time.time() + 60
        while time.time() < deadline:
            cur = self.get_lun(svm_name, lun_path)
            if not cur:
                return
            state = (
                (cur.get("status") or {}).get("state")
                or ("online" if cur.get("enabled") else "offline")
            )
            if str(state).lower() == "offline" or cur.get("enabled") is False:
                return
            time.sleep(2)

    def _delete_lun_clones(self, svm_name, parent_uuid):
        """Delete FlexClone child LUNs so the parent cache LUN can be removed."""
        try:
            data = self._get(
                "/storage/luns",
                params={
                    "svm.name": svm_name,
                    "fields": "name,uuid,clone",
                },
            )
        except Exception:
            return
        for child in data.get("records", []):
            clone = child.get("clone") or {}
            source = clone.get("source") or {}
            if source.get("uuid") != parent_uuid:
                continue
            child_path = child.get("name")
            child_uuid = child.get("uuid")
            if not child_path or not child_uuid:
                continue
            self._unmap_lun(svm_name, child_uuid)
            self._offline_lun(svm_name, child_path, child_uuid)
            try:
                self._delete("/storage/luns/%s" % child_uuid)
            except Exception:
                pass

    def delete_lun(self, svm_name, lun_path):
        """Unmap + offline + delete a LUN by full path. No-op if missing."""
        lun = self.get_lun(svm_name, lun_path)
        if not lun:
            return False
        uuid = lun.get("uuid")
        if not uuid:
            return False

        # Mapped LUNs / FlexClone parents cannot be deleted until dependents go.
        self._unmap_lun(svm_name, uuid)
        self._delete_lun_clones(svm_name, uuid)
        self._offline_lun(svm_name, lun_path, uuid)
        if not self.get_lun(svm_name, lun_path):
            return True
        # Do not pass allow_delete_online — rejected on this ONTAP build.
        self._delete("/storage/luns/%s" % uuid)
        return True

    def write_file_in_volume(self, vol_name, filename, size_bytes,
                             chunk_bytes=512 * 1024):
        """Write *size_bytes* of incompressible data into a FlexVol file.

        Zeros compress to almost nothing on ONTAP, so the payload is random.
        The files API requires ``multipart/form-data`` and rejects writes
        larger than 1 MiB, so data is sent in chunks.  No VM, NFS mount, or
        CloudStack volume is required.
        """
        vol_uuid = self._volume_uuid(vol_name)
        if not vol_uuid:
            raise RuntimeError("ONTAP FlexVol '%s' not found" % vol_name)
        url_path = self._files_path(vol_uuid, filename)
        written = 0
        size_bytes = int(size_bytes)
        while written < size_bytes:
            chunk = min(int(chunk_bytes), size_bytes - written)
            files = {
                "file": (filename, os.urandom(chunk),
                         "application/octet-stream"),
            }
            self._post(
                url_path,
                params={"byte_offset": written, "overwrite": "true"},
                files=files,
                timeout=120,
            )
            written += chunk

    def delete_file_in_volume(self, vol_name, file_path):
        """Delete a file inside a FlexVol.

        ``file_path`` may be absolute (``/foo/bar``) or relative to the
        volume root. Returns True when the volume exists and the delete was
        issued. A missing file (404/409) is ignored so cleanup can retry.
        Returns False when the volume is gone.
        """
        vol_uuid = self._volume_uuid(vol_name)
        if not vol_uuid:
            return False
        try:
            self._delete(self._files_path(vol_uuid, file_path))
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if status not in (404, 409):
                raise
        return True

    def list_snapshots(self, vol_name):
        """Return FlexVol snapshot records (name, uuid) for the named volume.

        Uses ``GET /api/storage/volumes/{uuid}/snapshots``.  An empty list means
        the volume does not exist or has no snapshots.
        """
        vol = self.get_volume(vol_name)
        if not vol:
            return []
        vol_uuid = vol.get("uuid", "")
        if not vol_uuid:
            return []
        try:
            data = self._get(
                "/storage/volumes/%s/snapshots" % vol_uuid,
                params={"fields": "name,uuid", "max_records": "1000"},
            )
        except Exception:
            return []
        return list(data.get("records", []) or [])


# Invalid createStoragePool capacitybytes values.
# (label, value, alternative fragment groups; any one group may match)
# The API rejects zero, a negative number, special characters, and a decimal
# as an invalid capacitybytes. A build that reaches the plugin instead reports
# that capacity must be at least the ONTAP minimum.
INVALID_CAPACITYBYTES_CASES = (
    ("zero", 0, (("invalid value", "capacitybytes"), ("must be at least",))),
    ("negative", -1, (("invalid value", "capacitybytes"), ("must be at least",))),
    ("special-characters", "!@#$", (("invalid value", "capacitybytes"),)),
    ("decimal", "1.5", (("invalid value", "capacitybytes"),)),
)


def run_invalid_capacitybytes_rejections(test, create_pool, cleanup_pool, log):
    """Reject createStoragePool for every invalid capacitybytes value.

    create_pool(pool_name, capacitybytes) calls createStoragePool.
    cleanup_pool(pool, pool_name) removes a pool or FlexVol left behind.
    Failures are collected so every value is attempted.
    """
    test._sweep_tracked_pool2()
    failures = []
    for label, capacity, fragments in INVALID_CAPACITYBYTES_CASES:
        pool_name = test._throwaway_pool_name(
            "BadCap%s" % label.replace("-", "")
        )
        log_progress(
            log, "info",
            "Requesting pool '%s' with capacitybytes=%r (expect reject: %s)",
            pool_name, capacity, label,
        )
        created = None
        try:
            try:
                created = create_pool(pool_name, capacity)
                test.__class__.pool2 = created
                failures.append(
                    "[%s] createStoragePool succeeded for capacitybytes=%r"
                    % (label, capacity)
                )
            except CloudstackAPIException as exc:
                error_text = str(exc)
                log_progress(
                    log, "info",
                    "Rejected capacitybytes=%r for '%s': %s",
                    capacity, pool_name, error_text,
                )
                if not any(all(frag in error_text for frag in group)
                           for group in fragments):
                    failures.append(
                        "[%s] error matched none of %s, got: %s"
                        % (label, fragments, error_text)
                    )
            if created is None:
                try:
                    test._assert_no_pool_named(pool_name)
                except AssertionError as exc:
                    failures.append("[%s] %s" % (label, exc))
                if test.ontap.get_volume(pool_name) is not None:
                    failures.append(
                        "[%s] ONTAP FlexVol '%s' was created despite the "
                        "rejected pool create" % (label, pool_name)
                    )
        except SkipTest:
            raise
        except Exception as exc:
            failures.append(
                "[%s] %s: %s" % (label, type(exc).__name__, exc)
            )
        finally:
            cleanup_pool(created, pool_name)
    if failures:
        test.fail(
            "Invalid capacitybytes create was not rejected cleanly:\n%s"
            % "\n".join(failures)
        )


def _pool_matches_protocol(pool, details, protocol):
    """Return True if *pool* belongs to *protocol* (or *protocol* is None)."""
    if not protocol:
        return True
    want = protocol.upper()
    detail_proto = ((details or {}).get("protocol") or "").upper()
    if detail_proto:
        return detail_proto == want
    pool_type = (getattr(pool, "type", "") or "").lower()
    if want == "ISCSI":
        if pool_type == "networkfilesystem":
            return False
        return True
    if want == "NFS3":
        if "iscsi" in pool_type:
            return False
        return True
    return True


def pin_shared_system_offerings_to_tag(api_client, storage_tag):
    """Pin shared-storage CloudStack system offerings (VRs, SSVM, CPVM) to *storage_tag*.

    In CloudStack, untagged system offerings consider *every* Up cluster pool
    via random shuffle. Pinning them to the default NFS primary pool's tag
    (e.g. ``defaultPrim``) guarantees Virtual Routers spawned during concurrent
    iSCSI || NFS3 suites never land on transient ONTAP test pools.
    """
    if not storage_tag:
        return
    try:
        so_cmd = listServiceOfferingsAPI.listServiceOfferingsCmd()
        so_cmd.issystem = True
        system_offerings = api_client.listServiceOfferings(so_cmd) or []
    except Exception as exc:
        logger.warning(
            "pin_shared_system_offerings_to_tag: listServiceOfferings failed: %s"
            % exc
        )
        return

    for offering in system_offerings:
        storage_type = (getattr(offering, "storagetype", None) or "shared").lower()
        if storage_type != "shared":
            continue
        existing_tags = (
            getattr(offering, "storagetags", None)
            or getattr(offering, "tags", None)
            or ""
        ).strip()
        if existing_tags:
            continue
        try:
            upd = updateServiceOfferingAPI.updateServiceOfferingCmd()
            upd.id = offering.id
            upd.storagetags = storage_tag
            api_client.updateServiceOffering(upd)
            logger.info(
                "Pinned system offering '%s' (id=%s) to storage tag '%s'"
                % (getattr(offering, "name", offering.id), offering.id, storage_tag)
            )
        except Exception as exc:
            logger.warning(
                "Could not pin system offering '%s' to tag '%s': %s"
                % (getattr(offering, "name", offering.id), storage_tag, exc)
            )


# ---------------------------------------------------------------------------
# Unique iSCSI initiator names
# ---------------------------------------------------------------------------

_IQN_READ_CMD = (
    "awk -F= '/^InitiatorName=/{print $2}' "
    "/etc/iscsi/initiatorname.iscsi 2>/dev/null"
)
_IQN_IN_USE_CMD = (
    "for d in $(virsh list --name 2>/dev/null); do "
    "virsh dumpxml \"$d\" 2>/dev/null "
    "| grep -Eq 'iscsi|/dev/disk/by-(path|id)' && echo ISCSI_IN_USE; "
    "done; true"
)


def ensure_unique_iscsi_initiators(hosts, run, wait_host_up=None,
                                   ontap=None, svm_name=None,
                                   igroup_name=None):
    """Give every KVM host its own iSCSI initiator name.

    Hosts cloned from one image share /etc/iscsi/initiatorname.iscsi.
    ONTAP then drops one host's iSCSI session whenever the other logs in,
    LUNs stop appearing on the hosts, and mapping a LUN fails with
    "LUN already mapped to initiator(s) in this group", because the same
    initiator sits in two igroups.

    The first host of every duplicate group (ordered by IP) keeps its name.
    The others get a new one:
      1. refuse to continue if a running VM uses iSCSI disks on that host,
      2. log out of the sessions, write the new name, restart iscsid,
      3. delete the host's old igroup on ONTAP when it has no LUN maps,
      4. restart the CloudStack agent so it reports the new name.
    A host that is not a duplicate is not touched.

    hosts         objects with .id, .name and .ipaddress
    run           run(host, command) -> output text; raises on SSH failure
    wait_host_up  optional wait_host_up(host), called after the agent restart
    ontap         OntapRestClient, with svm_name and igroup_name(host_id),
                  used to remove the stale igroup
    Returns a list of (host, old_iqn, new_iqn) for the hosts that changed.
    """

    def read_iqn(host):
        for line in str(run(host, _IQN_READ_CMD) or "").splitlines():
            line = line.strip()
            if line.startswith("iqn."):
                return line
        return None

    by_iqn = {}
    for host in sorted(hosts, key=lambda h: str(getattr(h, "ipaddress", ""))):
        iqn = read_iqn(host)
        if iqn:
            by_iqn.setdefault(iqn, []).append(host)

    changed = []
    for old_iqn, group in by_iqn.items():
        if len(group) < 2:
            continue
        logger.warning(
            "Hosts %s share iSCSI initiator name %s. Giving all but the "
            "first a new name.",
            [getattr(h, "name", h) for h in group], old_iqn,
        )
        for host in group[1:]:
            name = getattr(host, "name", getattr(host, "id", host))
            if "ISCSI_IN_USE" in str(run(host, _IQN_IN_USE_CMD) or ""):
                raise RuntimeError(
                    "Host %s shares iSCSI initiator name %s with another "
                    "host and has a running VM on iSCSI disks, so its name "
                    "cannot be changed now. Stop those VMs and run the "
                    "suite again." % (name, old_iqn)
                )
            prefix = old_iqn.split(":", 1)[0]
            new_iqn = None
            for line in str(run(
                    host, "iscsi-iname -p %s 2>/dev/null" % shlex.quote(prefix)
            ) or "").splitlines():
                if line.strip().startswith("iqn."):
                    new_iqn = line.strip()
                    break
            if not new_iqn or new_iqn == old_iqn:
                new_iqn = "%s:01:%s" % (prefix, uuid.uuid4().hex[:11])
            out = run(
                host,
                "iscsiadm -m node -u >/dev/null 2>&1; "
                "printf 'InitiatorName=%%s\\n' %s "
                "> /etc/iscsi/initiatorname.iscsi "
                "&& systemctl restart iscsid && echo IQN_APPLIED"
                % shlex.quote(new_iqn),
            )
            if "IQN_APPLIED" not in str(out or "") or read_iqn(host) != new_iqn:
                raise RuntimeError(
                    "Could not set iSCSI initiator name %s on host %s"
                    % (new_iqn, name)
                )
            logger.info("Host %s: iSCSI initiator name %s -> %s",
                        name, old_iqn, new_iqn)
            if ontap is not None and svm_name and igroup_name:
                stale = igroup_name(host.id)
                try:
                    igroup = ontap.get_igroup(svm_name, stale)
                    initiators = [
                        i.get("name") for i in (igroup or {}).get(
                            "initiators", []) or []
                    ]
                    if igroup and old_iqn in initiators:
                        ontap.delete_igroup(svm_name, stale)
                        logger.info("Deleted stale igroup %s", stale)
                except Exception as exc:
                    logger.warning(
                        "Could not delete stale igroup %s (it may still "
                        "hold LUN maps): %s", stale, exc,
                    )
            run(host, "systemctl restart cloudstack-agent")
            if wait_host_up is not None:
                wait_host_up(host)
            changed.append((host, old_iqn, new_iqn))
    return changed


# ---------------------------------------------------------------------------
# Base test class
# ---------------------------------------------------------------------------

class OntapTestBase(cloudstackTestCase):

    # ONTAP refuses to shrink a FlexVol below this; distinct from the
    # plugin's 1.56 GiB create-time floor (ONTAP_MIN_VOLUME_SIZE).
    ONTAP_MIN_FLEXVOL_SIZE = 20 * 1024 * 1024
    FILLER_FILENAME = "ontap-filler.bin"
    FILLER_SIZE = 32 * 1024 * 1024

    # ---- shared state (set/cleared by individual tests) ----------------
    pool = None
    volume = None
    # Volumes a single test allocates on top of ``volume`` and deletes before
    # it returns; tracked here only so a failed run still cleans them up.
    extra_volumes = []
    # File written into the FlexVol by tests that must raise ONTAP used space.
    filler_filename = None
    filler_flexvol = None
    pool2 = None
    volume2 = None
    # ---- VM state, for suites that deploy an instance ------------------
    vm = None
    template_id = None
    service_offering_id = None
    _tagged_offering = None
    network_id = None
    _created_network_id = None
    # Prefix for a guest network this suite creates on Advanced zones.
    _vm_network_name_prefix = "ontap-vm-net"
    disk_offering_id = None
    svm_name = None
    cluster_hosts = None
    kvm_hosts_ssh_creds = []  # [{'host': '10.x.x.x', 'user': 'root', 'password': '...'}]
    _host_iqn_cache = {}
    igroup_baseline = {}
    ontap = None
    testdata = None
    zone = None
    cluster = None
    domain = None
    account = None
    _cleanup = []

    # Subclass sets this to distinguish volume names, e.g. "OntapNFS3Vol"
    _vol_name_prefix = "OntapVol"

    # Template-cache suites set these: "NFS3" / "ISCSI" and the numeric
    # vm_template.id used as the template_spool_ref key.
    PROTOCOL = "NFS3"
    template_db_id = None

    # VM states from which the VM will never reach any other target state.
    _VM_TERMINAL_STATES = ("error", "destroyed", "expunging")

    # The guest network's virtual router is created by the first VM deploy
    # and can be briefly unreachable afterwards, which makes a VM start fail
    # with "Unable to apply dhcp entry on router". Every wait and retry below
    # is bounded so a genuine failure is reported, never waited out forever.
    ROUTER_HEALTHY_TIMEOUT = 180   # seconds, per wait
    ROUTER_POLL_INTERVAL = 10      # seconds
    VM_START_ATTEMPTS = 3          # total tries, including the first
    VM_START_RETRY_DELAY = 15      # seconds between tries
    # Set once a router wait times out; see _wait_for_routers_healthy().
    _router_wait_exhausted = False

    # ---- zone guard ----------------------------------------------------

    @classmethod
    def _ensure_zone(cls, config, zone_name, cluster_name):
        """
        Verify that the named zone and cluster already exist and return
        (zone, cluster).  Raises RuntimeError with a clear message if the
        zone is absent — run the setup_zone step first:

          bash test/integration/plugins/ontap/run_tests.sh setup_zone
        """
        zone = get_zone(cls.apiClient, zone_name=zone_name)
        if not zone:
            raise RuntimeError(
                "Zone '%s' not found. Create it first by running:\n"
                "  bash test/integration/plugins/ontap/run_tests.sh setup_zone\n"
                "Then re-run the tests."
                % (zone_name or "<default>")
            )
        clusters = (list_clusters(cls.apiClient, name=cluster_name)
                    if cluster_name else list_clusters(cls.apiClient))
        if not clusters:
            raise RuntimeError(
                "No cluster found (filter: %r) in zone '%s'. "
                "Verify the cluster was created by the setup_zone step."
                % (cluster_name, zone.name)
            )
        return zone, clusters[0]

    # ---- shared setup helper -------------------------------------------

    @classmethod
    def setUpClass(cls):
        enable_live_logging(cls)

    @classmethod
    def _setup_cloudstack_resources(cls, config, account_testdata):
        """
        Resolve zone, cluster, domain, account, cluster hosts, and disk
        offering from the Marvin config.  Call this from subclass setUpClass
        after ``cls.ontap`` and ``cls.svm_name`` have been assigned.
        """
        cs_cfg = config.get("cloudstack", {})
        zone_name = cs_cfg.get("zoneName", None)
        cluster_name = cs_cfg.get("clusterName", None)
        domain_name = cs_cfg.get("domainName", "ROOT")

        cls.zone, cls.cluster = cls._ensure_zone(config, zone_name, cluster_name)
        cls.domain = get_domain(cls.apiClient, domain_name=domain_name)

        cls.account = Account.create(cls.apiClient, account_testdata, admin=1)
        cls._cleanup = [cls.account]

        list_hosts_cmd = listHostsAPI.listHostsCmd()
        list_hosts_cmd.clusterid = cls.cluster.id
        list_hosts_cmd.type = "Routing"
        cls.cluster_hosts = cls.apiClient.listHosts(list_hosts_cmd) or []

        # Use a deterministic, non-strict 2 GiB offering. Selecting the first
        # offering in the environment can choose a fixed-size or very large
        # offering that cannot exercise the resize API on the small test pool.
        offering_name = "ontap-test-do-%d" % random.randint(0, 99999)
        do = DiskOffering.create(
            cls.apiClient,
            {
                "name": offering_name,
                "displaytext": "ONTAP test disk offering",
                "disksize": 2,
                "storagetype": "shared",
            },
        )
        cls._cleanup.append(do)
        cls.disk_offering_id = do.id

        # Parse KVM host SSH credentials from zones/pods/clusters/hosts config.
        # Used by _cleanup_kvm_storage_pool_mounts to unmount stale NFS pools.
        cls.kvm_hosts_ssh_creds = []
        try:
            for zone in config.get("zones", []):
                for pod in zone.get("pods", []):
                    for cluster in pod.get("clusters", []):
                        for host_cfg in cluster.get("hosts", []):
                            host_ip = urlparse(
                                host_cfg.get("url", "")
                            ).hostname or ""
                            if host_ip:
                                cls.kvm_hosts_ssh_creds.append({
                                    "host": host_ip,
                                    "user": host_cfg.get("username", "root"),
                                    "password": host_cfg.get("password", ""),
                                })
        except Exception as parse_ex:
            logger.warning(
                "_setup_cloudstack_resources: could not parse KVM SSH creds: %s"
                % parse_ex
            )

        # Fail the class early when a KVM host cannot be trusted to verify
        # results (libvirtd/agent/iscsid down, host not Up in CloudStack).
        cls._assert_kvm_hosts_ready()
        cls._default_primary_tag = cls._discover_default_primary_tag()
        if cls._default_primary_tag:
            pin_shared_system_offerings_to_tag(
                cls.apiClient, cls._default_primary_tag
            )

    @classmethod
    def _discover_default_primary_tag(cls):
        """Return the storage tag of the non-ONTAP default primary pool, if any.

        When iSCSI and NFS3 suites run concurrently, pinning system offerings
        (Virtual Routers) and untagged helper compute offerings to Primary1's
        tag prevents CloudStack's random pool allocator from placing VR or
        helper-VM ROOT disks onto transient ONTAP pools owned by the sibling
        protocol lane.
        """
        try:
            pools = list_storage_pools(
                cls.apiClient, zoneid=cls.zone.id
            ) or []
        except Exception as exc:
            logger.warning(
                "_discover_default_primary_tag: list_storage_pools failed: %s"
                % exc
            )
            return None

        for pool in pools:
            if (getattr(pool, "state", "") or "").lower() != "up":
                continue
            provider = (getattr(pool, "provider", "") or "").lower()
            pool_type = (getattr(pool, "type", "") or "").lower()
            details = _parse_pool_details(pool)
            if "ontap" in provider or "ontap" in pool_type or details.get("svmName"):
                continue
            tags = (getattr(pool, "tags", None) or "").strip()
            if tags:
                return tags.split(",")[0].strip()
        return None

    # ---- KVM storage cleanup helper ------------------------------------

    @classmethod
    def _cleanup_kvm_storage_pool_mounts(cls, pool_uuid):
        """Unmount and undefine the libvirt pool on each KVM host."""
        kvm_host.cleanup_kvm_storage_pool_mounts(
            cls.kvm_hosts_ssh_creds, pool_uuid)

    # ---- shared teardown -----------------------------------------------

    @classmethod
    def _all_tracked_volumes(cls):
        """Every volume the suite created, most recent first, without repeats."""
        seen = set()
        ordered = []
        for vol in list(cls.extra_volumes or []) + [cls.volume2, cls.volume]:
            vol_id = getattr(vol, "id", None)
            if vol is None or vol_id in seen:
                continue
            seen.add(vol_id)
            ordered.append(vol)
        return ordered

    # ---- VM deploy/attach helpers --------------------------------------

    @classmethod
    def _discover_vm_deploy_resources(cls, storage_tags=None):
        """Resolve the template, service offering, and network for VM deploys.

        With ``storage_tags`` a compute offering carrying those storage tags is
        created (and deleted in tearDownClass) so the VM ROOT disk can only be
        placed on the ONTAP pool; without it the smallest existing offering is
        used and CloudStack may place the disk on any shared pool.

        A missing template is not fatal: ``template_id`` is left as None so
        callers can skip the VM step while the rest of the suite still runs.
        On Advanced zones an existing account network is reused when present,
        otherwise an Isolated one is created and torn down in tearDownClass.
        """
        tpl_cmd = listTemplatesAPI.listTemplatesCmd()
        tpl_cmd.templatefilter = "all"
        tpl_cmd.listall = True
        tpl_cmd.zoneid = cls.zone.id
        templates = cls.apiClient.listTemplates(tpl_cmd) or []
        kvm_ready = [
            t for t in templates
            if getattr(t, "hypervisor", "").lower() == "kvm"
            and getattr(t, "isready", False)
            and getattr(t, "templatetype", "").upper() != "SYSTEM"
        ]
        cls.template_id = kvm_ready[0].id if kvm_ready else None
        if cls.template_id is None:
            logger.warning(
                "No ready user KVM template in zone '%s' — VM steps will skip."
                % cls.zone.name
            )

        default_tag = None
        if storage_tags:
            cls._tagged_offering = ServiceOffering.create(cls.apiClient, {
                "name": "OntapLifecycleSO_%d" % random.randint(0, 99999),
                "displaytext": "ONTAP lifecycle SO (tagged)",
                "cpunumber": 1, "cpuspeed": 500, "memory": 512,
                "storagetype": "shared", "tags": storage_tags,
            })
            cls.service_offering_id = cls._tagged_offering.id
        else:
            default_tag = getattr(cls, "_default_primary_tag", None) or (
                cls._discover_default_primary_tag()
            )
            if default_tag:
                so = ServiceOffering.create(
                    cls.apiClient,
                    {
                        "name": "ontap-default-prim-so-%d" % random.randint(0, 99999),
                        "displaytext": "ONTAP helper VM SO pinned to default primary",
                        "cpunumber": 1,
                        "cpuspeed": 500,
                        "memory": 512,
                        "storagetype": "shared",
                        "tags": default_tag,
                    },
                )
                cls._cleanup.append(so)
                cls.service_offering_id = so.id
            else:
                so_cmd = listServiceOfferingsAPI.listServiceOfferingsCmd()
                offerings = cls.apiClient.listServiceOfferings(so_cmd) or []
                if offerings:
                    untagged = [
                        s for s in offerings
                        if not (getattr(s, "storagetags", None) or getattr(s, "tags", None))
                        and not getattr(s, "hosttags", None)
                    ]
                    candidates = untagged if untagged else offerings
                    # Custom offerings report memory=None; treat None as large so
                    # a real offering sorts first (fix from main).
                    candidates.sort(key=lambda s: getattr(s, "memory", None) or 9999)
                    cls.service_offering_id = candidates[0].id

        cls.network_id = None
        if getattr(cls.zone, "networktype", "Basic").lower() != "advanced":
            return

        net_cmd = listNetworksAPI.listNetworksCmd()
        net_cmd.zoneid = cls.zone.id
        net_cmd.account = cls.account.name
        net_cmd.domainid = cls.domain.id
        nets = cls.apiClient.listNetworks(net_cmd) or []
        if nets:
            cls.network_id = nets[0].id
            return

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
        if snat_offering is None:
            return
        cn_cmd = createNetworkAPI.createNetworkCmd()
        cn_cmd.zoneid = cls.zone.id
        cn_cmd.networkofferingid = snat_offering.id
        cn_cmd.name = "%s-%d" % (cls._vm_network_name_prefix,
                                 random.randint(0, 9999))
        cn_cmd.displaytext = "ONTAP test VM network"
        cn_cmd.account = cls.account.name
        cn_cmd.domainid = cls.domain.id
        net = cls.apiClient.createNetwork(cn_cmd)
        cls.network_id = net.id
        cls._created_network_id = net.id

    @classmethod
    def _destroy_vm_if_present(cls):
        """Stop and expunge the suite's VM. Safe to call when none exists."""
        if cls.vm is None:
            return
        vm_id = cls.vm.id
        try:
            vms = cls.apiClient.listVirtualMachines(_list_vms_cmd(vm_id))
            state = vms[0].state.lower() if vms else "unknown"
            if state not in ("stopped", "destroyed", "expunging", "error"):
                stop_cmd = stopVirtualMachineAPI.stopVirtualMachineCmd()
                stop_cmd.id = vm_id
                stop_cmd.forced = True
                cls.apiClient.stopVirtualMachine(stop_cmd)
                _wait_for_vm_state(cls.apiClient, vm_id, "Stopped", timeout=180)
        except Exception as e:
            logger.warning("Could not stop VM %s: %s" % (vm_id, e))
        try:
            dest_cmd = destroyVirtualMachineAPI.destroyVirtualMachineCmd()
            dest_cmd.id = vm_id
            dest_cmd.expunge = True
            cls.apiClient.destroyVirtualMachine(dest_cmd)
        except Exception as e:
            logger.warning("Could not destroy VM %s: %s" % (vm_id, e))
        cls.vm = None

    @classmethod
    def _delete_created_network(cls):
        """Delete the guest network this suite created, if any."""
        if cls._created_network_id is None:
            return
        try:
            dn_cmd = deleteNetworkAPI.deleteNetworkCmd()
            dn_cmd.id = cls._created_network_id
            cls.apiClient.deleteNetwork(dn_cmd)
        except Exception as e:
            logger.warning(
                "Could not delete network %s: %s" % (cls._created_network_id, e)
            )
        cls._created_network_id = None

    def _poll_volume_attached(self, vol_id, timeout=180, interval=5):
        """Poll listVolumes until virtualmachineid is set; return it or None.

        ONTAP-backed volumes stay in state 'Ready' when attached, so the
        virtualmachineid field is the reliable signal.
        """
        deadline = time.time() + timeout
        vol_vmid = None
        while time.time() < deadline:
            vols = self.apiClient.listVolumes(_list_vols_cmd(vol_id)) or []
            vol_vmid = getattr(vols[0], "virtualmachineid", None) if vols else None
            if vol_vmid:
                return vol_vmid
            time.sleep(interval)
        return vol_vmid

    def _assert_vm_running_with_volume(self, vm_id, vol_id, label):
        """Assert the VM is still up and still owns the volume."""
        vm_obj = _wait_for_vm_state(self.apiClient, vm_id, "Running",
                                    timeout=60)
        self.assertIsNotNone(
            vm_obj, "[%s] VM %s vanished from listVirtualMachines"
            % (label, vm_id),
        )
        self.assertEqual(
            vm_obj.state, "Running",
            "[%s] VM should still be 'Running', got '%s'"
            % (label, vm_obj.state),
        )
        vol = self._get_cs_volume(vol_id)
        self.assertIsNotNone(
            vol, "[%s] volume %s is no longer listed" % (label, vol_id),
        )
        self.assertEqual(
            getattr(vol, "virtualmachineid", None), vm_id,
            "[%s] volume %s should still be attached to VM %s, "
            "virtualmachineid is %s"
            % (label, vol_id, vm_id, getattr(vol, "virtualmachineid", None)),
        )

    @classmethod
    def _detach_volume_if_attached(cls, vol_id):
        """Detach the volume when a VM holds it, then wait until it is free.

        A classmethod so tearDownClass can call it. The wait gives deleteVolume
        a volume that CloudStack no longer reports as attached.
        """
        vols = cls.apiClient.listVolumes(_list_vols_cmd(vol_id)) or []
        if not vols or not getattr(vols[0], "virtualmachineid", None):
            return
        try:
            cmd = detachVolumeAPI.detachVolumeCmd()
            cmd.id = vol_id
            cls.apiClient.detachVolume(cmd)
        except Exception as e:
            logger.warning("Could not detach volume %s: %s" % (vol_id, e))
            return
        deadline = time.time() + 120
        while time.time() < deadline:
            vols = cls.apiClient.listVolumes(_list_vols_cmd(vol_id)) or []
            if not vols or not getattr(vols[0], "virtualmachineid", None):
                return
            time.sleep(5)
        logger.warning(
            "Volume %s still reports a virtualmachineid after detach" % vol_id
        )

    @classmethod
    def tearDownClass(cls):
        """Best-effort cleanup of any resources left behind by a failed run."""
        cls._destroy_vm_if_present()
        cls._delete_created_network()
        if cls._tagged_offering is not None:
            try:
                cls._tagged_offering.delete(cls.apiClient)
            except Exception as e:
                logger.warning(
                    "tearDownClass: could not delete service offering: %s" % e)
            cls._tagged_offering = None
        if (getattr(cls, "ontap", None) is not None
                and getattr(cls, "filler_filename", None)
                and getattr(cls, "filler_flexvol", None)):
            try:
                cls.ontap.delete_file_in_volume(
                    cls.filler_flexvol, cls.filler_filename
                )
            except Exception as fe:
                logger.warning(
                    "tearDownClass: could not delete filler file %s in %s: %s"
                    % (cls.filler_filename, cls.filler_flexvol, fe)
                )
            cls.filler_filename = None
            cls.filler_flexvol = None
        for pool in [p for p in (cls.pool2, cls.pool) if p is not None]:
            try:
                # Step 1: Check current pool state
                pools = list_storage_pools(cls.apiClient, id=pool.id)
                if not pools:
                    continue  # already deleted
                pool_state = pools[0].state

                # Step 2: If in Maintenance, attempt to exit it
                if pool_state == "Maintenance":
                    try:
                        cc = cancelStorageMaintenance.cancelStorageMaintenanceCmd()
                        cc.id = pool.id
                        cls.apiClient.cancelStorageMaintenance(cc)
                        time.sleep(5)
                    except Exception:
                        pass
                    try:
                        ec = updateStoragePoolAPI.updateStoragePoolCmd()
                        ec.id = pool.id
                        ec.enabled = True
                        cls.apiClient.updateStoragePool(ec)
                        time.sleep(3)
                    except Exception:
                        pass
                    pools = list_storage_pools(cls.apiClient, id=pool.id)
                    if pools:
                        pool_state = pools[0].state

                # Step 3: Delete volumes — always attempt regardless of pool
                # state. For iSCSI this works even in Maintenance; for NFS3/KVM
                # it may fail with NPE ("storagePoolInformation is null") when
                # pool is in Maintenance — that exception is caught below.
                for vol in cls._all_tracked_volumes():
                    try:
                        cmd = deleteVolumeAPI.deleteVolumeCmd()
                        cmd.id = vol.id
                        cls.apiClient.deleteVolume(cmd)
                    except Exception as ve:
                        logger.warning(
                            "tearDownClass: could not delete volume %s: %s"
                            % (vol.id, ve))

                # Re-enter Maintenance only if pool was Up/Disabled (avoid
                # double-entering when cancel maintenance above already left it
                # in Maintenance)
                if pool_state in ("Up", "Disabled"):
                    try:
                        mc = enableStorageMaintenance.enableStorageMaintenanceCmd()
                        mc.id = pool.id
                        cls.apiClient.enableStorageMaintenance(mc)
                        deadline = time.time() + 60
                        while time.time() < deadline:
                            ps = list_storage_pools(cls.apiClient, id=pool.id)
                            if ps and ps[0].state == "Maintenance":
                                break
                            time.sleep(5)
                    except Exception:
                        pass

                # Step 4: Force-delete the pool
                dc = deleteStoragePoolAPI.deleteStoragePoolCmd()
                dc.id = pool.id
                dc.forced = True
                cls.apiClient.deleteStoragePool(dc)
            except Exception as e:
                logger.warning("tearDownClass: could not delete pool %s: %s"
                               % (pool.id, e))
                # Last resort: delete ONTAP FlexVol and export policy directly
                # so that ONTAP is never left with orphaned volumes even when
                # the CloudStack pool record cannot be removed.
                if hasattr(cls, "ontap") and cls.ontap is not None:
                    try:
                        cls.ontap.delete_volume(pool.name)
                        logger.warning(
                            "tearDownClass: deleted ONTAP FlexVol '%s' directly"
                            % pool.name)
                    except Exception as oe:
                        logger.warning(
                            "tearDownClass: ONTAP direct volume delete '%s' "
                            "failed: %s" % (pool.name, oe))
                    try:
                        # For NFS3 pools also remove the export policy
                        ep_name = getattr(cls, "pool_ep_name", None)
                        if ep_name is None:
                            ep_name = "cs-%s-%s" % (
                                getattr(cls, "svm_name", ""), pool.name)
                        cls.ontap.delete_export_policy(ep_name)
                        logger.warning(
                            "tearDownClass: deleted export policy '%s' directly"
                            % ep_name)
                    except Exception:
                        pass

        # Clean up volumes that may not have been handled with pool teardown
        for vol in cls._all_tracked_volumes():
            try:
                cmd = deleteVolumeAPI.deleteVolumeCmd()
                cmd.id = vol.id
                cls.apiClient.deleteVolume(cmd)
            except Exception as e:
                logger.warning("tearDownClass: could not delete volume %s: %s"
                               % (vol.id, e))

        try:
            cleanup_resources(cls.apiClient, cls._cleanup)
        except Exception as e:
            logger.debug("tearDownClass cleanup_resources: %s" % e)

    # No per-test tearDown — state intentionally persists between steps.

    # ---- shared helpers ------------------------------------------------

    def _poll_pool_state(self, pool_id, target_state, timeout=120, interval=5):
        """Poll listStoragePools until the pool reaches target_state or timeout."""
        start = time.time()
        deadline = start + timeout
        attempt = 0
        current_state = "unknown"
        log_progress(
            logger, "info",
            "Waiting for pool %s to reach state '%s' "
            "(timeout=%ds, poll every %ds).",
            pool_id, target_state, timeout, interval,
        )
        while time.time() < deadline:
            attempt += 1
            elapsed = int(time.time() - start)
            remaining = max(0, int(deadline - time.time()))
            pools = list_storage_pools(self.apiClient, id=pool_id)
            if pools:
                current_state = pools[0].state
                if current_state == target_state:
                    log_progress(
                        logger, "info",
                        "Pool %s reached state '%s' after %ds (%d polls).",
                        pool_id, target_state, elapsed, attempt,
                    )
                    return pools[0]
            log_progress(
                logger, "info",
                "Pool poll #%d: pool %s state=%s (want %s) "
                "[elapsed %ds, ~%ds left]",
                attempt, pool_id, current_state, target_state,
                elapsed, remaining,
            )
            time.sleep(interval)
        log_progress(
            logger, "error",
            "Pool %s did not reach state '%s' within %ds (last: '%s').",
            pool_id, target_state, timeout, current_state,
        )
        self.fail(
            "Pool %s did not reach state '%s' within %ds (last: '%s')"
            % (pool_id, target_state, timeout, current_state)
        )

    def _enter_maintenance(self, pool_id, timeout=120):
        """Put a pool into Maintenance and wait for CloudStack to report it."""
        cmd = enableStorageMaintenance.enableStorageMaintenanceCmd()
        cmd.id = pool_id
        self.apiClient.enableStorageMaintenance(cmd)
        return self._poll_pool_state(pool_id, "Maintenance", timeout=timeout)

    def _exit_maintenance(self, pool_id, timeout=120):
        """Cancel Maintenance on a pool and wait for CloudStack to report Up."""
        cmd = cancelStorageMaintenance.cancelStorageMaintenanceCmd()
        cmd.id = pool_id
        self.apiClient.cancelStorageMaintenance(cmd)
        return self._poll_pool_state(pool_id, "Up", timeout=timeout)

    def _exit_maintenance_quietly(self, pool, label):
        """Bring a pool out of Maintenance without failing the test.

        Returns True when the pool is no longer in Maintenance, False when
        it is not listed or the cancel did not take effect.
        """
        try:
            listed = list_storage_pools(self.apiClient, id=pool.id)
        except CloudstackAPIException:
            return False
        if not listed:
            return False
        if listed[0].state != "Maintenance":
            return True
        try:
            self._exit_maintenance(pool.id)
            return True
        except Exception as exc:
            logger.warning("[%s] could not cancel maintenance on '%s': %s",
                           label, pool.name, exc)
            return False

    @classmethod
    def host_iqn(cls, host):
        """The iSCSI initiator IQN for a cluster host, or None."""
        host_ip = getattr(host, "ipaddress", None)
        if not host_ip:
            return None
        if host_ip in cls._host_iqn_cache:
            return cls._host_iqn_cache[host_ip]
        iqn = None
        creds = next(
            (c for c in cls.kvm_hosts_ssh_creds if c["host"] == host_ip), None
        )
        if creds is not None:
            try:
                ssh = SshClient(host_ip, 22, creds["user"], creds["password"],
                                retries=3, delay=3, timeout=15.0)
                out = ssh.execute(
                    "awk -F= '/^InitiatorName=/{print $2}' "
                    "/etc/iscsi/initiatorname.iscsi 2>/dev/null"
                )
                for line in out or []:
                    line = line.strip()
                    if line.startswith("iqn."):
                        iqn = line
                        break
            except Exception as ex:
                logger.warning("host_iqn: SSH to %s failed: %s", host_ip, ex)
        cls._host_iqn_cache[host_ip] = iqn
        return iqn

    def _kvm_host_ip(self):
        """Return one KVM host that this suite can reach over SSH."""
        if not self.kvm_hosts_ssh_creds:
            self.skipTest("KVM SSH credentials are not configured")
        return self.kvm_hosts_ssh_creds[0]["host"]

    def _kvm_run(self, host_ip, command):
        """Run one command on a KVM host and return its output lines."""
        creds = next(
            (c for c in self.kvm_hosts_ssh_creds if c["host"] == host_ip),
            None
        )
        if creds is None:
            self.skipTest("No SSH credentials for KVM host %s" % host_ip)
        ssh = SshClient(
            host_ip, 22, creds["user"], creds["password"],
            retries=3, delay=3, timeout=20.0
        )
        return ssh.execute(command) or []

    # ---- KVM host / libvirt verification ---------------------------------
    #
    # A test only passes when CloudStack, ONTAP *and* the KVM host agree. These
    # helpers add the host side: services, the libvirt domain and its XML, the
    # by-id block device that belongs to each LUN, and the iSCSI session.

    @classmethod
    def _assert_kvm_hosts_ready(cls):
        """Fail the class early when a KVM host cannot be trusted.

        libvirtd and cloudstack-agent (plus iscsid for iSCSI) must be active,
        virsh must answer, and CloudStack must see every cluster host as
        Up/Enabled.  Without this, a sick host shows up as obscure failures
        deep inside a test.
        """
        if not cls.kvm_hosts_ssh_creds:
            logger.warning(
                "_assert_kvm_hosts_ready: no KVM SSH credentials configured; "
                "host-side checks are skipped for this class")
            return
        units = ["libvirtd", "cloudstack-agent"]
        if str(cls.PROTOCOL).upper() == "ISCSI":
            units.append("iscsid")
        problems = []
        for creds in cls.kvm_hosts_ssh_creds:
            host_ip = creds["host"]
            try:
                for unit in units:
                    state = kvm_host.service_state(
                        cls.kvm_hosts_ssh_creds, host_ip, unit)
                    if state != "active":
                        problems.append("%s: %s is '%s' (expected 'active')"
                                        % (host_ip, unit, state))
                if not kvm_host.virsh_responsive(
                        cls.kvm_hosts_ssh_creds, host_ip):
                    problems.append("%s: virsh does not respond" % host_ip)
            except Exception as ex:
                problems.append("%s: could not verify host (%s)"
                                % (host_ip, ex))
        for host in (getattr(cls, "cluster_hosts", None) or []):
            if (getattr(host, "state", None) != "Up"
                    or getattr(host, "resourcestate", None) != "Enabled"):
                problems.append(
                    "CloudStack host %s is state=%s resourcestate=%s "
                    "(expected Up/Enabled)"
                    % (getattr(host, "name", "?"),
                       getattr(host, "state", None),
                       getattr(host, "resourcestate", None)))
        if problems:
            raise AssertionError(
                "KVM host(s) are not ready: " + "; ".join(problems))
        logger.info("KVM hosts ready: %s",
                    ", ".join(c["host"] for c in cls.kvm_hosts_ssh_creds))

    def _vm_placement(self, vm_id):
        """Live placement of a VM: host ip, libvirt instance name, VM object.

        Re-read from the API each time, because the deploy-time host and
        instance fields go stale after stop/start/revert.
        """
        vms = self.apiClient.listVirtualMachines(_list_vms_cmd(vm_id)) or []
        self.assertTrue(vms, "VM %s not found" % vm_id)
        vm = vms[0]
        host_id = getattr(vm, "hostid", None)
        host_ip = None
        if host_id:
            for host in (self.cluster_hosts or []):
                if host.id == host_id:
                    host_ip = getattr(host, "ipaddress", None)
                    break
            if host_ip is None:
                cmd = listHostsAPI.listHostsCmd()
                cmd.id = host_id
                hosts = self.apiClient.listHosts(cmd) or []
                host_ip = hosts[0].ipaddress if hosts else None
        return {"vm": vm, "instance": getattr(vm, "instancename", None),
                "host_id": host_id, "host_ip": host_ip}

    def _kvm_host_reachable(self, host_ip):
        """True when SSH credentials exist for the host (else log and skip)."""
        if host_ip and any(c["host"] == host_ip
                           for c in self.kvm_hosts_ssh_creds):
            return True
        logger.warning("No KVM SSH credentials for host %s; host-side checks "
                       "skipped", host_ip)
        return False

    def _assert_kvm_services(self, host_ip, label):
        """libvirtd and the CloudStack agent are still active on the host."""
        for unit in ("libvirtd", "cloudstack-agent"):
            state = kvm_host.service_state(
                self.kvm_hosts_ssh_creds, host_ip, unit)
            self.assertEqual(
                state, "active",
                "[%s] %s on KVM host %s is '%s', expected 'active'"
                % (label, unit, host_ip, state))

    def _cs_volume_wwid(self, vol, label):
        """Check a CloudStack volume path is /<SVM target IQN>/<WWID>.

        Returns the WWID.  This is the PR #114 contract: the path carries the
        LUN WWID rather than a logical unit number.
        """
        path = getattr(vol, "path", None)
        match = re.match(r"^/([^/]+)/([0-9a-f]{32})$", path or "")
        self.assertIsNotNone(
            match,
            "[%s] volume %s path %r is not '/<targetIQN>/<WWID>'"
            % (label, vol.name, path))
        target_iqn = self.ontap.get_iscsi_target_iqn(self.svm_name)
        self.assertEqual(
            match.group(1), target_iqn,
            "[%s] volume %s path IQN %r != ONTAP SVM target %r"
            % (label, vol.name, match.group(1), target_iqn))
        wwid = match.group(2)
        self.assertTrue(
            kvm_host.WWID_RE.match(wwid),
            "[%s] volume %s WWID %r is not a NetApp NAA identifier"
            % (label, vol.name, wwid))
        return wwid

    def _assert_wwid_matches_ontap(self, flexvol_name, wwid, label):
        """Some LUN in the FlexVol has a serial number that maps to the WWID."""
        luns = self.ontap.list_luns_in_volume(self.svm_name, flexvol_name)
        derived = {}
        for lun in luns:
            serial = lun.get("serial_number")
            if serial:
                derived[kvm_host.naa_from_serial(serial)] = lun.get("name")
        self.assertIn(
            wwid, derived,
            "[%s] no LUN in FlexVol '%s' has a serial that maps to WWID %s "
            "(LUN WWIDs: %s)" % (label, flexvol_name, wwid, sorted(derived)))
        return derived[wwid]

    def _assert_iscsi_session_to_svm(self, host_ip, label):
        """The host holds an iSCSI session to the SVM target on a data LIF."""
        target_iqn = self.ontap.get_iscsi_target_iqn(self.svm_name)
        lifs = set(self.ontap.get_iscsi_data_lifs(self.svm_name))
        sessions = kvm_host.iscsi_sessions(self.kvm_hosts_ssh_creds, host_ip)
        match = [s for s in sessions
                 if s["target"] == target_iqn and s["portal_ip"] in lifs]
        self.assertTrue(
            match,
            "[%s] KVM host %s has no iSCSI session to target %s on a data LIF "
            "%s (sessions: %s)" % (label, host_ip, target_iqn, sorted(lifs),
                                   sessions))

    def _assert_vm_disks_on_host(self, vm_id, pool, label):
        """Verify a running VM on the KVM host, end to end.

        Checks the live libvirt domain (state, identity, sizing) and its XML
        (one block disk per CloudStack volume, sourced from the LUN's by-id
        path, raw/virtio), that each LUN's block device exists on the host, and
        that the host has an iSCSI session to the SVM.  Returns a dict with the
        host, instance and {volume id: WWID} for later cleanup checks, or None
        when the host cannot be reached over SSH.
        """
        placement = self._vm_placement(vm_id)
        vm, host_ip, instance = (
            placement["vm"], placement["host_ip"], placement["instance"])
        self.assertEqual(
            vm.state, "Running",
            "[%s] VM %s is %s, expected Running" % (label, vm_id, vm.state))
        self.assertTrue(
            host_ip and instance,
            "[%s] VM %s has no host/instance (host=%s instance=%s)"
            % (label, vm_id, host_ip, instance))
        if not self._kvm_host_reachable(host_ip):
            return None

        self._assert_kvm_services(host_ip, label)
        state = kvm_host.domain_state(
            self.kvm_hosts_ssh_creds, host_ip, instance)
        self.assertEqual(
            state, "running",
            "[%s] libvirt domain %s on %s is '%s', expected 'running'"
            % (label, instance, host_ip, state))

        root = kvm_host.domain_xml(
            self.kvm_hosts_ssh_creds, host_ip, instance)
        self.assertIsNotNone(
            root, "[%s] no libvirt XML for domain %s on %s"
            % (label, instance, host_ip))

        # identity and sizing
        self.assertEqual(root.get("type"), "kvm",
                         "[%s] domain type is not kvm" % label)
        self.assertEqual(root.findtext("name"), instance,
                         "[%s] domain name != instance name" % label)
        self.assertEqual(root.findtext("uuid"), vm.id,
                         "[%s] domain uuid != VM id" % label)
        self.assertEqual(
            int(root.findtext("vcpu")), int(vm.cpunumber),
            "[%s] domain vcpu != service offering cpunumber" % label)
        self.assertEqual(
            int(root.findtext("memory")), int(vm.memory) * 1024,
            "[%s] domain memory (KiB) != service offering memory" % label)

        # ONTAP igroup of the host the VM runs on: it exists once a LUN is
        # mapped (the plugin creates it on first grantAccess, not at pool
        # creation) and holds this host's initiator IQN.
        igroup_name = self._igroup_name(placement["host_id"])
        igroup = self.ontap.get_igroup(self.svm_name, igroup_name)
        self.assertIsNotNone(
            igroup, "[%s] ONTAP igroup '%s' for host %s not found"
            % (label, igroup_name, host_ip))
        iqn_lines = kvm_host.run_on_host(
            self.kvm_hosts_ssh_creds, host_ip,
            "awk -F= '/^InitiatorName=/{print $2}' "
            "/etc/iscsi/initiatorname.iscsi 2>/dev/null")
        host_iqn = next((line.strip() for line in iqn_lines
                         if line.strip().startswith("iqn.")), None)
        self.assertIsNotNone(
            host_iqn, "[%s] no initiator IQN found on KVM host %s"
            % (label, host_ip))
        initiators = [i.get("name") for i in igroup.get("initiators", [])]
        self.assertIn(
            host_iqn, initiators,
            "[%s] host IQN %s is not in igroup %s (initiators: %s)"
            % (label, host_iqn, igroup_name, initiators))
        lun_maps = self.ontap.list_lun_maps_for_volume(
            self.svm_name, pool.name)

        # disks
        vols = self.apiClient.listVolumes(_list_vols_for_vm(vm_id)) or []
        disks = [d for d in kvm_host.parse_domain_disks(root)
                 if d["device"] == "disk"]
        self.assertEqual(
            len(disks), len(vols),
            "[%s] libvirt has %d disk(s) for %s but CloudStack lists %d "
            "volume(s): %s" % (label, len(disks), instance, len(vols),
                               [d["source_dev"] for d in disks]))
        wwids = {}
        for vol in vols:
            self.assertEqual(
                vol.storageid, pool.id,
                "[%s] volume %s is on pool '%s' (%s), not on the ONTAP pool "
                "'%s' (%s)" % (label, vol.name, getattr(vol, "storage", "?"),
                               vol.storageid, pool.name, pool.id))
            wwid = self._cs_volume_wwid(vol, label)
            lun_name = self._assert_wwid_matches_ontap(pool.name, wwid, label)
            wwids[vol.id] = wwid
            self.assertTrue(
                [m for m in lun_maps
                 if m.get("lun", {}).get("name") == lun_name
                 and m.get("igroup", {}).get("name") == igroup_name],
                "[%s] LUN %s (volume %s) is not mapped to igroup %s"
                % (label, lun_name, vol.name, igroup_name))
            found = [d for d in disks
                     if d["source_dev"] in kvm_host.by_id_paths(wwid)]
            self.assertEqual(
                len(found), 1,
                "[%s] expected exactly one libvirt disk sourced from the "
                "by-id path of %s (volume %s), found %d; disks: %s"
                % (label, wwid, vol.name, len(found),
                   [d["source_dev"] for d in disks]))
            disk = found[0]
            self.assertEqual(disk["type"], "block",
                             "[%s] %s disk type" % (label, vol.name))
            self.assertIsNone(disk["source_file"],
                              "[%s] %s has a file source" % (label, vol.name))
            self.assertEqual(disk["driver_name"], "qemu",
                             "[%s] %s driver name" % (label, vol.name))
            self.assertEqual(disk["driver_type"], "raw",
                             "[%s] %s driver type" % (label, vol.name))
            self.assertEqual(disk["target_bus"], "virtio",
                             "[%s] %s target bus" % (label, vol.name))
            self.assertEqual(
                disk["serial"], vol.id.replace("-", "")[:20],
                "[%s] %s disk serial != volume uuid" % (label, vol.name))
            if str(vol.type).upper() == "ROOT":
                self.assertEqual(disk["target_dev"], "vda",
                                 "[%s] ROOT disk is not vda" % label)
            self.assertTrue(
                kvm_host.wait_device(
                    self.kvm_hosts_ssh_creds, host_ip, wwid, True),
                "[%s] block device for %s (volume %s) missing on %s"
                % (label, wwid, vol.name, host_ip))
        self._assert_iscsi_session_to_svm(host_ip, label)
        logger.info("[%s] host check ok: %s on %s, %d disk(s) %s",
                    label, instance, host_ip, len(disks), sorted(wwids.values()))
        return {"host_ip": host_ip, "instance": instance, "wwids": wwids}

    def _assert_disk_detached_on_host(self, host_ip, instance, wwid, label):
        """A LUN is no longer a disk of a running domain nor a host device."""
        if not self._kvm_host_reachable(host_ip):
            return
        root = kvm_host.domain_xml(
            self.kvm_hosts_ssh_creds, host_ip, instance)
        self.assertIsNotNone(
            root, "[%s] no libvirt XML for domain %s" % (label, instance))
        sources = [d["source_dev"] for d in kvm_host.parse_domain_disks(root)]
        self.assertFalse(
            [s for s in sources if s in kvm_host.by_id_paths(wwid)],
            "[%s] domain %s still has a disk for %s: %s"
            % (label, instance, wwid, sources))
        self._assert_devices_gone(host_ip, [wwid], label)

    def _assert_devices_gone(self, host_ip, wwids, label):
        """The block devices for these WWIDs are gone from the KVM host."""
        if not self._kvm_host_reachable(host_ip):
            return
        for wwid in wwids:
            self.assertFalse(
                kvm_host.wait_device(
                    self.kvm_hosts_ssh_creds, host_ip, wwid, False),
                "[%s] block device for %s still present on %s"
                % (label, wwid, host_ip))

    def _assert_domain_absent(self, host_ip, instance, label, timeout=60):
        """The libvirt domain is gone (stopped/destroyed VMs are transient)."""
        if not self._kvm_host_reachable(host_ip):
            return
        deadline = time.time() + timeout
        state = kvm_host.domain_state(
            self.kvm_hosts_ssh_creds, host_ip, instance)
        while state != "absent" and time.time() < deadline:
            time.sleep(3)
            state = kvm_host.domain_state(
                self.kvm_hosts_ssh_creds, host_ip, instance)
        self.assertEqual(
            state, "absent",
            "[%s] libvirt domain %s on %s is '%s', expected it to be gone"
            % (label, instance, host_ip, state))
        self._assert_kvm_services(host_ip, label)

    @classmethod
    def _igroup_name(cls, host_uuid):
        """Return the igroup name used by OntapStorageUtils."""
        sanitized = re.sub(r"[^a-zA-Z0-9_-]", "_", str(host_uuid))
        return ("cs_%s_%s" % (sanitized, cls.svm_name))[:96]

    @classmethod
    def _iscsi_host_specs(cls):
        """Return (igroup name, initiator IQN) for iSCSI cluster hosts."""
        specs = []
        for host in cls.cluster_hosts or []:
            iqn = cls.host_iqn(host)
            host_uuid = getattr(host, "id", None)
            if not iqn or not iqn.startswith("iqn.") or not host_uuid:
                continue
            specs.append((cls._igroup_name(host_uuid), iqn))
        return specs

    @staticmethod
    def _igroup_initiators(igroup):
        if igroup is None:
            return None
        return tuple(sorted(
            i.get("name", "") for i in igroup.get("initiators", [])
        ))

    @classmethod
    def _capture_igroup_baseline(cls):
        """Snapshot shared host igroups before an iSCSI suite creates a pool."""
        cls.igroup_baseline = {}
        for igroup_name, _ in cls._iscsi_host_specs():
            igroup = cls.ontap.get_igroup(cls.svm_name, igroup_name)
            cls.igroup_baseline[igroup_name] = cls._igroup_initiators(igroup)
        logger.info(
            "Captured iSCSI igroup baseline for SVM '%s': %s",
            cls.svm_name, cls.igroup_baseline,
        )

    def _assert_host_igroups_follow_lun_maps(self, context):
        """A host igroup exists exactly while it still has a LUN mapped.

        The igroup is created at first volume access and removed when its last
        LUN is unmapped, so after a teardown it must be gone when nothing else
        (other pools, system VM disks) is mapped to it, and still be present
        when something is.
        """
        for igroup_name, _ in self._iscsi_host_specs():
            mapped = self.ontap.list_lun_maps_for_igroup(
                self.svm_name, igroup_name)
            igroup = self.ontap.get_igroup(self.svm_name, igroup_name)
            if mapped:
                self.assertIsNotNone(
                    igroup,
                    "ONTAP igroup '%s' is missing %s although LUNs %s are "
                    "still mapped to it" % (igroup_name, context, mapped))
            else:
                self.assertIsNone(
                    igroup,
                    "ONTAP igroup '%s' still exists %s with no LUN mapped; "
                    "it should be removed when its last LUN is unmapped"
                    % (igroup_name, context))

    def _assert_igroup_baseline_unchanged(self, context):
        """Assert an operation did not change pre-existing shared igroups."""
        for igroup_name, expected_initiators in self.igroup_baseline.items():
            igroup = self.ontap.get_igroup(self.svm_name, igroup_name)
            actual_initiators = self._igroup_initiators(igroup)
            self.assertEqual(
                actual_initiators, expected_initiators,
                "ONTAP igroup '%s' changed %s: expected initiators %s, got %s"
                % (igroup_name, context, expected_initiators,
                   actual_initiators),
            )

    def _assert_no_lun_maps_for_volume(self, volume_name, context):
        """Assert no LUN in a test FlexVol remains mapped to any igroup."""
        maps = self.ontap.list_lun_maps_for_volume(
            self.svm_name, volume_name
        )
        self.assertFalse(
            maps,
            "LUN maps for FlexVol '%s' remain %s: %s"
            % (volume_name, context, maps),
        )

    def _get_cs_volume(self, vol_id):
        """Return the CloudStack volume object, or None if it is gone."""
        from marvin.cloudstackAPI import listVolumes as listVolumesAPI
        cmd = listVolumesAPI.listVolumesCmd()
        cmd.id = vol_id
        cmd.listall = True
        vols = self.apiClient.listVolumes(cmd) or []
        return vols[0] if vols else None

    def _qos_backend_record(self, volume, pool_name, protocol):
        """Return the ONTAP file or LUN that backs a CloudStack volume."""
        if protocol == "NFS3":
            path = getattr(volume, "path", None)
            if not path:
                return None
            return self.ontap.get_nfs_file(pool_name, path)
        lun_path = "/vol/%s/%s" % (pool_name, volume.name.replace("-", "_"))
        return self.ontap.get_lun(self.svm_name, lun_path)

    def _assert_volume_has_no_qos(self, volume, pool_name, protocol):
        """A disk with no IOPS stays at 0/0 and has no ONTAP qos_policy.

        NFS reads the qcow2 file on the FlexVol. iSCSI reads the LUN.
        The FlexVol, export policy, and a LUN count do not show this.
        """
        current = volume
        deadline = time.time() + 120
        last = "missing"
        while time.time() < deadline:
            listed = self._get_cs_volume(volume.id)
            if listed is not None:
                current = listed
                last = getattr(current, "state", "")
                if str(last).lower() == "ready":
                    break
            time.sleep(5)
        else:
            self.fail(
                "volume %s did not become Ready (last state %s)"
                % (volume.id, last)
            )
        self.assertEqual(int(getattr(current, "miniops", 0) or 0), 0)
        self.assertEqual(int(getattr(current, "maxiops", 0) or 0), 0)

        deadline = time.time() + 90
        seen = "missing"
        while time.time() < deadline:
            current = self._get_cs_volume(volume.id) or current
            record = self._qos_backend_record(current, pool_name, protocol)
            if record is not None:
                policy = record.get("qos_policy") or {}
                seen = policy.get("name") if isinstance(policy, dict) else policy
                if not seen or str(seen).lower() == "none":
                    return current
            time.sleep(5)
        self.fail("volume %s still has QoS policy %s" % (volume.id, seen))

    def _volume_exists_in_cs(self, vol_id):
        """Return True if the volume is still listed by CloudStack."""
        return self._get_cs_volume(vol_id) is not None

    def _purge_cs_volume_record(self, vol, label):
        """Remove a CS volume record the forced pool delete may have left.

        The backing storage is already gone at this point, so a failure here
        only affects tidiness — the volume stays in the volume2 slot for
        tearDownClass to retry and no exception is raised.
        """
        if vol is None:
            return
        if self._volume_exists_in_cs(vol.id):
            try:
                cmd = deleteVolumeAPI.deleteVolumeCmd()
                cmd.id = vol.id
                self.apiClient.deleteVolume(cmd)
                logger.info("[%s] deleted leftover CS volume record %s",
                            label, vol.id)
            except Exception as exc:
                logger.warning("[%s] could not delete leftover CS volume %s: %s",
                               label, vol.id, exc)
        else:
            logger.info("[%s] CS volume %s was removed along with the pool",
                        label, vol.id)
        if not self._volume_exists_in_cs(vol.id):
            self.__class__.volume2 = None

    def _remove_cs_volume(self, pool, vol, label):
        """Clear the CloudStack volume so the pool can be force-deleted.

        deleteStoragePool(forced=True) refuses while any volume on the pool is
        in a state other than Destroy.  deleteVolume is tried first because it
        also reclaims the backing storage, but it expunges through libvirt and
        fails when the FlexVol is already gone.  destroyVolume(expunge=False)
        is the fallback: it only moves the record to Destroy, which is all the
        forced pool delete requires - it expunges the leftovers itself.

        Returns True once the volume no longer blocks the forced pool delete.
        """
        if vol is None or not self._volume_exists_in_cs(vol.id):
            self.__class__.volume2 = None
            return True
        self._exit_maintenance_quietly(pool, label)
        try:
            cmd = deleteVolumeAPI.deleteVolumeCmd()
            cmd.id = vol.id
            self.apiClient.deleteVolume(cmd)
        except Exception as exc:
            logger.warning("[%s] deleteVolume failed for %s (%s); falling back "
                           "to destroyVolume without expunge",
                           label, vol.id, exc)
            try:
                cmd = destroyVolumeAPI.destroyVolumeCmd()
                cmd.id = vol.id
                cmd.expunge = False
                self.apiClient.destroyVolume(cmd)
            except Exception as destroy_exc:
                logger.warning("[%s] destroyVolume also failed for %s: %s",
                               label, vol.id, destroy_exc)
        remaining = self._get_cs_volume(vol.id)
        if remaining is None:
            self.__class__.volume2 = None
            return True
        state = getattr(remaining, "state", None)
        return state is None or state.lower() in (
            "destroy", "destroyed", "expunging", "expunged"
        )

    def _other_ontap_pools_on_svm(self, current_pool_id, protocol=None):
        """Return other CloudStack ONTAP pools on this suite's SVM.

        When *protocol* is provided (e.g. ``"ISCSI"`` for SAN igroup negative
        tests), pools of other protocols (such as ``"NFS3"``) are ignored so
        concurrent iSCSI || NFS3 execution does not falsely skip iSCSI tests.
        """
        try:
            pools = list_storage_pools(self.apiClient) or []
        except Exception:
            return ["unable to list storage pools"]
        others = []
        for pool in pools:
            if str(getattr(pool, "id", "")) == str(current_pool_id):
                continue
            details = _parse_pool_details(pool)
            if not _pool_matches_protocol(pool, details, protocol):
                continue
            if details.get("svmName") == getattr(self, "svm_name", None):
                others.append(pool)
                continue
            provider = (getattr(pool, "provider", "") or "").lower()
            if not details and "netapp" in provider and "ontap" in provider:
                others.append(pool)
        return others

    # ---- virtual router readiness and VM operations --------------------

    def _unhealthy_routers(self):
        """Describe the test account's routers that are not ready.

        A router is not ready when it is not Running or reports failed health
        checks. Returns [] when every router is ready, or when none exists
        yet (the first VM deploy creates it).
        """
        cmd = listRoutersAPI.listRoutersCmd()
        cmd.listall = True
        if self.zone is not None:
            cmd.zoneid = self.zone.id
        if self.account is not None:
            cmd.account = self.account.name
            cmd.domainid = self.account.domainid
        unready = []
        for router in self.apiClient.listRouters(cmd) or []:
            state = getattr(router, "state", "") or ""
            failed = bool(getattr(router, "healthchecksfailed", False))
            if state.lower() != "running" or failed:
                unready.append(
                    "%s (state=%s, healthchecksfailed=%s)"
                    % (getattr(router, "name", "router"), state, failed))
        return unready

    def _wait_for_routers_healthy(self, timeout=None):
        """Wait, for a bounded time, until the guest router is ready.

        Returns True when ready (or when readiness cannot be determined) and
        False when it is still not ready after the timeout. It never raises:
        a router that stays flagged is reported in the log, and the VM
        operation that follows then decides the test. After one timeout the
        class stops waiting, so a router with a permanent health warning
        costs one wait, not one per VM operation.
        """
        timeout = self.ROUTER_HEALTHY_TIMEOUT if timeout is None else timeout
        if self.__class__._router_wait_exhausted:
            timeout = 0
        deadline = time.time() + timeout
        while True:
            try:
                unready = self._unhealthy_routers()
            except Exception as error:
                log_progress(
                    logger, "warning",
                    "Cannot read router health, continuing: %s", error)
                return True
            if not unready:
                return True
            if time.time() >= deadline:
                break
            log_progress(
                logger, "info", "Waiting for router to be ready: %s",
                "; ".join(unready))
            time.sleep(self.ROUTER_POLL_INTERVAL)
        if timeout:
            self.__class__._router_wait_exhausted = True
        log_progress(
            logger, "warning",
            "Router still not ready after %ss: %s", timeout,
            "; ".join(unready))
        return False

    def _deploy_vm(self, cmd):
        """Deploy a VM once the router is ready, and let a new one settle."""
        self._wait_for_routers_healthy()
        vm = self.apiClient.deployVirtualMachine(cmd)
        # The first deploy creates the guest network's router.
        self._wait_for_routers_healthy()
        return vm

    def _start_vm(self, vm_id):
        """Start a stopped VM, retrying a bounded number of times.

        A start can fail only because the router was briefly unreachable
        ("Unable to apply dhcp entry on router"); CloudStack then rolls the
        VM back to Stopped. That, and only that, is retried. A VM in any
        other state, or the last attempt failing, raises with every attempt's
        error so the cause is not hidden. Returns once the VM is Running; a
        VM that is already Running is left alone.
        """
        vms = self.apiClient.listVirtualMachines(_list_vms_cmd(vm_id)) or []
        if vms and (vms[0].state or "").lower() == "running":
            return
        cmd = startVirtualMachineAPI.startVirtualMachineCmd()
        cmd.id = vm_id
        attempts = self.VM_START_ATTEMPTS
        errors = []
        for attempt in range(1, attempts + 1):
            self._wait_for_routers_healthy()
            try:
                self.apiClient.startVirtualMachine(cmd)
                self._poll_vm_state(vm_id, "Running", timeout=900)
                return
            except Exception as error:
                errors.append("attempt %d/%d: %s" % (attempt, attempts, error))
                vms = self.apiClient.listVirtualMachines(
                    _list_vms_cmd(vm_id)) or []
                state = (vms[0].state if vms else "") or ""
                if attempt == attempts or state.lower() != "stopped":
                    raise Exception(
                        "startVirtualMachine failed after %d attempt(s), "
                        "VM state '%s':\n%s"
                        % (attempt, state, "\n".join(errors))) from error
                log_progress(
                    logger, "warning",
                    "startVirtualMachine attempt %d/%d failed, retrying in "
                    "%ss: %s", attempt, attempts, self.VM_START_RETRY_DELAY,
                    error)
                time.sleep(self.VM_START_RETRY_DELAY)

    def _poll_vm_state(self, vm_id, target_state, timeout=300, interval=10):
        """
        Poll listVirtualMachines until the VM reaches target_state.
        Fails immediately when the VM lands in a terminal state other than
        the target instead of waiting out the full timeout.
        """
        deadline = time.time() + timeout
        current_state = "unknown"
        target = target_state.lower()
        while time.time() < deadline:
            vms = self.apiClient.listVirtualMachines(_list_vms_cmd(vm_id))
            if vms:
                current_state = vms[0].state
                current = (current_state or "").lower()
                if current == target:
                    return vms[0]
                if current in self._VM_TERMINAL_STATES:
                    self.fail(
                        "VM %s entered terminal state '%s' while waiting for '%s'"
                        % (vm_id, current_state, target_state)
                    )
            time.sleep(interval)
        self.fail(
            "VM %s did not reach state '%s' within %ds (last: '%s')"
            % (vm_id, target_state, timeout, current_state)
        )

    # ---- template-cache assertions ------------------------------------

    def _is_iscsi(self):
        return self.PROTOCOL.upper() == "ISCSI"

    def _root_volume_for_vm(self, vm_id):
        vols = self.apiClient.listVolumes(_list_vols_for_vm(vm_id)) or []
        roots = [
            v for v in vols
            if str(getattr(v, "type", "")).upper() == "ROOT"
        ]
        self.assertTrue(roots, "No ROOT volume for VM %s" % vm_id)
        return roots[0]

    def _assert_root_on_pool(self, vm_id, pool):
        root = self._root_volume_for_vm(vm_id)
        self.assertEqual(
            str(root.storageid), str(pool.id),
            "ROOT volume storageid=%s should equal ONTAP pool id=%s "
            "(check service-offering / pool storage tags)"
            % (root.storageid, pool.id),
        )
        return root

    def _wait_for_ready_spool_ref(self, pool_db_id, timeout=600):
        spool = tcu.wait_for_spool_ref(
            self.dbConnection, pool_db_id, self.__class__.template_db_id,
            timeout=timeout,
        )
        tcu.assert_spool_ref_ready(
            self, spool, expect_local_path=self._is_iscsi(),
        )
        return spool

    def _assert_single_ready_spool_ref(self, pool_db_id):
        count = tcu.count_template_spool_refs(
            self.dbConnection, pool_db_id, self.__class__.template_db_id,
        )
        self.assertEqual(
            count, 1, "Expected one template_spool_ref, got %s" % count,
        )
        spool = tcu.get_template_spool_ref(
            self.dbConnection, pool_db_id, self.__class__.template_db_id,
        )
        tcu.assert_spool_ref_ready(
            self, spool, expect_local_path=self._is_iscsi(),
        )
        return spool

    def _assert_cache_on_ontap(self, pool, spool_ref):
        if self._is_iscsi():
            tcu.assert_iscsi_template_cache_lun(
                self, self.ontap, self.svm_name, pool.name,
                self.__class__.template_db_id,
            )
            cache_count = tcu.count_iscsi_template_cache_luns(
                self.ontap, self.svm_name, pool.name,
                self.__class__.template_db_id,
            )
            self.assertEqual(
                cache_count, 1,
                "Expected exactly one cs_tmpl_%s LUN, found %s"
                % (self.__class__.template_db_id, cache_count),
            )
        else:
            tcu.assert_nfs_template_cache_file(
                self, self.ontap, pool.name, spool_ref.get("install_path")
            )

    def _count_non_cache_luns(self, pool):
        return tcu.count_luns_excluding_template_cache(
            self.ontap, self.svm_name, pool.name
        )

    def _wait_for_non_cache_lun_count(self, pool, expected, timeout=180,
                                      interval=10):
        """Poll until the FlexVol holds ``expected`` non-cache LUNs."""
        deadline = time.time() + timeout
        current = self._count_non_cache_luns(pool)
        while current != expected and time.time() < deadline:
            time.sleep(interval)
            current = self._count_non_cache_luns(pool)
        self.assertEqual(
            current, expected,
            "Expected %s non-cache LUNs in FlexVol '%s', found %s"
            % (expected, pool.name, current),
        )

    def _poll_pool_capacity(self, pool_id, expected_bytes, timeout=120,
                            interval=5):
        """Poll listStoragePools until capacitybytes equals expected_bytes."""
        start = time.time()
        deadline = start + timeout
        attempt = 0
        current = 0
        log_progress(
            logger, "info",
            "Waiting for pool %s to report capacitybytes=%d "
            "(timeout=%ds, poll every %ds).",
            pool_id, expected_bytes, timeout, interval,
        )
        while time.time() < deadline:
            attempt += 1
            elapsed = int(time.time() - start)
            remaining = max(0, int(deadline - time.time()))
            pools = list_storage_pools(self.apiClient, id=pool_id)
            if pools:
                current = int(getattr(pools[0], "capacitybytes", 0) or 0)
                if current == expected_bytes:
                    log_progress(
                        logger, "info",
                        "Pool %s reported capacitybytes=%d after %ds (%d polls).",
                        pool_id, expected_bytes, elapsed, attempt,
                    )
                    return pools[0]
            log_progress(
                logger, "info",
                "Capacity poll #%d: pool %s capacitybytes=%d (want %d) "
                "[elapsed %ds, ~%ds left]",
                attempt, pool_id, current, expected_bytes,
                elapsed, remaining,
            )
            time.sleep(interval)
        log_progress(
            logger, "error",
            "Pool %s did not report capacitybytes=%d within %ds (last: %d).",
            pool_id, expected_bytes, timeout, current,
        )
        self.fail(
            "Pool %s did not report capacitybytes=%d within %ds (last: %d)"
            % (pool_id, expected_bytes, timeout, current)
        )

    def _poll_kvm_pool_capacity(self, pool_id, volume_name, expected_bytes,
                                timeout=120, interval=5):
        """Poll the KVM NFS mount until it reports the resized capacity."""
        self.assertTrue(
            self.kvm_hosts_ssh_creds,
            "No KVM host SSH credentials are configured for host-side "
            "capacity verification",
        )
        volume = self.ontap.get_volume(volume_name)
        self.assertIsNotNone(
            volume,
            "ONTAP FlexVol '%s' was not found for host-side capacity "
            "verification" % volume_name,
        )
        reserve_percent = (
            volume.get("space", {}).get("snapshot", {}).get("reserve_percent")
        )
        self.assertIsNotNone(
            reserve_percent,
            "ONTAP FlexVol '%s' did not report "
            "space.snapshot.reserve_percent" % volume_name,
        )
        reserve_percent = int(reserve_percent)
        self.assertGreaterEqual(reserve_percent, 0)
        self.assertLessEqual(reserve_percent, 100)
        # CloudStack and ONTAP report provisioned size, while statvfs reports
        # capacity after the FlexVol's configurable snapshot reserve.
        expected_host_bytes = (
            expected_bytes * (100 - reserve_percent) // 100
        )
        tolerance = max(1024 * 1024 * 1024, expected_host_bytes // 10000)
        deadline = time.time() + timeout
        observed = {}
        errors = {}

        while time.time() < deadline:
            observed = {}
            errors = {}
            for creds in self.kvm_hosts_ssh_creds:
                host_ip = creds["host"]
                try:
                    ssh = SshClient(
                        host_ip, 22,
                        creds["user"], creds["password"],
                        retries=3, delay=3, timeout=15.0,
                    )
                    output = ssh.execute(
                        "df -B1 --output=size '/mnt/%s' 2>/dev/null | "
                        "awk 'NR == 2 {print $1}'" % pool_id
                    )
                    values = [
                        line.strip() for line in output if line.strip().isdigit()
                    ]
                    if values:
                        observed[host_ip] = int(values[-1])
                    else:
                        errors[host_ip] = "NFS pool is not mounted or has no capacity"
                except Exception as ex:
                    errors[host_ip] = str(ex)

            if observed and all(
                    abs(size - expected_host_bytes) <= tolerance
                    for size in observed.values()):
                logger.info(
                    "KVM hosts report resized pool %s usable capacity near "
                    "%d B (%d%% snapshot reserve on %d B provisioned): %s",
                    pool_id, expected_host_bytes, reserve_percent,
                    expected_bytes, observed,
                )
                return observed
            time.sleep(interval)

        self.fail(
            "KVM hosts did not report pool %s usable capacity near %d B "
            "(%d%% snapshot reserve on %d B provisioned) within %ds "
            "(tolerance=%d B, observed=%s, errors=%s)"
            % (pool_id, expected_host_bytes, reserve_percent, expected_bytes,
               timeout, tolerance, observed, errors)
        )

    def _poll_ontap_volume_size(self, volume_name, expected_bytes,
                                timeout=120, interval=5):
        """Poll ONTAP until the FlexVol space.size equals expected_bytes."""
        start = time.time()
        deadline = start + timeout
        attempt = 0
        current = 0
        log_progress(
            logger, "info",
            "Waiting for ONTAP FlexVol '%s' to report space.size=%d "
            "(timeout=%ds, poll every %ds).",
            volume_name, expected_bytes, timeout, interval,
        )
        while time.time() < deadline:
            attempt += 1
            elapsed = int(time.time() - start)
            remaining = max(0, int(deadline - time.time()))
            volume = self.ontap.get_volume(volume_name)
            if volume:
                current = int(volume.get("space", {}).get("size", 0) or 0)
                if current == expected_bytes:
                    log_progress(
                        logger, "info",
                        "ONTAP FlexVol '%s' reported space.size=%d after "
                        "%ds (%d polls).",
                        volume_name, expected_bytes, elapsed, attempt,
                    )
                    return volume
            log_progress(
                logger, "info",
                "ONTAP capacity poll #%d: FlexVol '%s' space.size=%d "
                "(want %d) [elapsed %ds, ~%ds left]",
                attempt, volume_name, current, expected_bytes,
                elapsed, remaining,
            )
            time.sleep(interval)
        log_progress(
            logger, "error",
            "ONTAP FlexVol '%s' did not report space.size=%d within %ds "
            "(last: %d).",
            volume_name, expected_bytes, timeout, current,
        )
        self.fail(
            "ONTAP FlexVol '%s' did not report space.size=%d within %ds "
            "(last: %d)"
            % (volume_name, expected_bytes, timeout, current)
        )

    def _cs_volume_snapshot(self, vol_id):
        """Capture id, state, size, and pool so a later check can detect mutation."""
        vol = self._get_cs_volume(vol_id)
        self.assertIsNotNone(
            vol, "CloudStack volume %s is not listed in listVolumes" % vol_id
        )
        pool_id = getattr(vol, "storageid", None)
        return {
            "id": getattr(vol, "id", None),
            "state": getattr(vol, "state", None),
            "size": int(getattr(vol, "size", 0) or 0),
            "poolid": pool_id,
        }

    def _assert_cs_volume_untouched(self, before, label):
        """Assert listVolumes still returns the same id, state, size, and pool."""
        after = self._cs_volume_snapshot(before["id"])
        self.assertEqual(
            after["id"], before["id"],
            "[%s] CloudStack volume id changed (%s -> %s)"
            % (label, before["id"], after["id"]),
        )
        self.assertEqual(
            after["state"], before["state"],
            "[%s] CloudStack volume state changed (%s -> %s)"
            % (label, before["state"], after["state"]),
        )
        self.assertEqual(
            after["size"], before["size"],
            "[%s] CloudStack volume size changed (%s -> %s)"
            % (label, before["size"], after["size"]),
        )
        self.assertEqual(
            after["poolid"], before["poolid"],
            "[%s] CloudStack volume poolid changed (%s -> %s)"
            % (label, before["poolid"], after["poolid"]),
        )

    def _align_flexvol_bytes(self, value):
        """Round *value* down to the 4 KiB boundary ONTAP uses for FlexVol size."""
        return (int(value) // 4096) * 4096

    def _flexvol_used_bytes(self, vol_name):
        """ONTAP physical used bytes on the FlexVol (used + reserved)."""
        ontap_vol = self.ontap.get_volume(vol_name)
        self.assertIsNotNone(
            ontap_vol, "ONTAP FlexVol '%s' not found" % vol_name
        )
        space = ontap_vol.get("space") or {}
        return int(space.get("used") or 0)

    def _fill_flexvol_above_minimum(self, vol_name, timeout=90):
        """Write a FlexVol file until ONTAP used space exceeds the minimum.

        Returns ``(filler_filename_or_None, used_bytes)``.  The caller must
        delete any returned filename.  No CloudStack volume or VM is created.
        """
        used = self._flexvol_used_bytes(vol_name)
        if used > self.ONTAP_MIN_FLEXVOL_SIZE:
            log_progress(
                logger, "info",
                "FlexVol '%s' already has %d B used (ONTAP FlexVol minimum "
                "%d B); no filler file needed",
                vol_name, used, self.ONTAP_MIN_FLEXVOL_SIZE,
            )
            return None, used
        log_progress(
            logger, "info",
            "FlexVol '%s' has %d B used; writing %d B filler file '%s'",
            vol_name, used, self.FILLER_SIZE, self.FILLER_FILENAME,
        )
        self.ontap.write_file_in_volume(
            vol_name, self.FILLER_FILENAME, self.FILLER_SIZE
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            used = self._flexvol_used_bytes(vol_name)
            if used > self.ONTAP_MIN_FLEXVOL_SIZE:
                break
            time.sleep(2)
        self.assertGreater(
            used, self.ONTAP_MIN_FLEXVOL_SIZE,
            "FlexVol '%s' still has only %d B used after writing a %d B "
            "filler file; cannot exceed the ONTAP FlexVol minimum of %d B"
            % (vol_name, used, self.FILLER_SIZE, self.ONTAP_MIN_FLEXVOL_SIZE),
        )
        log_progress(
            logger, "info",
            "FlexVol '%s' has %d B used after filler file '%s'",
            vol_name, used, self.FILLER_FILENAME,
        )
        return self.FILLER_FILENAME, used

    def _delete_filler_file(self, vol_name, filename):
        if not filename or not vol_name:
            return
        try:
            self.ontap.delete_file_in_volume(vol_name, filename)
        except Exception as exc:
            logger.warning(
                "could not delete filler file '%s' in FlexVol '%s': %s",
                filename, vol_name, exc,
            )
        if self.__class__.filler_filename == filename:
            self.__class__.filler_filename = None
            self.__class__.filler_flexvol = None

    def _shrink_target_below_used(self, used_bytes):
        """4 KiB-aligned size below used_bytes but above the FlexVol min."""
        used_bytes = int(used_bytes)
        self.assertGreater(
            used_bytes, self.ONTAP_MIN_FLEXVOL_SIZE,
            "Used capacity %d B is not above the ONTAP FlexVol "
            "minimum %d B; cannot distinguish a used-capacity reject "
            "from a minimum-size reject"
            % (used_bytes, self.ONTAP_MIN_FLEXVOL_SIZE),
        )
        target = self._align_flexvol_bytes(used_bytes - 4096)
        if target <= self.ONTAP_MIN_FLEXVOL_SIZE:
            target = self._align_flexvol_bytes(
                (used_bytes + self.ONTAP_MIN_FLEXVOL_SIZE) // 2
            )
        self.assertGreater(
            target, self.ONTAP_MIN_FLEXVOL_SIZE,
            "Shrink target %d B is not above the ONTAP FlexVol minimum %d B"
            % (target, self.ONTAP_MIN_FLEXVOL_SIZE),
        )
        self.assertLess(
            target, used_bytes,
            "Shrink target %d B must be below used capacity %d B"
            % (target, used_bytes),
        )
        return target

    def _assert_capacity_update_rejected(
            self, cmd_pool_id, capacitybytes, label, verify_pool_id,
            volume_name, expected_error=None):
        """Assert updateStoragePool(capacitybytes) fails and sizes stay put.

        CloudStack and ONTAP are compared against their own pre-request values
        because the two do not have to agree: a FlexVol created with a snapshot
        reserve reports a larger space.size than the usable capacity
        CloudStack records.
        """
        listed = list_storage_pools(self.apiClient, id=verify_pool_id)
        self.assertTrue(
            listed,
            "[%s] listStoragePools returned no result for pool %s"
            % (label, verify_pool_id),
        )
        ontap_vol = self.ontap.get_volume(volume_name)
        self.assertIsNotNone(
            ontap_vol,
            "[%s] ONTAP FlexVol '%s' not found" % (label, volume_name),
        )
        before_cs = int(getattr(listed[0], "capacitybytes", 0) or 0)
        before_ontap = int(ontap_vol.get("space", {}).get("size", 0) or 0)
        log_progress(
            logger, "info",
            "Negative resize %s: pool_id=%s capacitybytes=%s "
            "(expect reject; CS=%d B ONTAP=%d B)",
            label, cmd_pool_id, capacitybytes, before_cs, before_ontap,
        )
        cmd = updateStoragePoolAPI.updateStoragePoolCmd()
        cmd.id = cmd_pool_id
        cmd.capacitybytes = capacitybytes
        with self.assertRaises(CloudstackAPIException) as caught:
            self.apiClient.updateStoragePool(cmd)
        error_text = str(caught.exception)
        log_progress(
            logger, "info", "Rejected resize %s: %s", label, error_text,
        )
        if expected_error:
            needles = (
                expected_error
                if isinstance(expected_error, (list, tuple))
                else (expected_error,)
            )
            self.assertTrue(
                any(needle in error_text for needle in needles),
                "[%s] expected the rejection to report one of %r, got: %s"
                % (label, needles, error_text),
            )

        listed = list_storage_pools(self.apiClient, id=verify_pool_id)
        self.assertTrue(
            listed,
            "[%s] pool disappeared after rejected resize" % label,
        )
        after_cs = int(getattr(listed[0], "capacitybytes", 0) or 0)
        self.assertEqual(
            after_cs, before_cs,
            "[%s] CloudStack capacity changed after rejected resize "
            "(got %d, want %d)" % (label, after_cs, before_cs),
        )
        self.assertEqual(
            listed[0].state, "Up",
            "[%s] pool should remain Up after rejected resize, got '%s'"
            % (label, listed[0].state),
        )
        ontap_vol = self.ontap.get_volume(volume_name)
        self.assertIsNotNone(
            ontap_vol,
            "[%s] ONTAP FlexVol disappeared after rejected resize" % label,
        )
        after_ontap = int(ontap_vol.get("space", {}).get("size", 0) or 0)
        self.assertEqual(
            after_ontap, before_ontap,
            "[%s] ONTAP FlexVol size changed after rejected resize "
            "(got %d, want %d)" % (label, after_ontap, before_ontap),
        )

    def _create_volume(self, pool_id, offering=None, size=None, miniops=None,
                       maxiops=None, name=None):
        """Create a data volume on the given pool.

        With no extras, the class disk offering and a generated name are used.
        When offering is set, size, miniops, and maxiops are sent only when
        given, and the volume is tracked for QoS cleanup.
        """
        cmd = createVolumeAPI.createVolumeCmd()
        if name is not None:
            cmd.name = name
        elif offering is not None:
            cmd.name = "%s%d" % (
                self._vol_name_prefix, random.randint(100000, 999999))
        else:
            cmd.name = "%s_%d" % (self._vol_name_prefix, random.randint(0, 99999))
        if offering is not None:
            cmd.diskofferingid = offering.id
        else:
            cmd.diskofferingid = self.disk_offering_id
        cmd.zoneid = self.zone.id
        cmd.storageid = pool_id
        cmd.account = self.account.name
        cmd.domainid = self.domain.id
        if size is not None:
            cmd.size = int(size)
        if miniops is not None:
            cmd.miniops = int(miniops)
        if maxiops is not None:
            cmd.maxiops = int(maxiops)
        volume = self.apiClient.createVolume(cmd)
        if offering is not None:
            self._remember_volume(volume)
        return volume

    def _resize_volume(self, volume_id, size_gib=None, shrink_ok=False,
                       disk_offering=None):
        """Resize a volume by size, or move it onto another disk offering.

        A fixed offering supplies its own size, so no size is sent when
        disk_offering is set. The API rejects a size on a non-custom offering.
        """
        cmd = resizeVolumeAPI.resizeVolumeCmd()
        cmd.id = volume_id
        if disk_offering is not None:
            cmd.diskofferingid = disk_offering.id
        else:
            cmd.size = size_gib
            if shrink_ok:
                cmd.shrinkok = True
        return self.apiClient.resizeVolume(cmd)

    def _poll_volume_size(self, volume_id, expected_bytes, timeout=180,
                          interval=5):
        """Poll until a volume is Ready with the expected size in bytes."""
        deadline = time.time() + timeout
        last_size = None
        last_state = "not listed"
        while time.time() < deadline:
            cmd = listVolumesAPI.listVolumesCmd()
            cmd.id = volume_id
            cmd.listall = True
            volumes = self.apiClient.listVolumes(cmd) or []
            if volumes:
                size = int(getattr(volumes[0], "size", 0) or 0)
                state = getattr(volumes[0], "state", "")
                last_size = size
                last_state = state
                if size == expected_bytes and state == "Ready":
                    return volumes[0]
            time.sleep(interval)
        self.fail(
            "Volume %s did not reach Ready with size %s within %ds "
            "(last size=%s, state=%s)"
            % (volume_id, expected_bytes, timeout, last_size, last_state)
        )

    def _get_qcow2_virtual_size(self, pool_uuid, volume_path):
        """Read a qcow2 virtual size from the KVM host mounting the NFS pool."""
        return kvm_host.get_qcow2_virtual_size(
            self.kvm_hosts_ssh_creds, pool_uuid, volume_path)

    def _get_vm_data_disk_capacity(self, instance_name):
        """Return the libvirt capacity of the VM's first data disk in bytes."""
        return kvm_host.get_vm_data_disk_capacity(
            self.kvm_hosts_ssh_creds, instance_name)

    def _get_db_volume_size(self, volume_uuid):
        """Query the cloud DB directly for the size (bytes) stored in the
        ``volumes`` table for *volume_uuid*.

        Uses the per-suite ``dbConnection`` set in ``setUpClass`` (consistent
        with the pattern in all other ONTAP test suites).

        Returns the integer size, or None if the row is not found.
        This validates that the ONTAP driver's ``volumeDao.update()`` call
        persisted the new size to the database — independently of the
        CloudStack API layer.
        """
        db = self.__class__.dbConnection
        rows = db.execute(
            "SELECT size FROM volumes WHERE uuid = %s AND removed IS NULL",
            params=(volume_uuid,),
        )
        if not rows:
            return None
        return int(rows[0][0])

    def _delete_pool(self, pool_id, forced=False):
        """Issue deleteStoragePool for the given pool id."""
        cmd = deleteStoragePoolAPI.deleteStoragePoolCmd()
        cmd.id = pool_id
        if forced:
            cmd.forced = True
        self.apiClient.deleteStoragePool(cmd)


# ---------------------------------------------------------------------------
# Module-level VM helpers
# ---------------------------------------------------------------------------

def _list_vms_cmd(vm_id):
    cmd = listVirtualMachinesAPI.listVirtualMachinesCmd()
    cmd.id = vm_id
    cmd.listall = True
    return cmd


def _list_vols_cmd(vol_id):
    cmd = listVolumesAPI.listVolumesCmd()
    cmd.id = vol_id
    cmd.listall = True
    return cmd


def _wait_for_vm_state(api_client, vm_id, target_state, timeout=120,
                       interval=5):
    """Poll listVirtualMachines until the VM reaches target_state.

    Returns the last VM object seen, which may not be in target_state if the
    timeout expires — callers assert on the state themselves.
    """
    deadline = time.time() + timeout
    vm_obj = None
    while time.time() < deadline:
        vms = api_client.listVirtualMachines(_list_vms_cmd(vm_id)) or []
        if vms:
            vm_obj = vms[0]
            if vm_obj.state == target_state:
                return vm_obj
        time.sleep(interval)
    return vm_obj
