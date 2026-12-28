"""In-process embedding-matrix cache for exact nearest-neighbour search (DL-1 follow-up).

Deep Lake's TQL ``ORDER BY cosine_similarity`` is an exact sequential scan (its Clustered /
Exact indexes are not used by that query form as of 4.4.4), costing roughly 20 us per
1536-d row. Holding a dataset's embeddings as one float32 matrix turns a search into a
single matrix-vector product plus a partial sort.

Consistency: every write path in DeepLakeService calls ``bump()``, which advances a
per-dataset epoch. An entry built at an older epoch (or with a different row count than the
live dataset) is never served - the caller rebuilds. Single-replica assumption: a second
writer process would not bump this process's epoch (the row-count check is the only guard).

Memory is bounded by ``max_bytes`` with LRU eviction; a dataset larger than the whole budget
is not cached and the caller falls back to the TQL scan. ``max_bytes <= 0`` disables it.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, Optional

import numpy as np

try:  # optional: pins BLAS to one thread, see _single_thread_blas
    from threadpoolctl import threadpool_limits
except ImportError:  # pragma: no cover
    threadpool_limits = None

_BLAS_LOCK = threading.Lock()


@contextlib.contextmanager
def _single_thread_blas():
    """Run a small BLAS call on one thread.

    Measured in the cluster pod (8 visible CPUs, shared node): a 2,927 x 1,536 float32
    matrix-vector product took ~20 ms on OpenBLAS's default 8 threads and 1.6 ms on one,
    because spinning up the thread pool costs more than the work. ``threadpool_limits``
    is process-global, so the lock stops two searches interleaving enter/exit and leaving
    the limit stuck at 1.
    """
    if threadpool_limits is None:
        yield
        return
    with _BLAS_LOCK:
        with threadpool_limits(limits=1, user_api="blas"):
            yield


@dataclass
class MatrixEntry:
    epoch: int
    matrix: np.ndarray   # (n, d) float32, row i == dataset row i
    norms: np.ndarray    # (n,) float32 L2 norm per row

    @property
    def nbytes(self) -> int:
        return int(self.matrix.nbytes + self.norms.nbytes)

    def top_k(self, query: np.ndarray, metric: str, k: int) -> np.ndarray:
        """Row indices of the k best matches, best first."""
        n = self.matrix.shape[0]
        k = min(k, n)
        if k <= 0:
            return np.empty(0, dtype=np.int64)
        q = np.asarray(query, dtype=np.float32)
        with _single_thread_blas():
            dots = self.matrix @ q
        if metric.lower() == "cosine":
            denom = self.norms * np.float32(np.linalg.norm(q))
            with np.errstate(divide="ignore", invalid="ignore"):
                ranking = np.where(denom > 0, dots / denom, 0.0)  # higher is better
            ranking = -ranking
        else:
            # squared L2 = |m|^2 - 2 m.q + |q|^2 ; the constant |q|^2 does not change order
            ranking = self.norms ** 2 - 2.0 * dots                 # lower is better
        if k < n:
            part = np.argpartition(ranking, k - 1)[:k]
        else:
            part = np.arange(n)
        return part[np.argsort(ranking[part], kind="stable")]


class VectorMatrixCache:
    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self._entries: "OrderedDict[str, MatrixEntry]" = OrderedDict()
        self._epochs: Dict[str, int] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    @property
    def enabled(self) -> bool:
        return self.max_bytes > 0

    @property
    def used_bytes(self) -> int:
        return sum(e.nbytes for e in self._entries.values())

    def epoch(self, key: str) -> int:
        return self._epochs.get(key, 0)

    def bump(self, key: str) -> None:
        """Record that ``key`` was (or may have been) written; drops its cached matrix."""
        self._epochs[key] = self.epoch(key) + 1
        self._entries.pop(key, None)

    def drop(self, key: str) -> None:
        self.bump(key)
        self._epochs.pop(key, None)
        self._locks.pop(key, None)

    async def get(
        self,
        key: str,
        expected_rows: int,
        loader: Callable[[], Awaitable[np.ndarray]],
    ) -> Optional[MatrixEntry]:
        """Return a fresh entry, building it with ``loader`` when missing or stale.

        Returns None when the cache is disabled or the dataset would not fit the budget.
        """
        if not self.enabled:
            return None
        entry = self._entries.get(key)
        if entry and entry.epoch == self.epoch(key) and entry.matrix.shape[0] == expected_rows:
            self._entries.move_to_end(key)
            return entry

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            entry = self._entries.get(key)
            if entry and entry.epoch == self.epoch(key) and entry.matrix.shape[0] == expected_rows:
                self._entries.move_to_end(key)
                return entry
            self._entries.pop(key, None)

            epoch_at_start = self.epoch(key)
            matrix = np.ascontiguousarray(await loader(), dtype=np.float32)
            if matrix.ndim != 2 or matrix.shape[0] != expected_rows:
                return None  # dataset changed under us; let the caller use the TQL path
            norms = np.linalg.norm(matrix, axis=1).astype(np.float32)
            entry = MatrixEntry(epoch=epoch_at_start, matrix=matrix, norms=norms)
            if entry.nbytes > self.max_bytes:
                return None
            while self._entries and self.used_bytes + entry.nbytes > self.max_bytes:
                self._entries.popitem(last=False)
            self._entries[key] = entry
            # A write that landed while we were reading makes this entry stale; the next
            # call sees the epoch mismatch and rebuilds, but this caller may still use it.
            return entry
