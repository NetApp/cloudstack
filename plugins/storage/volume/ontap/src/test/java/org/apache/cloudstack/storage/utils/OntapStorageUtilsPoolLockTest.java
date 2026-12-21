/*
 * Licensed to the Apache Software Foundation (ASF) under one
 * or more contributor license agreements.  See the NOTICE file
 * distributed with this work for additional information
 * regarding copyright ownership.  The ASF licenses this file
 * to you under the Apache License, Version 2.0 (the
 * "License"); you may not use this file except in compliance
 * with the License.  You may obtain a copy of the License at
 *
 *   http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing,
 * software distributed under the License is distributed on an
 * "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
 * KIND, either express or implied.  See the License for the
 * specific language governing permissions and limitations
 * under the License.
 */
package org.apache.cloudstack.storage.utils;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;

import java.util.concurrent.atomic.AtomicBoolean;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

import com.cloud.utils.db.GlobalLock;
import com.cloud.utils.exception.CloudRuntimeException;

class OntapStorageUtilsPoolLockTest {

    private PoolAccessLockTestSupport poolLock;

    @BeforeEach
    void setUp() {
        poolLock = PoolAccessLockTestSupport.open();
    }

    @AfterEach
    void tearDown() {
        poolLock.close();
    }

    @Test
    void runsTheBodyUnderThePerPoolLockAndReleasesIt() {
        AtomicBoolean ran = new AtomicBoolean(false);

        OntapStorageUtils.runWithPoolAccessLock(5L, () -> ran.set(true));

        assertTrue(ran.get());
        poolLock.statics().verify(() -> GlobalLock.getInternLock("ontap.pool.access.5"));
        verify(poolLock.lock()).lock(OntapStorageConstants.POOL_ACCESS_LOCK_TIMEOUT_SECONDS);
        verify(poolLock.lock()).unlock();
        verify(poolLock.lock()).releaseRef();
    }

    @Test
    void releasesTheLock_whenTheBodyThrows() {
        assertThrows(IllegalStateException.class, () -> OntapStorageUtils.runWithPoolAccessLock(5L, () -> {
            throw new IllegalStateException("boom");
        }));

        verify(poolLock.lock()).unlock();
        verify(poolLock.lock()).releaseRef();
    }

    @Test
    void throwsAndSkipsTheBody_whenTheWaitTimesOut() {
        poolLock.refuseLocks();
        AtomicBoolean ran = new AtomicBoolean(false);

        CloudRuntimeException ex = assertThrows(CloudRuntimeException.class,
                () -> OntapStorageUtils.runWithPoolAccessLock(5L, () -> ran.set(true)));

        assertTrue(ex.getMessage().contains("storage pool 5"), ex.getMessage());
        assertEquals(false, ran.get());
        verify(poolLock.lock(), never()).unlock();
        verify(poolLock.lock()).releaseRef();
    }

    @Test
    void differentPoolsUseDifferentLockNames() {
        OntapStorageUtils.runWithPoolAccessLock(1L, () -> { });
        OntapStorageUtils.runWithPoolAccessLock(2L, () -> { });

        poolLock.statics().verify(() -> GlobalLock.getInternLock("ontap.pool.access.1"));
        poolLock.statics().verify(() -> GlobalLock.getInternLock("ontap.pool.access.2"));
    }
}
