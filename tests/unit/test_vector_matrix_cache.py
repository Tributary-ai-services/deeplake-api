"""Tests for the embedding-matrix cache and its integration with search (DL-1 follow-up)."""

import numpy as np
import pytest

from app.models.schemas import DatasetCreate, SearchOptions, VectorCreate
from app.services.deeplake_service import DeepLakeService
from app.services.vector_matrix_cache import MatrixEntry, VectorMatrixCache


def _entry(m):
    m = np.asarray(m, dtype=np.float32)
    return MatrixEntry(epoch=0, matrix=m, norms=np.linalg.norm(m, axis=1).astype(np.float32))


class TestMatrixEntryTopK:
    def test_cosine_matches_bruteforce(self):
        rng = np.random.default_rng(0)
        m = rng.normal(size=(500, 32)).astype(np.float32)
        q = rng.normal(size=32).astype(np.float32)
        expected = np.argsort(-(m @ q) / (np.linalg.norm(m, axis=1) * np.linalg.norm(q)))[:10]
        assert list(_entry(m).top_k(q, "cosine", 10)) == list(expected)

    def test_l2_matches_bruteforce(self):
        rng = np.random.default_rng(1)
        m = rng.normal(size=(500, 32)).astype(np.float32)
        q = rng.normal(size=32).astype(np.float32)
        expected = np.argsort(np.linalg.norm(m - q, axis=1))[:10]
        assert list(_entry(m).top_k(q, "euclidean", 10)) == list(expected)

    def test_zero_vectors_do_not_crash_or_win(self):
        m = np.array([[0, 0], [1, 0], [0, 1]], dtype=np.float32)
        assert _entry(m).top_k(np.array([1, 0], dtype=np.float32), "cosine", 3)[0] == 1

    def test_k_larger_than_rows_and_empty(self):
        m = np.eye(3, dtype=np.float32)
        assert len(_entry(m).top_k(m[0], "cosine", 50)) == 3
        assert len(_entry(np.zeros((0, 3))).top_k(m[0], "cosine", 5)) == 0


@pytest.mark.asyncio
class TestVectorMatrixCache:
    async def _load(self, calls, rows=4):
        async def loader():
            calls.append(1)
            return np.ones((rows, 3), dtype=np.float32)
        return loader

    async def test_reuses_until_bumped(self):
        cache, calls = VectorMatrixCache(10_000_000), []
        loader = await self._load(calls)
        await cache.get("k", 4, loader)
        await cache.get("k", 4, loader)
        assert len(calls) == 1
        cache.bump("k")
        await cache.get("k", 4, loader)
        assert len(calls) == 2

    async def test_row_count_change_forces_rebuild(self):
        cache, calls = VectorMatrixCache(10_000_000), []
        await cache.get("k", 4, await self._load(calls, 4))
        entry = await cache.get("k", 5, await self._load(calls, 5))
        assert entry.matrix.shape[0] == 5 and len(calls) == 2

    async def test_disabled_and_oversize_return_none(self):
        assert await VectorMatrixCache(0).get("k", 4, await self._load([])) is None
        assert await VectorMatrixCache(8).get("k", 4, await self._load([])) is None

    async def test_loader_returning_wrong_row_count_is_not_cached(self):
        cache = VectorMatrixCache(10_000_000)
        assert await cache.get("k", 9, await self._load([], 4)) is None
        assert cache.used_bytes == 0

    async def test_lru_eviction_respects_budget(self):
        one = 4 * 3 * 4 + 4 * 4  # matrix + norms bytes
        cache, calls = VectorMatrixCache(one * 2), []
        loader = await self._load(calls)
        for k in ("a", "b", "c"):
            await cache.get(k, 4, loader)
        assert cache.used_bytes <= one * 2
        assert "a" not in cache._entries and "c" in cache._entries

    async def test_write_during_build_leaves_entry_stale(self):
        cache = VectorMatrixCache(10_000_000)

        async def loader():
            cache.bump("k")  # a write lands while we read
            return np.ones((4, 3), dtype=np.float32)

        await cache.get("k", 4, loader)
        calls = []
        await cache.get("k", 4, await self._load(calls))
        assert len(calls) == 1  # stale entry was rebuilt, not served


def _vec(base, i, values):
    return VectorCreate(**{**base, "id": f"v{i}", "chunk_id": f"c{i}",
                           "values": [float(x) for x in values]})


@pytest.mark.asyncio
class TestSearchUsesMatrixCache:
    async def _seed(self, svc, data, n=80, metric="cosine"):
        ds = await svc.create_dataset(DatasetCreate(**{**data, "metric_type": metric}), "default")
        rng = np.random.default_rng(3)
        rows = rng.normal(size=(n, 128)).astype(np.float32)
        base = {"document_id": "d", "content": "x", "metadata": {}, "content_type": "text/plain",
                "language": "en", "chunk_index": 0, "chunk_count": 1, "model": "m"}
        await svc.insert_vectors(dataset_id=ds.id, vectors=[_vec(base, i, r) for i, r in enumerate(rows)],
                                 tenant_id="default")
        return ds, rows, base

    async def _top(self, svc, ds, q, k=5, **kw):
        res = await svc.search_vectors(dataset_id=ds.id, query_vector=[float(x) for x in q],
                                       options=SearchOptions(top_k=k, **kw), tenant_id="default")
        return [r.vector.id for r in res.results]

    @pytest.mark.parametrize("metric", ["cosine", "euclidean"])
    async def test_cached_results_equal_tql_results(self, deeplake_service: DeepLakeService,
                                                    test_dataset_data, metric):
        ds, rows, _ = await self._seed(deeplake_service, test_dataset_data, metric=metric)
        q = rows[7] + 0.05
        cached = await self._top(deeplake_service, ds, q)
        assert deeplake_service.matrix_cache.used_bytes > 0, "cache path was not taken"
        deeplake_service.matrix_cache.max_bytes = 0  # force the TQL fallback
        tql = await self._top(deeplake_service, ds, q)
        assert cached == tql and cached[0] == "v7"

    async def test_insert_is_visible_to_next_search(self, deeplake_service: DeepLakeService,
                                                    test_dataset_data):
        ds, rows, base = await self._seed(deeplake_service, test_dataset_data)
        q = np.random.default_rng(9).normal(size=128).astype(np.float32)
        await self._top(deeplake_service, ds, q)  # warm the cache
        await deeplake_service.insert_vectors(dataset_id=ds.id, vectors=[_vec(base, 999, q)],
                                              tenant_id="default")
        assert (await self._top(deeplake_service, ds, q))[0] == "v999"

    async def test_delete_dataset_drops_cache(self, deeplake_service: DeepLakeService,
                                              test_dataset_data):
        ds, rows, _ = await self._seed(deeplake_service, test_dataset_data)
        await self._top(deeplake_service, ds, rows[0])
        assert deeplake_service.matrix_cache.used_bytes > 0
        await deeplake_service.delete_dataset(ds.id, "default")
        assert deeplake_service.matrix_cache.used_bytes == 0

    async def test_filters_still_apply_with_cache(self, deeplake_service: DeepLakeService,
                                                  test_dataset_data):
        ds, rows, _ = await self._seed(deeplake_service, test_dataset_data)
        ids = await self._top(deeplake_service, ds, rows[3], k=5, min_score=0.999)
        assert ids == ["v3"]


@pytest.mark.asyncio
class TestBatchedRowFetch:
    async def test_rows_come_back_in_requested_order_with_all_fields(
        self, deeplake_service: DeepLakeService, test_dataset_data
    ):
        t = TestSearchUsesMatrixCache()
        ds, rows, _ = await t._seed(deeplake_service, test_dataset_data, n=20)
        handle = deeplake_service.datasets[deeplake_service._get_dataset_key(ds.id, "default")]
        matrix = np.asarray(handle["embedding"][:], dtype=np.float32)
        order = [17, 3, 11, 0]  # deliberately not sorted
        got = DeepLakeService._fetch_rows(handle, matrix, order)
        assert [r["id"] for r in got] == [f"v{i}" for i in order]
        assert {"content", "metadata", "document_id", "created_at", "embedding"} <= set(got[0])
        assert np.allclose(got[1]["embedding"], rows[3])


class TestSearchResponseCacheShape:
    """Repeating an identical search used to 500: the handler cached a list and validated it as one object."""

    def _response(self):
        from app.models.schemas import SearchResponse
        return SearchResponse(results=[], total_found=0, has_more=False, query_time_ms=1.0,
                              stats={"vectors_scanned": 0, "index_hits": 0, "filtered_results": 0,
                                     "database_time_ms": 1.0, "post_processing_time_ms": 0.0})

    def test_round_trips_the_stored_dict(self):
        from app.api.http.v1.search import _response_from_cache
        r = self._response()
        assert _response_from_cache(r.model_dump(mode="json")) == r

    def test_accepts_legacy_list_entries_already_in_redis(self):
        from app.api.http.v1.search import _response_from_cache
        r = self._response()
        assert _response_from_cache([r.model_dump()]) == r
