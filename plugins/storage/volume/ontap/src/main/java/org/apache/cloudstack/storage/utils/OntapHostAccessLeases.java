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

import java.util.List;

import org.apache.logging.log4j.LogManager;
import org.apache.logging.log4j.Logger;

import com.cloud.storage.Volume;
import com.cloud.storage.VolumeDetailVO;
import com.cloud.storage.VolumeVO;
import com.cloud.storage.dao.VolumeDao;
import com.cloud.storage.dao.VolumeDetailsDao;

/**
 * Tracks which volumes need a host in an ONTAP NFS pool's export policy during a migration (CSTACKEX-401).
 *
 * A host outside the pool's cluster is added to the export policy for a migration. Several volumes can
 * copy through the same host at once, so each volume records a lease as a volume detail with the value
 * poolId:hostId. The export rule is removed only when no valid lease is left. A lease is valid while
 * its volume is not Destroy, Destroying, Expunging or Expunged. Stale leases are deleted when found.
 *
 * These methods do not lock. Callers must hold OntapStorageUtils.runWithPoolAccessLock for the pool.
 */
public class OntapHostAccessLeases {
    private static final Logger logger = LogManager.getLogger(OntapHostAccessLeases.class);

    private final VolumeDetailsDao volumeDetailsDao;
    private final VolumeDao volumeDao;

    public OntapHostAccessLeases(VolumeDetailsDao volumeDetailsDao, VolumeDao volumeDao) {
        this.volumeDetailsDao = volumeDetailsDao;
        this.volumeDao = volumeDao;
    }

    public static String leaseValue(long poolId, long hostId) {
        return poolId + ":" + hostId;
    }

    /** Records a lease for the volume. */
    public void acquire(long volumeId, long poolId, long hostId) {
        String value = leaseValue(poolId, hostId);
        volumeDetailsDao.persist(new VolumeDetailVO(volumeId, OntapStorageConstants.HOST_ACCESS_LEASE, value, false));
        logger.debug("Lease [{}] acquired by volume [{}]", value, volumeId);
    }

    /** Removes the volume's leases for this pool and host. */
    public void release(long volumeId, long poolId, long hostId) {
        String value = leaseValue(poolId, hostId);
        List<VolumeDetailVO> own = volumeDetailsDao.findDetails(volumeId, OntapStorageConstants.HOST_ACCESS_LEASE);
        if (own == null) {
            return;
        }
        for (VolumeDetailVO lease : own) {
            if (value.equals(lease.getValue())) {
                volumeDetailsDao.remove(lease.getId());
                logger.debug("Lease [{}] released by volume [{}]", value, volumeId);
            }
        }
    }

    /** True when a valid lease exists for this pool and host. Stale leases found on the way are deleted. */
    public boolean hasValidLease(long poolId, long hostId) {
        String value = leaseValue(poolId, hostId);
        List<VolumeDetailVO> leases = volumeDetailsDao.findDetails(OntapStorageConstants.HOST_ACCESS_LEASE, value, null);
        if (leases == null) {
            return false;
        }
        boolean valid = false;
        for (VolumeDetailVO lease : leases) {
            if (isLeaseValid(lease)) {
                valid = true;
            } else {
                logger.info("Removing stale lease [{}] of volume [{}]", value, lease.getResourceId());
                volumeDetailsDao.remove(lease.getId());
            }
        }
        return valid;
    }

    private boolean isLeaseValid(VolumeDetailVO lease) {
        VolumeVO volume = volumeDao.findById(lease.getResourceId());
        if (volume == null) {
            return false;
        }
        Volume.State state = volume.getState();
        return state != Volume.State.Destroy && state != Volume.State.Destroying
                && state != Volume.State.Expunging && state != Volume.State.Expunged;
    }
}
