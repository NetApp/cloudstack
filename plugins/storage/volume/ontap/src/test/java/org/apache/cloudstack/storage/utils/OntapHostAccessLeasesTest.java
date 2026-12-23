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
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import java.util.ArrayList;
import java.util.List;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import org.mockito.junit.jupiter.MockitoSettings;
import org.mockito.quality.Strictness;

import com.cloud.storage.Volume;
import com.cloud.storage.VolumeDetailVO;
import com.cloud.storage.VolumeVO;
import com.cloud.storage.dao.VolumeDao;
import com.cloud.storage.dao.VolumeDetailsDao;

@ExtendWith(MockitoExtension.class)
@MockitoSettings(strictness = Strictness.LENIENT)
class OntapHostAccessLeasesTest {
    private static final long POOL = 5L;
    private static final long HOST = 7L;
    private static final String LEASE = "5:7";
    private static final String KEY = OntapStorageConstants.HOST_ACCESS_LEASE;

    @Mock
    private VolumeDetailsDao volumeDetailsDao;
    @Mock
    private VolumeDao volumeDao;

    private OntapHostAccessLeases leases;

    @BeforeEach
    void setUp() {
        leases = new OntapHostAccessLeases(volumeDetailsDao, volumeDao);
    }

    private VolumeDetailVO lease(long volumeId, String value) {
        return new VolumeDetailVO(volumeId, KEY, value, false);
    }

    private void givenVolume(long volumeId, Volume.State state) {
        VolumeVO volume = mock(VolumeVO.class);
        when(volume.getState()).thenReturn(state);
        when(volumeDao.findById(volumeId)).thenReturn(volume);
    }

    @Test
    void leaseValue_joinsPoolAndHost() {
        assertEquals("5:7", OntapHostAccessLeases.leaseValue(5L, 7L));
    }

    @Test
    void acquire_storesOneHiddenDetailOnTheVolume() {
        leases.acquire(10L, POOL, HOST);

        verify(volumeDetailsDao).persist(any(VolumeDetailVO.class));
    }

    @Test
    void release_removesOnlyTheMatchingLease() {
        VolumeDetailVO mine = lease(10L, LEASE);
        VolumeDetailVO other = lease(10L, "5:8");
        when(volumeDetailsDao.findDetails(10L, KEY)).thenReturn(new ArrayList<>(List.of(mine, other)));

        leases.release(10L, POOL, HOST);

        // only the lease for (5, 7) goes, the lease of the same volume for another host stays
        verify(volumeDetailsDao, org.mockito.Mockito.times(1)).remove(any(Long.class));
    }

    @Test
    void release_doesNothing_whenTheVolumeHoldsNoLease() {
        leases.release(10L, POOL, HOST);

        verify(volumeDetailsDao, never()).remove(any(Long.class));
    }

    @Test
    void hasValidLease_isTrue_whenAnotherLiveVolumeHoldsOne() {
        when(volumeDetailsDao.findDetails(KEY, LEASE, null)).thenReturn(new ArrayList<>(List.of(lease(99L, LEASE))));
        givenVolume(99L, Volume.State.Migrating);

        assertTrue(leases.hasValidLease(POOL, HOST));
        verify(volumeDetailsDao, never()).remove(any(Long.class));
    }

    @Test
    void hasValidLease_isFalse_whenNoLeaseExists() {
        assertFalse(leases.hasValidLease(POOL, HOST));
    }

    @Test
    void hasValidLease_dropsLeasesOfDestroyedExpungedAndMissingVolumes() {
        VolumeDetailVO destroyed = lease(1L, LEASE);
        VolumeDetailVO expunging = lease(2L, LEASE);
        VolumeDetailVO expunged = lease(3L, LEASE);
        VolumeDetailVO missing = lease(4L, LEASE);
        when(volumeDetailsDao.findDetails(KEY, LEASE, null))
                .thenReturn(new ArrayList<>(List.of(destroyed, expunging, expunged, missing)));
        givenVolume(1L, Volume.State.Destroy);
        givenVolume(2L, Volume.State.Expunging);
        givenVolume(3L, Volume.State.Expunged);
        when(volumeDao.findById(4L)).thenReturn(null);

        assertFalse(leases.hasValidLease(POOL, HOST));

        verify(volumeDetailsDao, org.mockito.Mockito.times(4)).remove(any(Long.class));
    }

    @Test
    void hasValidLease_keepsTheValidLeaseAndDropsTheStaleOne() {
        VolumeDetailVO live = lease(1L, LEASE);
        VolumeDetailVO stale = lease(2L, LEASE);
        when(volumeDetailsDao.findDetails(KEY, LEASE, null)).thenReturn(new ArrayList<>(List.of(live, stale)));
        givenVolume(1L, Volume.State.Ready);
        givenVolume(2L, Volume.State.Expunged);

        assertTrue(leases.hasValidLease(POOL, HOST));

        verify(volumeDetailsDao).remove(stale.getId());
    }
}
