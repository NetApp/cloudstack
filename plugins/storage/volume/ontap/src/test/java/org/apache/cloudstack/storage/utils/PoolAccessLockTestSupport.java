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

import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.mockStatic;
import static org.mockito.Mockito.when;
import static org.mockito.Mockito.withSettings;

import org.mockito.MockedStatic;

import com.cloud.utils.db.GlobalLock;

/**
 * Replaces {@link GlobalLock} in unit tests, because the real lock takes a MySQL named lock and a unit test has
 * no database. The lock mock grants every lock request, or refuses it when {@link #refuseLocks()} is called.
 * Always close it, for example in an {@code @AfterEach} method.
 */
public final class PoolAccessLockTestSupport implements AutoCloseable {
    private final MockedStatic<GlobalLock> globalLocks;
    private final GlobalLock lock;

    private PoolAccessLockTestSupport(MockedStatic<GlobalLock> globalLocks, GlobalLock lock) {
        this.globalLocks = globalLocks;
        this.lock = lock;
    }

    public static PoolAccessLockTestSupport open() {
        MockedStatic<GlobalLock> globalLocks = mockStatic(GlobalLock.class, withSettings().lenient());
        GlobalLock lock = mock(GlobalLock.class, withSettings().lenient());
        when(lock.lock(anyInt())).thenReturn(true);
        globalLocks.when(() -> GlobalLock.getInternLock(anyString())).thenReturn(lock);
        return new PoolAccessLockTestSupport(globalLocks, lock);
    }

    /** The lock mock, to verify {@code lock}, {@code unlock} and {@code releaseRef}. */
    public GlobalLock lock() {
        return lock;
    }

    /** Makes every following lock request time out. */
    public void refuseLocks() {
        when(lock.lock(anyInt())).thenReturn(false);
    }

    /** The static mock of {@link GlobalLock}, to verify which lock names were requested. */
    public MockedStatic<GlobalLock> statics() {
        return globalLocks;
    }

    @Override
    public void close() {
        globalLocks.close();
    }
}
