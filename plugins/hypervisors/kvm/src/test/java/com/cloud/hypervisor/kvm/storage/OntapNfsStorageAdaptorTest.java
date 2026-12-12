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
import static org.junit.Assert.assertTrue;

import java.lang.reflect.Modifier;
import java.util.Set;

import org.junit.Test;
import org.reflections.Reflections;

import com.cloud.storage.Storage.StoragePoolType;
import com.cloud.storage.StorageLayer;

public class OntapNfsStorageAdaptorTest {

    @Test
    public void getStoragePoolTypeReturnsOntapNfs() {
        assertEquals(StoragePoolType.OntapNFS, new OntapNfsStorageAdaptor(null).getStoragePoolType());
    }

    /**
     * KVMStoragePoolManager discovers adaptors by a Reflections scan of its own package and keys each
     * one on getStoragePoolType(). A StorageLayer constructor is required so the scan can pass the
     * same layer the parent uses. The manager itself is not constructed here because doing so also
     * instantiates MultipathSCSIAdapterBase, which requires agent scripts resolvable from the working
     * directory.
     */
    @Test
    public void adaptorSatisfiesThePoolManagerDiscoveryContract() throws ReflectiveOperationException {
        String scannedPackage = KVMStoragePoolManager.class.getPackage().getName();
        Set<Class<? extends StorageAdaptor>> discovered =
                new Reflections(scannedPackage).getSubTypesOf(StorageAdaptor.class);

        assertTrue("OntapNfsStorageAdaptor must live in " + scannedPackage + " to be discovered",
                discovered.contains(OntapNfsStorageAdaptor.class));
        assertFalse("An abstract adaptor is skipped by the scan",
                Modifier.isAbstract(OntapNfsStorageAdaptor.class.getModifiers()));
        assertTrue("Template and snapshot operations stay on LibvirtStorageAdaptor",
                LibvirtStorageAdaptor.class.isAssignableFrom(OntapNfsStorageAdaptor.class));

        StorageAdaptor adaptor = OntapNfsStorageAdaptor.class.getDeclaredConstructor(StorageLayer.class)
                .newInstance(new Object[] {null});
        assertEquals(StoragePoolType.OntapNFS, adaptor.getStoragePoolType());
    }
}
