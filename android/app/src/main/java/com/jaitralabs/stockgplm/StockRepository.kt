package com.jaitralabs.stockgplm

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.flow
import java.time.Clock
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

data class RepositoryState(
    val payload: String?,
    val fetchedAt: Long?,
    val etag: String?,
    val refreshing: Boolean,
    val offline: Boolean,
    val status: String?,
)

class StockRepository(
    private val api: ReadApi,
    private val cache: CacheStore,
    private val clock: Clock = Clock.systemUTC(),
    private val zoneId: ZoneId = ZoneId.systemDefault(),
) {
    fun today(): Flow<RepositoryState> = load(CacheRequest(CacheKind.TODAY), api::today)
    fun signals(): Flow<RepositoryState> = load(CacheRequest(CacheKind.SIGNALS), api::signals)
    fun alerts(filters: AlertFilters = AlertFilters(), cursor: String? = null): Flow<RepositoryState> {
        val key = "alerts|${filters.cacheKey()}|${cursor.orEmpty()}"
        return load(CacheRequest(CacheKind.STOCK, key)) { api.alerts(filters, cursor) }
    }
    fun journal(): Flow<RepositoryState> =
        load(CacheRequest(CacheKind.STOCK, "journal"), api::journal)
    fun universe(): Flow<RepositoryState> = load(CacheRequest(CacheKind.STOCK, "universe"), api::universe)
    fun strategies(): Flow<RepositoryState> = load(CacheRequest(CacheKind.STRATEGIES), api::strategies)
    fun stock(symbol: String): Flow<RepositoryState> =
        load(CacheRequest(CacheKind.STOCK, symbol.uppercase())) { api.stock(symbol.uppercase()) }
    fun bars(symbol: String, timeframe: String): Flow<RepositoryState> {
        val normalized = symbol.uppercase().removeSuffix("-EQ")
        return load(CacheRequest(CacheKind.STOCK, "bars|$normalized|$timeframe")) {
            api.bars(normalized, timeframe)
        }
    }
    fun fires(symbol: String): Flow<RepositoryState> {
        val normalized = symbol.uppercase().removeSuffix("-EQ")
        return load(CacheRequest(CacheKind.STOCK, "fires|$normalized")) { api.fires(normalized) }
    }
    fun why(symbol: String, timeframe: String, strategy: String, bar: String?): Flow<RepositoryState> {
        val normalized = symbol.uppercase().removeSuffix("-EQ")
        val cacheKey = "why|$normalized|$timeframe|$strategy|${bar.orEmpty()}"
        return load(CacheRequest(CacheKind.STOCK, cacheKey)) {
            api.why(normalized, timeframe, strategy, bar)
        }
    }
    fun health(): Flow<RepositoryState> = load(CacheRequest(CacheKind.HEALTH), api::health)

    suspend fun refreshToday() = refresh(CacheRequest(CacheKind.TODAY), api::today)
    suspend fun refreshSignals() = refresh(CacheRequest(CacheKind.SIGNALS), api::signals)
    suspend fun refreshHealth() = refresh(CacheRequest(CacheKind.HEALTH), api::health)

    private fun load(
        request: CacheRequest,
        fetch: suspend () -> ApiPayload,
    ): Flow<RepositoryState> = flow {
        val cached = cache.read(request)
        emit(cached.state(refreshing = true, offline = false, status = null))
        try {
            val fresh = refresh(request, fetch)
            emit(fresh.state(refreshing = false, offline = false, status = null))
        } catch (error: Exception) {
            if (error is CancellationException) throw error
            emit(
                cached.state(
                    refreshing = false,
                    offline = true,
                    status = OfflineStatus.label(cached?.fetchedAt, zoneId),
                ),
            )
        }
    }

    private suspend fun refresh(
        request: CacheRequest,
        fetch: suspend () -> ApiPayload,
    ): CacheRecord {
        val response = fetch()
        val record = CacheRecord(response.json, clock.millis(), response.etag)
        cache.write(request, record)
        return record
    }
}

object OfflineStatus {
    private val time = DateTimeFormatter.ofPattern("HH:mm")

    fun label(fetchedAt: Long?, zoneId: ZoneId = ZoneId.systemDefault()): String =
        if (fetchedAt == null) {
            "offline - no cached data"
        } else {
            "offline - last updated ${time.format(Instant.ofEpochMilli(fetchedAt).atZone(zoneId))}"
        }
}

private fun CacheRecord?.state(
    refreshing: Boolean,
    offline: Boolean,
    status: String?,
) = RepositoryState(
    payload = this?.payload,
    fetchedAt = this?.fetchedAt,
    etag = this?.etag,
    refreshing = refreshing,
    offline = offline,
    status = status,
)
