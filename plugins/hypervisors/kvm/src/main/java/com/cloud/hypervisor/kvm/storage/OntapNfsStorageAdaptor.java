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

import java.util.Map;

import com.cloud.storage.Storage.StoragePoolType;
import com.cloud.storage.StorageLayer;

/**
 * Serves {@link StoragePoolType#OntapNFS} pools by reusing {@link LibvirtStorageAdaptor}.
 *
 * <p>This must stay in the {@code com.cloud.hypervisor.kvm.storage} package: {@link KVMStoragePoolManager}
 * discovers adaptors by a Reflections scan of that package alone, and an unregistered type silently
 * falls back to {@link LibvirtStorageAdaptor} rather than failing at startup.</p>
 *
 * <p>The mount, qcow2 create, copy, and template paths stay on the parent. Those helpers are private and
 * accept only {@link StoragePoolType#NetworkFilesystem}, so pool creation forwards that type.
 * {@code super} then reads the libvirt pool back and the returned object is {@code NetworkFilesystem},
 * because libvirt records only {@code NETFS}. Do not call {@code setType(OntapNFS)} on that object:
 * {@link LibvirtStoragePool#getPhysicalDisk} falls back to the mount directory only for
 * {@code NetworkFilesystem} and {@code Filesystem}.</p>
 */
public class OntapNfsStorageAdaptor extends LibvirtStorageAdaptor {

    public OntapNfsStorageAdaptor(StorageLayer storage) {
        super(storage);
    }

    @Override
    public StoragePoolType getStoragePoolType() {
        return StoragePoolType.OntapNFS;
    }

    @Override
    public KVMStoragePool createStoragePool(String name, String host, int port, String path, String userInfo,
                                            StoragePoolType type, Map<String, String> details, boolean isPrimaryStorage) {
        return super.createStoragePool(name, host, port, path, userInfo, StoragePoolType.NetworkFilesystem, details, isPrimaryStorage);
    }
}
