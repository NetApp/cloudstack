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

"""Snapshot retry helpers for ONTAP Marvin tests.

ONTAP can refuse a snapshot create or delete for a while after a file restore
(a revert), and CloudStack can reject a call while another snapshot task is
running. These helpers retry only those refusals; any other error is raised
at once.
"""

import logging
import threading
import time

logger = logging.getLogger("snapshot_helper")


def run_concurrent(*callables):
    """Start all callables at the same moment; return [(result, exception)]."""
    results = [(None, None)] * len(callables)
    barrier = threading.Barrier(len(callables))

    def worker(index, fn):
        try:
            barrier.wait(timeout=60)
            results[index] = (fn(), None)
        except Exception as exc:
            results[index] = (None, exc)

    threads = [threading.Thread(target=worker, args=(i, fn))
               for i, fn in enumerate(callables)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def is_rejected(exc):
    """True when CloudStack or ONTAP refused the call because another one was in progress."""
    text = str(exc).lower()
    return any(token in text for token in (
        "internal error",
        "failed to create snapshot",
        "failed to create instance snapshot",
        "failed to revert",
        "another operation",
        "other active",
        "try again later",
        "try again after",
        "clones backed by snapshots",
        "in progress",
        "busy",
    ))


def is_delete_rejected(exc):
    """True when a snapshot delete failed in a way that clears on its own.

    ONTAP refuses to delete a snapshot that is still locked after a file
    restore, but the API only returns the generic "Failed to delete ..."
    text, so those are matched too.
    """
    text = str(exc).lower()
    return any(token in text for token in (
        "has not expired or is locked",
        "failed to delete instance snapshot",
        "failed to delete snapshot",
        "other active",
    ))


def delete_with_lock_retry(delete_fn, attempts=10, pause=20):
    """Run a snapshot delete, retrying while ONTAP still holds the snapshot.

    Any other error is raised at once.
    """
    for attempt in range(1, attempts + 1):
        try:
            return delete_fn()
        except Exception as exc:
            if attempt == attempts or not is_delete_rejected(exc):
                raise
            logger.warning("snapshot delete rejected, retry %d/%d: %s",
                           attempt, attempts, exc)
            time.sleep(pause)


def create_with_retry(create_fn, attempts=6, pause=20):
    """Run a snapshot create, retrying while CloudStack or ONTAP rejects it.

    Any other error is raised at once.
    """
    for attempt in range(1, attempts + 1):
        try:
            return create_fn()
        except Exception as exc:
            if attempt == attempts or not is_rejected(exc):
                raise
            logger.warning("snapshot create rejected, retry %d/%d: %s",
                           attempt, attempts, exc)
            time.sleep(pause)


def run_concurrent_with_retry(*callables, attempts=6, pause=20):
    """Like run_concurrent, but re-runs only the calls that were rejected.

    A call that succeeded is kept and not repeated. Returns the same
    [(result, exception)] list as run_concurrent.
    """
    results = [(None, None)] * len(callables)
    pending = list(range(len(callables)))
    for attempt in range(1, attempts + 1):
        batch = run_concurrent(*(callables[i] for i in pending))
        still_pending = []
        for i, (result, exc) in zip(pending, batch):
            results[i] = (result, exc)
            if exc is not None and is_rejected(exc) and attempt < attempts:
                still_pending.append(i)
        pending = still_pending
        if not pending:
            break
        logger.warning("concurrent call rejected, retry %d/%d", attempt, attempts)
        time.sleep(pause)
    return results


def snapshot_and_revert_with_retry(snapshot_fn, revert_fn, attempts=15, pause=20):
    """Run a snapshot and a revert together.

    A call that is rejected is retried on its own. A call that already
    succeeded is not repeated. Returns the snapshot from snapshot_fn.
    """
    snap = None
    reverted = False
    last_errors = []
    for attempt in range(1, attempts + 1):
        jobs = []
        if snap is None:
            jobs.append(("snapshot", snapshot_fn))
        if not reverted:
            jobs.append(("revert", revert_fn))
        results = run_concurrent(*(fn for _, fn in jobs))
        last_errors = []
        retryable = True
        for (kind, _), (result, exc) in zip(jobs, results):
            if exc is None:
                if kind == "snapshot":
                    snap = result
                else:
                    reverted = True
                continue
            last_errors.append("%s: %s" % (kind, exc))
            if not is_rejected(exc):
                retryable = False
        if snap is not None and reverted:
            return snap
        if not retryable or attempt == attempts:
            break
        logger.warning("snapshot/revert rejected, retry %d/%d: %s",
                       attempt, attempts, last_errors)
        time.sleep(pause)
    raise AssertionError(
        "Snapshot-while-revert failed after %d attempt(s): %s"
        % (attempt, last_errors))
