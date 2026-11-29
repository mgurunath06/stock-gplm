package com.jaitralabs.stockgplm

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import retrofit2.Response
import retrofit2.Retrofit
import retrofit2.converter.kotlinx.serialization.asConverterFactory
import retrofit2.http.Body
import retrofit2.http.GET
import retrofit2.http.Header
import retrofit2.http.POST
import retrofit2.http.Path
import retrofit2.http.Query
import retrofit2.http.Url
import java.time.Clock
import java.time.Duration
import java.time.Instant
import java.util.UUID
import java.util.concurrent.TimeUnit

interface StockApi {
    @GET("api/v1/today")
    suspend fun today(): Response<JsonElement>

    @GET("api/v1/signals")
    suspend fun signals(
        @Query("tf") timeframe: String? = null,
        @Query("side") side: String? = null,
        @Query("strategy") strategy: String? = null,
        @Query("state") state: String? = null,
    ): Response<JsonElement>

    @GET("api/v1/alerts")
    suspend fun alerts(
        @Query("kind") kind: String? = null,
        @Query("strategy") strategy: String? = null,
        @Query("symbol") symbol: String? = null,
        @Query("from") from: String? = null,
        @Query("to") to: String? = null,
        @Query("cursor") cursor: String? = null,
    ): Response<JsonElement>

    @GET("api/v1/journal")
    suspend fun journal(): Response<JsonElement>

    @GET("api/v1/universe")
    suspend fun universe(): Response<JsonElement>

    @GET("api/v1/stocks/{symbol}")
    suspend fun stock(@Path("symbol") symbol: String): Response<JsonElement>

    @GET("api/v1/stocks/{symbol}/bars")
    suspend fun bars(
        @Path("symbol") symbol: String,
        @Query("tf") timeframe: String,
    ): Response<JsonElement>

    @GET("api/v1/stocks/{symbol}/fires")
    suspend fun fires(@Path("symbol") symbol: String): Response<JsonElement>

    @GET("api/v1/strategies")
    suspend fun strategies(): Response<JsonElement>

    @GET("api/v1/strategies/{id}")
    suspend fun strategy(@Path("id") id: String): Response<JsonElement>

    @GET("api/v1/recommendations")
    suspend fun recommendations(): Response<JsonElement>

    @GET("api/v1/health")
    suspend fun health(): Response<JsonElement>

    @GET("api/v1/why")
    suspend fun why(
        @Query("symbol") symbol: String,
        @Query("tf") timeframe: String,
        @Query("strategy") strategy: String,
        @Query("bar") bar: String? = null,
    ): Response<JsonElement>

    // Supplying page selects the JSON representation instead of the SSE stream.
    @GET("api/v1/events")
    suspend fun events(
        @Query("page") page: Int = 1,
        @Query("page_size") pageSize: Int = 25,
        @Query("kind") kind: String? = null,
    ): Response<JsonElement>

    @POST
    suspend fun requestWrite(
        @Url path: String,
        @Body body: JsonObject,
        @Header("Idempotency-Key") idempotencyKey: String,
    ): Response<PendingConfirmation>

    @POST("api/v1/confirmations/{id}/confirm")
    suspend fun confirm(
        @Path("id") confirmationId: String,
        @Header("Idempotency-Key") idempotencyKey: String,
    ): Response<JsonElement>
}

data class ApiPayload(
    val json: String,
    val etag: String?,
)

interface ReadApi {
    suspend fun today(): ApiPayload
    suspend fun signals(): ApiPayload
    suspend fun alerts(filters: AlertFilters, cursor: String?): ApiPayload = error("Alerts are not supported")
    suspend fun journal(): ApiPayload = error("Journal is not supported")
    suspend fun universe(): ApiPayload = error("Universe is not supported")
    suspend fun strategies(): ApiPayload
    suspend fun stock(symbol: String): ApiPayload
    suspend fun bars(symbol: String, timeframe: String): ApiPayload = error("Bars are not supported")
    suspend fun fires(symbol: String): ApiPayload = error("Fires are not supported")
    suspend fun why(symbol: String, timeframe: String, strategy: String, bar: String?): ApiPayload =
        error("Why traces are not supported")
    suspend fun health(): ApiPayload
}

class RetrofitReadApi(private val service: StockApi) : ReadApi {
    override suspend fun today(): ApiPayload = service.today().payload()
    override suspend fun signals(): ApiPayload = service.signals().payload()
    override suspend fun alerts(filters: AlertFilters, cursor: String?): ApiPayload = service.alerts(
        filters.kind?.wireValue,
        filters.strategy.ifBlank { null },
        filters.symbol.ifBlank { null },
        filters.from.ifBlank { null },
        filters.to.ifBlank { null },
        cursor,
    ).payload()
    override suspend fun journal(): ApiPayload = service.journal().payload()
    override suspend fun universe(): ApiPayload = service.universe().payload()
    override suspend fun strategies(): ApiPayload = service.strategies().payload()
    override suspend fun stock(symbol: String): ApiPayload = service.stock(symbol).payload()
    override suspend fun bars(symbol: String, timeframe: String): ApiPayload =
        service.bars(symbol, timeframe).payload()
    override suspend fun fires(symbol: String): ApiPayload = service.fires(symbol).payload()
    override suspend fun why(
        symbol: String,
        timeframe: String,
        strategy: String,
        bar: String?,
    ): ApiPayload = service.why(symbol, timeframe, strategy, bar).payload()
    override suspend fun health(): ApiPayload = service.health().payload()

    private fun Response<JsonElement>.payload(): ApiPayload {
        if (!isSuccessful) error("HTTP ${code()}")
        val value = body() ?: error("Empty API response")
        return ApiPayload(value.toString(), headers()["ETag"])
    }
}

object StockApiFactory {
    private val json = kotlinx.serialization.json.Json { ignoreUnknownKeys = true }

    fun create(
        pairedPcStore: PairedPcStore,
        tokenStore: DeviceTokenStore,
        authState: AuthStateMachine,
        onUnpaired: () -> Unit,
    ): StockApi {
        val baseUrl = requireNotNull(pairedPcStore.api()) { "No paired PC" }.trimEnd('/') + "/"
        val client = OkHttpClient.Builder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .addInterceptor(ApiAuth(tokenStore, authState, onUnpaired))
            .build()
        return Retrofit.Builder()
            .baseUrl(baseUrl)
            .client(client)
            .addConverterFactory(json.asConverterFactory("application/json".toMediaType()))
            .build()
            .create(StockApi::class.java)
    }
}

@Serializable
data class PendingConfirmation(
    @SerialName("confirmation_id") val confirmationId: String,
    val action: String,
    val args: JsonObject,
    @SerialName("requested_by") val requestedBy: String,
    val created: String,
    val expires: String,
)

class ConfirmationExpiredException : IllegalStateException("Confirmation has expired")

interface WriteApi {
    suspend fun requestWrite(path: String, body: JsonObject, idempotencyKey: String): PendingConfirmation
    suspend fun confirm(confirmationId: String, idempotencyKey: String): JsonElement
}

class RetrofitWriteApi(private val service: StockApi) : WriteApi {
    override suspend fun requestWrite(
        path: String,
        body: JsonObject,
        idempotencyKey: String,
    ): PendingConfirmation {
        val response = service.requestWrite(path, body, idempotencyKey)
        if (response.code() != 202) error("Write request was not accepted (HTTP ${response.code()})")
        return response.body() ?: error("Write response has no confirmation")
    }

    override suspend fun confirm(confirmationId: String, idempotencyKey: String): JsonElement {
        val response = service.confirm(confirmationId, idempotencyKey)
        if (response.code() == 410) throw ConfirmationExpiredException()
        if (!response.isSuccessful) error("Confirmation failed (HTTP ${response.code()})")
        return response.body() ?: error("Confirmation response is empty")
    }
}

class ConfirmationHelper(
    private val api: WriteApi,
    private val clock: Clock = Clock.systemUTC(),
) {
    suspend fun request(
        relativePath: String,
        body: JsonObject,
        idempotencyKey: String = UUID.randomUUID().toString(),
    ): PendingConfirmation {
        require(relativePath.startsWith("api/v1/") || relativePath.startsWith("/api/v1/")) {
            "Write path must stay on the paired PC API"
        }
        return api.requestWrite(relativePath, body, idempotencyKey)
    }

    suspend fun confirm(
        pending: PendingConfirmation,
        idempotencyKey: String = UUID.randomUUID().toString(),
    ): JsonElement {
        ensureConfirmable(pending)
        return api.confirm(pending.confirmationId, idempotencyKey)
    }

    fun ensureConfirmable(pending: PendingConfirmation) {
        val serverExpiry = Instant.parse(pending.expires)
        val twoMinuteExpiry = Instant.parse(pending.created).plus(Duration.ofMinutes(2))
        val deadline = minOf(serverExpiry, twoMinuteExpiry)
        if (!clock.instant().isBefore(deadline)) throw ConfirmationExpiredException()
    }

    fun countdown(pending: PendingConfirmation): ConfirmationCountdown = ConfirmationCountdown(
        created = Instant.parse(pending.created),
        serverExpires = Instant.parse(pending.expires),
    )
}
