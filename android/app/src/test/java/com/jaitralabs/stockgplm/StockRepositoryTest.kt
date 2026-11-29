package com.jaitralabs.stockgplm

import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.flow.toList
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.IOException
import java.time.Clock
import java.time.Instant
import java.time.ZoneOffset

class StockRepositoryTest {
    private val now = Instant.parse("2026-11-30T09:30:00Z")
    private val clock = Clock.fixed(now, ZoneOffset.UTC)

    @Test
    fun cacheIsServedBeforeRefreshAndRefreshUpdatesIt() = runTest {
        val cache = FakeCache(CacheRecord("{\"source\":\"cache\"}", 0L, "old"))
        val repository = StockRepository(
            FakeReadApi(ApiPayload("{\"source\":\"network\"}", "new")),
            cache,
            clock,
            ZoneOffset.UTC,
        )

        val states = repository.today().toList()

        assertEquals("{\"source\":\"cache\"}", states[0].payload)
        assertTrue(states[0].refreshing)
        assertEquals("{\"source\":\"network\"}", states[1].payload)
        assertFalse(states[1].offline)
        assertEquals("new", cache.value?.etag)
        assertEquals(now.toEpochMilli(), cache.value?.fetchedAt)
    }

    @Test
    fun failedRefreshKeepsCacheAndReportsOfflineLastTime() = runTest {
        val cache = FakeCache(CacheRecord("cached", 0L, null))
        val repository = StockRepository(
            FakeReadApi(failure = IOException("offline")),
            cache,
            clock,
            ZoneOffset.UTC,
        )

        val states = repository.health().toList()

        assertEquals("cached", states.last().payload)
        assertTrue(states.last().offline)
        assertEquals("offline - last updated 00:00", states.last().status)
        assertEquals("cached", cache.value?.payload)
    }
}

private class FakeCache(initial: CacheRecord?) : CacheStore {
    var value: CacheRecord? = initial

    override fun observe(request: CacheRequest): Flow<CacheRecord?> = flowOf(value)
    override suspend fun read(request: CacheRequest): CacheRecord? = value
    override suspend fun write(request: CacheRequest, record: CacheRecord) {
        value = record
    }
}

private class FakeReadApi(
    private val response: ApiPayload? = null,
    private val failure: Exception? = null,
) : ReadApi {
    private fun result(): ApiPayload = failure?.let { throw it } ?: requireNotNull(response)
    override suspend fun today(): ApiPayload = result()
    override suspend fun signals(): ApiPayload = result()
    override suspend fun strategies(): ApiPayload = result()
    override suspend fun stock(symbol: String): ApiPayload = result()
    override suspend fun health(): ApiPayload = result()
}
