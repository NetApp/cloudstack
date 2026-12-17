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

import static com.cloud.utils.NumbersUtil.toHumanReadableSize;

import java.io.File;
import java.io.IOException;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.regex.Pattern;

import org.apache.cloudstack.api.ApiConstants;
import org.apache.cloudstack.utils.cryptsetup.KeyFile;
import org.apache.cloudstack.utils.qemu.QemuImg;
import org.apache.cloudstack.utils.qemu.QemuImg.PhysicalDiskFormat;
import org.apache.cloudstack.utils.qemu.QemuImgException;
import org.apache.cloudstack.utils.qemu.QemuImgFile;
import org.apache.cloudstack.utils.qemu.QemuObject;
import org.apache.cloudstack.utils.storage.TemplateDownloaderUtil;
import org.apache.logging.log4j.LogManager;
import org.apache.logging.log4j.Logger;
import org.libvirt.LibvirtException;

import com.cloud.agent.api.to.DiskTO;
import com.cloud.agent.properties.AgentProperties;
import com.cloud.agent.properties.AgentPropertiesFileHandler;
import com.cloud.storage.Storage;
import com.cloud.storage.Storage.StoragePoolType;
import com.cloud.storage.StorageLayer;
import com.cloud.utils.exception.CloudRuntimeException;
import com.cloud.utils.script.Script;

/**
 * Serves {@link StoragePoolType#OntapNFS} pools.
 *
 * The adaptor mounts the NFS export itself ({@code /mnt/<pool-uuid>}) and runs qemu-img against the
 * files on that mount. Libvirt is used only to start the VM. This class does not build storage-pool
 * XML and does not call {@code storagePoolCreateXML}.
 *
 * This must stay in the {@code com.cloud.hypervisor.kvm.storage} package: {@link KVMStoragePoolManager}
 * discovers adaptors by a Reflections scan of that package alone, and an unregistered type silently
 * falls back to {@link LibvirtStorageAdaptor}.
 */
public class OntapNfsStorageAdaptor implements StorageAdaptor {

    protected Logger logger = LogManager.getLogger(getClass());

    static final String MOUNT_ROOT = "/mnt";
    private static final String DEFAULT_MOUNT_OPTIONS = "vers=3";
    private static final Pattern MOUNT_OPTIONS = Pattern.compile("^[A-Za-z0-9,=_.-]+$");

    private final Map<String, OntapNfsStoragePool> pools = new ConcurrentHashMap<>();
    private final StorageLayer storage;

    public OntapNfsStorageAdaptor() {
        this(null);
    }

    public OntapNfsStorageAdaptor(StorageLayer storage) {
        this.storage = storage;
    }

    @Override
    public StoragePoolType getStoragePoolType() {
        return StoragePoolType.OntapNFS;
    }

    @Override
    public KVMStoragePool getStoragePool(String uuid) {
        return getStoragePool(uuid, false);
    }

    @Override
    public KVMStoragePool getStoragePool(String uuid, boolean refreshInfo) {
        OntapNfsStoragePool pool = pools.get(uuid);
        if (pool != null && refreshInfo) {
            refresh(pool);
        }
        return pool;
    }

    @Override
    public KVMStoragePool createStoragePool(String uuid, String host, int port, String path, String userInfo, StoragePoolType type,
            Map<String, String> details, boolean isPrimaryStorage) {
        requireSafeComponent("pool uuid", uuid);
        requireSafeComponent("NFS host", host);
        requireSafeComponent("NFS export", path);

        OntapNfsStoragePool existing = pools.get(uuid);
        if (existing != null) {
            return existing;
        }

        String options = resolveMountOptions(details, port);
        String target = mountPoint(uuid);
        Map<String, String> poolDetails = details == null ? new HashMap<>() : new HashMap<>(details);
        poolDetails.put(ApiConstants.NFS_MOUNT_OPTIONS, options);

        prepareMountPoint(target);
        mountExport(host, path, target, options);

        OntapNfsStoragePool pool = new OntapNfsStoragePool(uuid, host, port, path, target, poolDetails, this);
        pools.put(uuid, pool);
        refresh(pool);
        logger.info("Mounted ONTAP NFS pool {} from {}{} on {}", uuid, host, path, target);
        return pool;
    }

    @Override
    public boolean deleteStoragePool(String uuid) {
        OntapNfsStoragePool pool = pools.get(uuid);
        if (pool == null) {
            return false;
        }
        unmountExport(pool.getLocalPath());
        pools.remove(uuid);
        return true;
    }

    @Override
    public boolean deleteStoragePool(KVMStoragePool pool) {
        return deleteStoragePool(pool.getUuid());
    }

    @Override
    public KVMPhysicalDisk getPhysicalDisk(String volumeUuid, KVMStoragePool pool) {
        File file = resolveVolumeFile(pool, volumeUuid);
        if (!file.exists()) {
            throw new CloudRuntimeException("Volume " + volumeUuid + " does not exist on pool " + pool.getUuid());
        }
        try {
            QemuImg qemu = new QemuImg(0);
            QemuImgFile image = new QemuImgFile(file.getAbsolutePath());
            Map<String, String> info = qemu.info(image);
            KVMPhysicalDisk disk = new KVMPhysicalDisk(file.getAbsolutePath(), file.getName(), pool);
            disk.setFormat(formatOf(info.get(QemuImg.FILE_FORMAT)));
            disk.setSize(file.length());
            String virtualSize = info.get(QemuImg.VIRTUAL_SIZE);
            if (virtualSize != null) {
                disk.setVirtualSize(Long.parseLong(virtualSize));
            } else {
                disk.setVirtualSize(file.length());
            }
            return disk;
        } catch (QemuImgException | LibvirtException e) {
            throw new CloudRuntimeException("Failed to read volume " + file.getAbsolutePath(), e);
        }
    }

    @Override
    public KVMPhysicalDisk createPhysicalDisk(String name, KVMStoragePool pool, PhysicalDiskFormat format, Storage.ProvisioningType provisioningType, long size, byte[] passphrase) {
        if (format == null) {
            format = pool.getDefaultFormat();
        }
        String volPath = pool.getLocalPath() + File.separator + name;
        if (format == PhysicalDiskFormat.DIR) {
            File dir = new File(volPath);
            if (!dir.isDirectory() && !dir.mkdirs()) {
                throw new CloudRuntimeException("Failed to create directory " + volPath);
            }
            KVMPhysicalDisk disk = new KVMPhysicalDisk(volPath, name, pool);
            disk.setFormat(format);
            disk.setSize(size);
            disk.setVirtualSize(size);
            return disk;
        }

        logger.info("Creating volume {} ({}) in pool {} with size {}", name, format, pool.getUuid(), toHumanReadableSize(size));
        QemuImgFile destFile = new QemuImgFile(volPath, format);
        destFile.setSize(size);
        Map<String, String> options = new HashMap<>();
        Storage.ProvisioningType effective = provisioningType == null ? Storage.ProvisioningType.THIN : provisioningType;
        options.put(QemuImg.PREALLOCATION, QemuImg.PreallocationType.getPreallocationType(effective).toString());
        List<QemuObject> passphraseObjects = new ArrayList<>();
        QemuObject.EncryptFormat encryptFormat = null;
        try (KeyFile keyFile = new KeyFile(passphrase)) {
            QemuImg qemu = new QemuImg(0);
            if (keyFile.isSet()) {
                passphraseObjects.add(QemuObject.prepareSecretForQemuImg(format, QemuObject.EncryptFormat.LUKS, keyFile.toString(), "sec0", options));
                if (format == PhysicalDiskFormat.RAW) {
                    destFile.setSize(destFile.getSize() - (16L << 20));
                    destFile.setFormat(PhysicalDiskFormat.LUKS);
                }
                encryptFormat = QemuObject.EncryptFormat.LUKS;
            }
            qemu.create(destFile, null, options, passphraseObjects);
            Map<String, String> info = qemu.info(destFile);
            KVMPhysicalDisk disk = new KVMPhysicalDisk(volPath, name, pool);
            disk.setFormat(format);
            disk.setSize(new File(volPath).length());
            disk.setVirtualSize(Long.parseLong(info.get(QemuImg.VIRTUAL_SIZE)));
            disk.setQemuEncryptFormat(encryptFormat);
            return disk;
        } catch (QemuImgException | LibvirtException | IOException e) {
            throw new CloudRuntimeException("Failed to create " + volPath + " due to a failed execution of qemu-img", e);
        }
    }

    @Override
    public boolean connectPhysicalDisk(String volumePath, KVMStoragePool pool, Map<String, String> details, boolean isVMMigrate) {
        return true;
    }

    @Override
    public boolean disconnectPhysicalDisk(String volumePath, KVMStoragePool pool) {
        return true;
    }

    @Override
    public boolean disconnectPhysicalDisk(Map<String, String> volumeToDisconnect) {
        if (volumeToDisconnect == null) {
            return false;
        }
        String protocol = volumeToDisconnect.get(DiskTO.PROTOCOL_TYPE);
        if (protocol != null) {
            return StoragePoolType.OntapNFS.name().equals(protocol);
        }
        String path = volumeToDisconnect.get(DiskTO.PATH);
        return path != null && ownsPath(path);
    }

    /**
     * A qcow2 file on this mount has nothing to disconnect. Returning true claims the path so the
     * manager does not hand it to an adaptor that would look for a libvirt pool. Anything else
     * returns false so the scan continues.
     */
    @Override
    public boolean disconnectPhysicalDiskByPath(String localPath) {
        return ownsPath(localPath);
    }

    @Override
    public boolean deletePhysicalDisk(String uuid, KVMStoragePool pool, Storage.ImageFormat format) {
        File file = resolveVolumeFile(pool, uuid);
        if (!file.exists()) {
            return true;
        }
        if (file.isDirectory()) {
            File[] children = file.listFiles();
            if (children != null) {
                for (File child : children) {
                    if (!child.delete()) {
                        logger.debug("Failed to delete {} while removing {}", child.getAbsolutePath(), file.getAbsolutePath());
                    }
                }
            }
        }
        return file.delete();
    }

    @Override
    public KVMPhysicalDisk createDiskFromTemplate(KVMPhysicalDisk template, String name, PhysicalDiskFormat format, Storage.ProvisioningType provisioningType,
            long size, KVMStoragePool destPool, int timeout, byte[] passphrase) {
        logger.info("Creating volume {} from template {} in pool {} ({}) with size {}", name, template.getName(), destPool.getUuid(), destPool.getType(), toHumanReadableSize(size));
        Storage.ProvisioningType effective = provisioningType == null ? Storage.ProvisioningType.THIN : provisioningType;
        try (KeyFile keyFile = new KeyFile(passphrase)) {
            List<QemuObject> passphraseObjects = new ArrayList<>();
            long diskSize = template.getVirtualSize() > 0 ? template.getVirtualSize() : size;
            KVMPhysicalDisk disk = destPool.createPhysicalDisk(name, format, effective, diskSize, passphrase);
            if (template.getFormat() == PhysicalDiskFormat.TAR) {
                runOrThrow("tar -x -f " + shellQuote(template.getPath()) + " -C " + shellQuote(disk.getPath()), timeout);
            } else if (template.getFormat() == PhysicalDiskFormat.DIR) {
                runOrThrow("mkdir -p " + shellQuote(disk.getPath()), timeout);
                runOrThrow("chmod 755 " + shellQuote(disk.getPath()), timeout);
                runOrThrow("tar -x -f " + shellQuote(template.getPath()) + "/*.tar -C " + shellQuote(disk.getPath()), timeout);
            } else if (format == PhysicalDiskFormat.QCOW2 || format == PhysicalDiskFormat.RAW) {
                writeDiskFromTemplate(template, disk, format, effective, size, timeout, keyFile, passphraseObjects);
            }
            return disk;
        } catch (QemuImgException | LibvirtException | IOException e) {
            throw new CloudRuntimeException("Failed to create " + name + " due to a failed execution of qemu-img", e);
        }
    }

    private void writeDiskFromTemplate(KVMPhysicalDisk template, KVMPhysicalDisk disk, PhysicalDiskFormat format, Storage.ProvisioningType provisioningType,
            long size, int timeout, KeyFile keyFile, List<QemuObject> passphraseObjects) throws QemuImgException, LibvirtException, IOException {
        Map<String, String> options = new HashMap<>();
        options.put(QemuImg.PREALLOCATION, QemuImg.PreallocationType.getPreallocationType(provisioningType).toString());
        PhysicalDiskFormat destFormat = format;
        if (keyFile.isSet()) {
            if (format == PhysicalDiskFormat.RAW) {
                destFormat = PhysicalDiskFormat.LUKS;
            }
            passphraseObjects.add(QemuObject.prepareSecretForQemuImg(destFormat, QemuObject.EncryptFormat.LUKS, keyFile.toString(), "sec0", options));
            disk.setQemuEncryptFormat(QemuObject.EncryptFormat.LUKS);
        }
        QemuImgFile destFile = new QemuImgFile(disk.getPath(), destFormat);
        long virtualSize = Math.max(size, template.getVirtualSize());
        destFile.setSize(virtualSize);
        QemuImgFile srcFile = new QemuImgFile(template.getPath(), template.getFormat());
        QemuImg qemu = new QemuImg(timeout);
        if (format == PhysicalDiskFormat.QCOW2 && provisioningType == Storage.ProvisioningType.THIN) {
            Boolean createFullClone = AgentPropertiesFileHandler.getPropertyValue(AgentProperties.CREATE_FULL_CLONE);
            if (Boolean.TRUE.equals(createFullClone)) {
                qemu.convert(srcFile, destFile, options, passphraseObjects, null, false);
            } else {
                qemu.create(destFile, srcFile, options, passphraseObjects);
            }
        } else {
            qemu.convert(srcFile, destFile, options, passphraseObjects, null, false);
        }
    }

    @Override
    public KVMPhysicalDisk createTemplateFromDisk(KVMPhysicalDisk disk, String name, PhysicalDiskFormat format, long size, KVMStoragePool destPool) {
        return copyPhysicalDisk(disk, name, destPool, 0);
    }

    @Override
    public List<KVMPhysicalDisk> listPhysicalDisks(String storagePoolUuid, KVMStoragePool pool) {
        List<KVMPhysicalDisk> disks = new ArrayList<>();
        File dir = new File(pool.getLocalPath());
        File[] files = dir.listFiles();
        if (files == null) {
            return disks;
        }
        for (File file : files) {
            if (!file.isFile()) {
                continue;
            }
            try {
                disks.add(getPhysicalDisk(file.getName(), pool));
            } catch (CloudRuntimeException e) {
                logger.debug("Skipping {} on pool {}: {}", file.getName(), pool.getUuid(), e.getMessage());
            }
        }
        return disks;
    }

    @Override
    public KVMPhysicalDisk copyPhysicalDisk(KVMPhysicalDisk disk, String name, KVMStoragePool destPool, int timeout) {
        return copyPhysicalDisk(disk, name, destPool, timeout, null, null, null);
    }

    @Override
    public KVMPhysicalDisk copyPhysicalDisk(KVMPhysicalDisk disk, String name, KVMStoragePool destPool, int timeout, byte[] srcPassphrase, byte[] dstPassphrase,
            Storage.ProvisioningType provisioningType) {
        KVMStoragePool srcPool = disk.getPool();
        PhysicalDiskFormat sourceFormat = disk.getFormat() == null ? PhysicalDiskFormat.QCOW2 : disk.getFormat();
        KVMPhysicalDisk newDisk;
        QemuImgFile destFile;
        if (destPool.getType() == StoragePoolType.RBD) {
            newDisk = new KVMPhysicalDisk(destPool.getSourceDir() + "/" + name, name, destPool);
            newDisk.setFormat(PhysicalDiskFormat.RAW);
            newDisk.setSize(disk.getVirtualSize());
            newDisk.setVirtualSize(disk.getVirtualSize());
            destFile = new QemuImgFile(KVMPhysicalDisk.RBDStringBuilder(destPool, newDisk.getPath()), PhysicalDiskFormat.RAW);
        } else if (sourceFormat == PhysicalDiskFormat.TAR) {
            newDisk = destPool.createPhysicalDisk(name, PhysicalDiskFormat.DIR, Storage.ProvisioningType.THIN, disk.getVirtualSize(), null);
            destFile = new QemuImgFile(newDisk.getPath(), PhysicalDiskFormat.DIR);
        } else {
            PhysicalDiskFormat destFormat = destPool.getDefaultFormat() == null ? sourceFormat : destPool.getDefaultFormat();
            newDisk = destPool.createPhysicalDisk(name, destFormat, Storage.ProvisioningType.THIN, disk.getVirtualSize(), dstPassphrase);
            destFile = new QemuImgFile(newDisk.getPath(), newDisk.getFormat());
        }

        QemuImgFile srcFile = srcPool != null && srcPool.getType() == StoragePoolType.RBD
                ? new QemuImgFile(KVMPhysicalDisk.RBDStringBuilder(srcPool, disk.getPath()), sourceFormat)
                : new QemuImgFile(disk.getPath(), sourceFormat);
        try {
            QemuImg qemu = new QemuImg(timeout);
            if (sourceFormat == PhysicalDiskFormat.TAR && newDisk.getFormat() == PhysicalDiskFormat.DIR) {
                runOrThrow("tar -x -f " + shellQuote(disk.getPath()) + " -C " + shellQuote(newDisk.getPath()), timeout);
            } else if (sourceFormat == PhysicalDiskFormat.DIR) {
                runOrThrow("mkdir -p " + shellQuote(newDisk.getPath()), timeout);
                runOrThrow("cp -p -r " + shellQuote(disk.getPath()) + "/* " + shellQuote(newDisk.getPath()), timeout);
            } else if (destPool.getType() != StoragePoolType.RBD && sourceFormat == destFile.getFormat()) {
                Map<String, String> info = qemu.info(srcFile);
                if (info.get(QemuImg.BACKING_FILE) == null && disk.getPath() != null && disk.getPath().endsWith(".qcow2")) {
                    runOrThrow("cp -f " + shellQuote(disk.getPath()) + " " + shellQuote(newDisk.getPath()), timeout);
                } else {
                    qemu.convert(srcFile, destFile);
                    applyInfo(qemu, destFile, newDisk);
                }
            } else {
                qemu.convert(srcFile, destFile);
                applyInfo(qemu, destFile, newDisk);
            }
        } catch (QemuImgException | LibvirtException e) {
            throw new CloudRuntimeException("Failed to copy " + disk.getPath() + " to " + name, e);
        }
        return newDisk;
    }

    private void applyInfo(QemuImg qemu, QemuImgFile destFile, KVMPhysicalDisk newDisk) throws QemuImgException, LibvirtException {
        Map<String, String> destInfo = qemu.info(destFile);
        String virtualSize = destInfo.get(QemuImg.VIRTUAL_SIZE);
        if (virtualSize != null) {
            long size = Long.parseLong(virtualSize);
            newDisk.setVirtualSize(size);
            newDisk.setSize(size);
        }
    }

    @Override
    public boolean refresh(KVMStoragePool pool) {
        if (!(pool instanceof OntapNfsStoragePool)) {
            return false;
        }
        File mount = new File(pool.getLocalPath());
        if (!mount.exists()) {
            return false;
        }
        long capacity = mount.getTotalSpace();
        long available = mount.getUsableSpace();
        ((OntapNfsStoragePool) pool).updateCapacity(capacity, Math.max(0L, capacity - available), available);
        return true;
    }

    @Override
    public boolean createFolder(String uuid, String path) {
        return createFolder(uuid, path, null);
    }

    @Override
    public boolean createFolder(String uuid, String path, String localPath) {
        String root = localPath;
        if (root == null) {
            KVMStoragePool pool = pools.get(uuid);
            root = pool != null ? pool.getLocalPath() : mountPoint(uuid);
        }
        File folder = new File(root, path);
        return folder.isDirectory() || folder.mkdirs();
    }

    @Override
    public KVMPhysicalDisk createDiskFromTemplateBacking(KVMPhysicalDisk template, String name, PhysicalDiskFormat format, long size, KVMStoragePool destPool, int timeout, byte[] passphrase) {
        if (format != PhysicalDiskFormat.QCOW2) {
            logger.info("Skipping backing file for {} because format {} is not qcow2", name, format);
            return null;
        }
        String destPath = destPool.getLocalPathFor(name);
        Map<String, String> options = new HashMap<>();
        List<QemuObject> passphraseObjects = new ArrayList<>();
        try (KeyFile keyFile = new KeyFile(passphrase)) {
            QemuImgFile destFile = new QemuImgFile(destPath, format);
            destFile.setSize(size);
            QemuImgFile backingFile = new QemuImgFile(template.getPath(), template.getFormat());
            if (keyFile.isSet()) {
                passphraseObjects.add(QemuObject.prepareSecretForQemuImg(format, QemuObject.EncryptFormat.LUKS, keyFile.toString(), "sec0", options));
            }
            QemuImg qemu = new QemuImg(timeout);
            qemu.create(destFile, backingFile, options, passphraseObjects);
        } catch (QemuImgException | LibvirtException | IOException e) {
            throw new CloudRuntimeException("Failed to create " + destPath + " with backing file " + template.getPath(), e);
        }
        return destPool.getPhysicalDisk(name);
    }

    @Override
    public KVMPhysicalDisk createTemplateFromDirectDownloadFile(String templateFilePath, String destTemplatePath, KVMStoragePool destPool, Storage.ImageFormat format, int timeout) {
        File sourceFile = new File(templateFilePath);
        if (!sourceFile.exists()) {
            throw new CloudRuntimeException("Direct download template file " + sourceFile + " does not exist on this host");
        }
        String templateUuid = UUID.randomUUID().toString();
        if (Storage.ImageFormat.ISO.equals(format)) {
            templateUuid += ".iso";
        }
        String destinationFile = destPool.getLocalPath() + File.separator + templateUuid;
        if (!Storage.ImageFormat.ISO.equals(format) && TemplateDownloaderUtil.isTemplateExtractable(templateFilePath)) {
            String extractCommand = TemplateDownloaderUtil.getExtractCommandForDownloadedFile(templateFilePath, destinationFile);
            runOrThrow(extractCommand, timeout);
            runOrThrow("rm -f " + shellQuote(templateFilePath), timeout);
        } else {
            runOrThrow("mv " + shellQuote(templateFilePath) + " " + shellQuote(destinationFile), timeout);
        }
        return destPool.getPhysicalDisk(templateUuid);
    }

    protected void prepareMountPoint(String target) {
        File dir = new File(target);
        if (dir.isDirectory()) {
            return;
        }
        boolean created = storage != null ? storage.mkdir(target) : dir.mkdirs();
        if (!created && !dir.isDirectory()) {
            throw new CloudRuntimeException("Unable to create mount point " + target);
        }
    }

    protected void mountExport(String host, String exportPath, String target, String options) {
        if (isMounted(target)) {
            unmountExport(target);
        }
        String source = host + ":" + exportPath;
        runOrThrow("mount -t nfs -o " + options + " " + shellQuote(source) + " " + shellQuote(target), 0);
    }

    protected void unmountExport(String target) {
        if (!isMounted(target)) {
            return;
        }
        runOrThrow("umount " + shellQuote(target), 0);
    }

    protected boolean isMounted(String target) {
        return Script.runSimpleBashScriptForExitValue("mountpoint -q " + shellQuote(target)) == 0;
    }

    private String resolveMountOptions(Map<String, String> details, int port) {
        String options = DEFAULT_MOUNT_OPTIONS;
        if (details != null) {
            String requested = details.get(ApiConstants.NFS_MOUNT_OPTIONS);
            if (requested != null && !requested.trim().isEmpty()) {
                options = requested.trim();
            }
        }
        if (!MOUNT_OPTIONS.matcher(options).matches()) {
            throw new CloudRuntimeException("Invalid NFS mount options");
        }
        if (port > 0 && !options.contains("port=")) {
            options = options + ",port=" + port;
        }
        return options;
    }

    private boolean ownsPath(String localPath) {
        if (localPath == null) {
            return false;
        }
        for (OntapNfsStoragePool pool : pools.values()) {
            String root = pool.getLocalPath();
            if (root == null) {
                continue;
            }
            if (localPath.equals(root) || localPath.startsWith(root + "/") || localPath.startsWith(root + File.separator)) {
                return true;
            }
        }
        return false;
    }

    private File resolveVolumeFile(KVMStoragePool pool, String volumeUuid) {
        if (volumeUuid == null || volumeUuid.isEmpty()) {
            throw new CloudRuntimeException("Volume path is missing");
        }
        File file = new File(volumeUuid);
        if (!file.isAbsolute()) {
            file = new File(pool.getLocalPath(), volumeUuid);
        }
        String root = new File(pool.getLocalPath()).getAbsolutePath();
        String absolute = file.getAbsolutePath();
        if (!absolute.equals(root) && !absolute.startsWith(root + File.separator)) {
            throw new CloudRuntimeException("Volume path is outside pool " + pool.getUuid());
        }
        return file;
    }

    private PhysicalDiskFormat formatOf(String qemuFormat) {
        if (qemuFormat == null) {
            return PhysicalDiskFormat.QCOW2;
        }
        try {
            return PhysicalDiskFormat.valueOf(qemuFormat.toUpperCase());
        } catch (IllegalArgumentException e) {
            throw new CloudRuntimeException("Unsupported qemu format " + qemuFormat);
        }
    }

    private static String mountPoint(String uuid) {
        return MOUNT_ROOT + File.separator + uuid;
    }

    private static String shellQuote(String value) {
        if (value == null || value.indexOf('\'') >= 0 || value.indexOf('\n') >= 0) {
            throw new CloudRuntimeException("Refusing to shell-quote path: " + value);
        }
        return "'" + value + "'";
    }

    private static void requireSafeComponent(String label, String value) {
        if (value == null || value.isEmpty() || value.indexOf('\'') >= 0 || value.indexOf('\n') >= 0 || value.indexOf(' ') >= 0 || value.indexOf(';') >= 0) {
            throw new CloudRuntimeException("Invalid " + label);
        }
    }

    private static void runOrThrow(String command, int timeout) {
        String result = timeout > 0 ? Script.runSimpleBashScript(command, timeout) : Script.runSimpleBashScript(command);
        if (result != null) {
            throw new CloudRuntimeException(result);
        }
    }
}
