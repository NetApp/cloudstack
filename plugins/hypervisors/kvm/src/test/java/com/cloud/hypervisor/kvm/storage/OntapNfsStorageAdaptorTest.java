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

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertSame;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;

import java.lang.reflect.Modifier;
import java.util.HashMap;
import java.util.Map;
import java.util.Set;

import org.apache.cloudstack.api.ApiConstants;
import org.apache.cloudstack.utils.qemu.QemuImg.PhysicalDiskFormat;
import org.junit.Test;
import org.reflections.Reflections;

import com.cloud.agent.api.to.DiskTO;
import com.cloud.storage.Storage.StoragePoolType;
import com.cloud.utils.exception.CloudRuntimeException;

public class OntapNfsStorageAdaptorTest {

    @Test
    public void getStoragePoolTypeReturnsOntapNfs() {
        assertEquals(StoragePoolType.OntapNFS, new OntapNfsStorageAdaptor().getStoragePoolType());
    }

    /**
     * KVMStoragePoolManager discovers adaptors by a Reflections scan of its own package and keys each
     * concrete adaptor on getStoragePoolType(). A type with no adaptor falls back to LibvirtStorageAdaptor.
     * The manager itself is not constructed here because that also instantiates MultipathSCSIAdapterBase,
     * which needs agent scripts resolvable from the working directory.
     */
    @Test
    public void adaptorSatisfiesThePoolManagerDiscoveryContract() throws ReflectiveOperationException {
        String scannedPackage = KVMStoragePoolManager.class.getPackage().getName();
        Set<Class<? extends StorageAdaptor>> discovered = new Reflections(scannedPackage).getSubTypesOf(StorageAdaptor.class);

        assertTrue("OntapNfsStorageAdaptor must live in " + scannedPackage + " to be discovered",
                discovered.contains(OntapNfsStorageAdaptor.class));
        assertFalse(Modifier.isAbstract(OntapNfsStorageAdaptor.class.getModifiers()));

        StorageAdaptor adaptor = OntapNfsStorageAdaptor.class.getDeclaredConstructor().newInstance();
        assertEquals(StoragePoolType.OntapNFS, adaptor.getStoragePoolType());
    }

    @Test
    public void createdPoolStaysOntapNfsAndRemembersTheMount() {
        OntapNfsStorageAdaptor adaptor = new SkippingMount();

        KVMStoragePool pool = adaptor.createStoragePool("aaaa-bbbb", "10.1.1.5", 2049, "/OntapNfsPool1", null,
                StoragePoolType.OntapNFS, null, true);

        assertEquals(StoragePoolType.OntapNFS, pool.getType());
        assertEquals(PhysicalDiskFormat.QCOW2, pool.getDefaultFormat());
        assertEquals("/mnt/aaaa-bbbb", pool.getLocalPath());
        assertEquals("10.1.1.5", pool.getSourceHost());
        assertEquals("/OntapNfsPool1", pool.getSourceDir());
        assertEquals(2049, pool.getSourcePort());
        assertEquals("vers=3,port=2049", pool.getDetails().get(ApiConstants.NFS_MOUNT_OPTIONS));
        assertTrue(pool.isPoolSupportHA());
        assertTrue(pool.supportsConfigDriveIso());
        assertFalse(pool.isExternalSnapshot());
        assertSame(pool, adaptor.getStoragePool("aaaa-bbbb"));
        assertSame(pool, adaptor.createStoragePool("aaaa-bbbb", "10.1.1.5", 2049, "/OntapNfsPool1", null,
                StoragePoolType.OntapNFS, null, true));
    }

    @Test
    public void requestedMountOptionsAreKept() {
        OntapNfsStorageAdaptor adaptor = new SkippingMount();
        Map<String, String> details = new HashMap<>();
        details.put(ApiConstants.NFS_MOUNT_OPTIONS, "vers=3,proto=tcp");

        KVMStoragePool pool = adaptor.createStoragePool("pool-1", "10.1.1.5", 2049, "/export", null,
                StoragePoolType.OntapNFS, details, true);

        assertEquals("vers=3,proto=tcp,port=2049", pool.getDetails().get(ApiConstants.NFS_MOUNT_OPTIONS));
    }

    @Test
    public void unsafeMountOptionsAreRejected() {
        OntapNfsStorageAdaptor adaptor = new OntapNfsStorageAdaptor();
        Map<String, String> details = new HashMap<>();
        details.put(ApiConstants.NFS_MOUNT_OPTIONS, "vers=3;id");

        assertThrows(CloudRuntimeException.class, () -> adaptor.createStoragePool("pool-1", "10.1.1.5", 2049, "/export", null,
                StoragePoolType.OntapNFS, details, true));
        assertNull(adaptor.getStoragePool("pool-1"));
    }

    @Test
    public void disconnectClaimsOnlyThisMount() {
        OntapNfsStorageAdaptor adaptor = new SkippingMount();
        adaptor.createStoragePool("aaaa-bbbb", "10.1.1.5", 2049, "/OntapNfsPool1", null, StoragePoolType.OntapNFS, null, true);

        assertFalse(adaptor.disconnectPhysicalDiskByPath("/dev/disk/by-id/wwn-0x600a0980"));
        assertFalse(adaptor.disconnectPhysicalDiskByPath("/mnt/other-pool/volume"));
        assertTrue(adaptor.disconnectPhysicalDiskByPath("/mnt/aaaa-bbbb/volume-uuid"));

        Map<String, String> ours = new HashMap<>();
        ours.put(DiskTO.PROTOCOL_TYPE, StoragePoolType.OntapNFS.name());
        assertTrue(adaptor.disconnectPhysicalDisk(ours));

        Map<String, String> iscsi = new HashMap<>();
        iscsi.put(DiskTO.PROTOCOL_TYPE, StoragePoolType.OntapiSCSI.name());
        assertFalse(adaptor.disconnectPhysicalDisk(iscsi));
    }

    @Test
    public void deleteRemovesThePool() {
        OntapNfsStorageAdaptor adaptor = new SkippingMount();
        adaptor.createStoragePool("aaaa-bbbb", "10.1.1.5", 2049, "/OntapNfsPool1", null, StoragePoolType.OntapNFS, null, true);

        assertTrue(adaptor.deleteStoragePool("aaaa-bbbb"));
        assertNull(adaptor.getStoragePool("aaaa-bbbb"));
        assertFalse(adaptor.deleteStoragePool("aaaa-bbbb"));
        assertFalse(adaptor.disconnectPhysicalDiskByPath("/mnt/aaaa-bbbb/volume-uuid"));
    }

    /**
     * Skips mkdir and mount so the test does not need a real NFS export or write access to /mnt.
     */
    private static class SkippingMount extends OntapNfsStorageAdaptor {
        @Override
        protected void prepareMountPoint(String target) {
        }

        @Override
        protected void mountExport(String host, String exportPath, String target, String options) {
        }

        @Override
        protected void unmountExport(String target) {
        }
    }
}
