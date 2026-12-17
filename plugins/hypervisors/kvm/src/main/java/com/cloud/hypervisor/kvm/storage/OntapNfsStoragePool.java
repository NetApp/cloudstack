// Licensed to the Apache Software Foundation (ASF) under one
// or more contributor license agreements.  See the NOTICE file
// distributed with this work for additional information
// regarding copyright ownership.  The ASF licenses this file
// to you under the Apache License, Version 2.0 (the
// "License"); you may not use this file except in compliance
// with the License.  You may obtain a copy of the License at
//
//   http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing,
// software distributed under the License is distributed on an
// "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
// KIND, either express or implied.  See the License for the
// specific language governing permissions and limitations
// under the License.
package com.cloud.hypervisor.kvm.storage;

import java.util.List;
import java.util.Map;

import org.apache.cloudstack.utils.qemu.QemuImg.PhysicalDiskFormat;
import org.apache.logging.log4j.LogManager;
import org.apache.logging.log4j.Logger;
import org.joda.time.Duration;

import com.cloud.agent.api.to.HostTO;
import com.cloud.agent.properties.AgentProperties;
import com.cloud.agent.properties.AgentPropertiesFileHandler;
import com.cloud.hypervisor.kvm.resource.KVMHABase.HAStoragePool;
import com.cloud.storage.Storage;
import com.cloud.storage.Storage.StoragePoolType;
import com.cloud.utils.exception.CloudRuntimeException;
import com.cloud.utils.script.OutputInterpreter;
import com.cloud.utils.script.Script;

/**
 * Pool object for an ONTAP NFS export mounted by {@link OntapNfsStorageAdaptor}.
 * Libvirt is not given a storage pool; it only starts the VM against the qcow2 file.
 */
public class OntapNfsStoragePool implements KVMStoragePool {

    protected Logger logger = LogManager.getLogger(getClass());

    private final String uuid;
    private final String sourceHost;
    private final int sourcePort;
    private final String sourceDir;
    private final String localPath;
    private final Map<String, String> details;
    private final StorageAdaptor storageAdaptor;

    private long capacity;
    private long used;
    private long available;

    public OntapNfsStoragePool(String uuid, String sourceHost, int sourcePort, String sourceDir, String localPath,
            Map<String, String> details, StorageAdaptor storageAdaptor) {
        this.uuid = uuid;
        this.sourceHost = sourceHost;
        this.sourcePort = sourcePort;
        this.sourceDir = sourceDir;
        this.localPath = localPath;
        this.details = details;
        this.storageAdaptor = storageAdaptor;
    }

    void updateCapacity(long capacity, long used, long available) {
        this.capacity = capacity;
        this.used = used;
        this.available = available;
    }

    @Override
    public KVMPhysicalDisk createPhysicalDisk(String name, PhysicalDiskFormat format, Storage.ProvisioningType provisioningType, long size, byte[] passphrase) {
        return storageAdaptor.createPhysicalDisk(name, this, format, provisioningType, size, passphrase);
    }

    @Override
    public KVMPhysicalDisk createPhysicalDisk(String name, Storage.ProvisioningType provisioningType, long size, byte[] passphrase) {
        return storageAdaptor.createPhysicalDisk(name, this, getDefaultFormat(), provisioningType, size, passphrase);
    }

    @Override
    public boolean connectPhysicalDisk(String volumeUuid, Map<String, String> details) {
        return storageAdaptor.connectPhysicalDisk(volumeUuid, this, details, false);
    }

    @Override
    public KVMPhysicalDisk getPhysicalDisk(String volumeUuid) {
        return storageAdaptor.getPhysicalDisk(volumeUuid, this);
    }

    @Override
    public boolean disconnectPhysicalDisk(String volumeUuid) {
        return storageAdaptor.disconnectPhysicalDisk(volumeUuid, this);
    }

    @Override
    public boolean deletePhysicalDisk(String volumeUuid, Storage.ImageFormat format) {
        return storageAdaptor.deletePhysicalDisk(volumeUuid, this, format);
    }

    @Override
    public List<KVMPhysicalDisk> listPhysicalDisks() {
        return storageAdaptor.listPhysicalDisks(uuid, this);
    }

    @Override
    public String getUuid() {
        return uuid;
    }

    @Override
    public long getCapacity() {
        return capacity;
    }

    @Override
    public long getUsed() {
        return used;
    }

    @Override
    public long getAvailable() {
        return available;
    }

    @Override
    public boolean refresh() {
        return storageAdaptor.refresh(this);
    }

    @Override
    public boolean isExternalSnapshot() {
        return false;
    }

    @Override
    public String getLocalPath() {
        return localPath;
    }

    @Override
    public String getSourceHost() {
        return sourceHost;
    }

    @Override
    public String getSourceDir() {
        return sourceDir;
    }

    @Override
    public int getSourcePort() {
        return sourcePort;
    }

    @Override
    public String getAuthUserName() {
        return null;
    }

    @Override
    public String getAuthSecret() {
        return null;
    }

    @Override
    public StoragePoolType getType() {
        return StoragePoolType.OntapNFS;
    }

    @Override
    public boolean delete() {
        return storageAdaptor.deleteStoragePool(this);
    }

    @Override
    public PhysicalDiskFormat getDefaultFormat() {
        return PhysicalDiskFormat.QCOW2;
    }

    @Override
    public boolean createFolder(String path) {
        return storageAdaptor.createFolder(uuid, path, localPath);
    }

    @Override
    public boolean supportsConfigDriveIso() {
        return true;
    }

    @Override
    public Map<String, String> getDetails() {
        return details;
    }

    /**
     * The manager registers a pool for heartbeat when this returns true.
     * OntapNFS stays out of {@code LIBVIRT_STORAGE_POOL_TYPES_WITH_HA_SUPPORT}: that list makes
     * KVMHAMonitor look the pool up in libvirt and drop it, and this pool has no libvirt storage pool.
     */
    @Override
    public boolean isPoolSupportHA() {
        return true;
    }

    @Override
    public String getHearthBeatPath() {
        String kvmScriptsDir = AgentPropertiesFileHandler.getPropertyValue(AgentProperties.KVM_SCRIPTS_DIR);
        String scriptPath = Script.findScript(kvmScriptsDir, "kvmheartbeat.sh");
        if (scriptPath == null) {
            throw new CloudRuntimeException("Unable to find heartbeat script 'kvmheartbeat.sh' in directory: " + kvmScriptsDir);
        }
        return scriptPath;
    }

    @Override
    public String createHeartBeatCommand(HAStoragePool primaryStoragePool, String hostPrivateIp, boolean hostValidation) {
        Script cmd = new Script(primaryStoragePool.getPool().getHearthBeatPath(), HeartBeatUpdateTimeoutInMs, logger);
        cmd.add("-i", primaryStoragePool.getPoolIp());
        cmd.add("-p", primaryStoragePool.getPoolMountSourcePath());
        cmd.add("-m", primaryStoragePool.getMountDestPath());
        if (hostValidation) {
            cmd.add("-h", hostPrivateIp);
        } else {
            cmd.add("-c");
        }
        return cmd.execute();
    }

    @Override
    public String getStorageNodeId() {
        return null;
    }

    @Override
    public Boolean hasHeartBeat(HAStoragePool pool, HostTO host) {
        String hostIp = host.getPrivateNetwork().getIp();
        Script cmd = new Script(getHearthBeatPath(), HeartBeatCheckerTimeoutInMs, logger);
        cmd.add("-i", pool.getPoolIp());
        cmd.add("-p", pool.getPoolMountSourcePath());
        cmd.add("-m", pool.getMountDestPath());
        cmd.add("-h", hostIp);
        cmd.add("-r");
        cmd.add("-t", String.valueOf(HeartBeatUpdateFreqInMs / 1000));
        OutputInterpreter.OneLineParser parser = new OutputInterpreter.OneLineParser();
        String result = cmd.execute(parser);
        String parsedLine = parser.getLine();
        if (result == null && parsedLine != null && parsedLine.contains("DEAD")) {
            logger.warn("Checking heart beat for host IP {} with KVMHAChecker command [{}] returned [{}].", hostIp, cmd.toString(), parsedLine);
            return false;
        }
        return true;
    }

    @Override
    public Boolean hasVmActivity(HAStoragePool pool, HostTO host, Duration activityScriptTimeout, String volumeUUIDListString, String vmActivityCheckPath, long duration) {
        String hostIp = host.getPrivateNetwork().getIp();
        Script cmd = new Script(vmActivityCheckPath, activityScriptTimeout.getStandardSeconds(), logger);
        cmd.add("-i", pool.getPoolIp());
        cmd.add("-p", pool.getPoolMountSourcePath());
        cmd.add("-m", pool.getMountDestPath());
        cmd.add("-h", hostIp);
        cmd.add("-u", volumeUUIDListString);
        cmd.add("-t", String.valueOf(System.currentTimeMillis() / 1000));
        cmd.add("-d", String.valueOf(duration));
        OutputInterpreter.OneLineParser parser = new OutputInterpreter.OneLineParser();
        String result = cmd.execute(parser);
        String parsedLine = parser.getLine();
        if (result == null && parsedLine != null && parsedLine.contains("DEAD")) {
            logger.warn("Checking VM activity for host IP {} with KVMHAVMActivityChecker command [{}] returned [{}].", hostIp, cmd.toString(), parsedLine);
            return false;
        }
        return true;
    }
}
