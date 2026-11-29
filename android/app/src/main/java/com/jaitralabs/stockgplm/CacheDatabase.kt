package com.jaitralabs.stockgplm

import android.content.Context
import androidx.room.ColumnInfo
import androidx.room.Dao
import androidx.room.Database
import androidx.room.Entity
import androidx.room.PrimaryKey
import androidx.room.Query
import androidx.room.Room
import androidx.room.RoomDatabase
import androidx.room.Upsert
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.map

@Entity(tableName = "today_snapshot")
data class TodaySnapshotEntity(
    @PrimaryKey val id: Int = 1,
    val payload: String,
    @ColumnInfo(name = "fetched_at") val fetchedAt: Long,
    val etag: String?,
)

@Entity(tableName = "signals")
data class SignalsEntity(
    @PrimaryKey val id: Int = 1,
    val payload: String,
    @ColumnInfo(name = "fetched_at") val fetchedAt: Long,
    val etag: String?,
)

@Entity(tableName = "strategies")
data class StrategiesEntity(
    @PrimaryKey val id: Int = 1,
    val payload: String,
    @ColumnInfo(name = "fetched_at") val fetchedAt: Long,
    val etag: String?,
)

@Entity(tableName = "stock_detail")
data class StockDetailEntity(
    @PrimaryKey val symbol: String,
    val payload: String,
    @ColumnInfo(name = "fetched_at") val fetchedAt: Long,
    val etag: String?,
)

@Entity(tableName = "health")
data class HealthEntity(
    @PrimaryKey val id: Int = 1,
    val payload: String,
    @ColumnInfo(name = "fetched_at") val fetchedAt: Long,
    val etag: String?,
)

@Dao
interface CacheDao {
    @Query("SELECT * FROM today_snapshot WHERE id = 1")
    fun observeToday(): Flow<TodaySnapshotEntity?>

    @Query("SELECT * FROM signals WHERE id = 1")
    fun observeSignals(): Flow<SignalsEntity?>

    @Query("SELECT * FROM strategies WHERE id = 1")
    fun observeStrategies(): Flow<StrategiesEntity?>

    @Query("SELECT * FROM stock_detail WHERE symbol = :symbol")
    fun observeStock(symbol: String): Flow<StockDetailEntity?>

    @Query("SELECT * FROM health WHERE id = 1")
    fun observeHealth(): Flow<HealthEntity?>

    @Query("SELECT * FROM today_snapshot WHERE id = 1")
    suspend fun today(): TodaySnapshotEntity?

    @Query("SELECT * FROM signals WHERE id = 1")
    suspend fun signals(): SignalsEntity?

    @Query("SELECT * FROM strategies WHERE id = 1")
    suspend fun strategies(): StrategiesEntity?

    @Query("SELECT * FROM stock_detail WHERE symbol = :symbol")
    suspend fun stock(symbol: String): StockDetailEntity?

    @Query("SELECT * FROM health WHERE id = 1")
    suspend fun health(): HealthEntity?

    @Upsert suspend fun upsert(value: TodaySnapshotEntity)
    @Upsert suspend fun upsert(value: SignalsEntity)
    @Upsert suspend fun upsert(value: StrategiesEntity)
    @Upsert suspend fun upsert(value: StockDetailEntity)
    @Upsert suspend fun upsert(value: HealthEntity)
}

@Database(
    entities = [
        TodaySnapshotEntity::class,
        SignalsEntity::class,
        StrategiesEntity::class,
        StockDetailEntity::class,
        HealthEntity::class,
    ],
    version = 1,
    exportSchema = false,
)
abstract class StockGplmDatabase : RoomDatabase() {
    abstract fun cacheDao(): CacheDao

    companion object {
        @Volatile private var instance: StockGplmDatabase? = null

        fun get(context: Context): StockGplmDatabase = instance ?: synchronized(this) {
            instance ?: Room.databaseBuilder(
                context.applicationContext,
                StockGplmDatabase::class.java,
                "stock-gplm-cache.db",
            ).build().also { instance = it }
        }
    }
}

data class CacheRecord(
    val payload: String,
    val fetchedAt: Long,
    val etag: String?,
)

enum class CacheKind { TODAY, SIGNALS, STRATEGIES, STOCK, HEALTH }

data class CacheRequest(val kind: CacheKind, val key: String = "")

interface CacheStore {
    fun observe(request: CacheRequest): Flow<CacheRecord?>
    suspend fun read(request: CacheRequest): CacheRecord?
    suspend fun write(request: CacheRequest, record: CacheRecord)
}

class RoomCacheStore(private val dao: CacheDao) : CacheStore {
    override fun observe(request: CacheRequest): Flow<CacheRecord?> = when (request.kind) {
        CacheKind.TODAY -> dao.observeToday().mapEntity { it?.record() }
        CacheKind.SIGNALS -> dao.observeSignals().mapEntity { it?.record() }
        CacheKind.STRATEGIES -> dao.observeStrategies().mapEntity { it?.record() }
        CacheKind.STOCK -> dao.observeStock(request.key).mapEntity { it?.record() }
        CacheKind.HEALTH -> dao.observeHealth().mapEntity { it?.record() }
    }

    override suspend fun read(request: CacheRequest): CacheRecord? = when (request.kind) {
        CacheKind.TODAY -> dao.today()?.record()
        CacheKind.SIGNALS -> dao.signals()?.record()
        CacheKind.STRATEGIES -> dao.strategies()?.record()
        CacheKind.STOCK -> dao.stock(request.key)?.record()
        CacheKind.HEALTH -> dao.health()?.record()
    }

    override suspend fun write(request: CacheRequest, record: CacheRecord) {
        when (request.kind) {
            CacheKind.TODAY -> dao.upsert(TodaySnapshotEntity(payload = record.payload, fetchedAt = record.fetchedAt, etag = record.etag))
            CacheKind.SIGNALS -> dao.upsert(SignalsEntity(payload = record.payload, fetchedAt = record.fetchedAt, etag = record.etag))
            CacheKind.STRATEGIES -> dao.upsert(StrategiesEntity(payload = record.payload, fetchedAt = record.fetchedAt, etag = record.etag))
            CacheKind.STOCK -> dao.upsert(StockDetailEntity(request.key, record.payload, record.fetchedAt, record.etag))
            CacheKind.HEALTH -> dao.upsert(HealthEntity(payload = record.payload, fetchedAt = record.fetchedAt, etag = record.etag))
        }
    }
}

private fun TodaySnapshotEntity.record() = CacheRecord(payload, fetchedAt, etag)
private fun SignalsEntity.record() = CacheRecord(payload, fetchedAt, etag)
private fun StrategiesEntity.record() = CacheRecord(payload, fetchedAt, etag)
private fun StockDetailEntity.record() = CacheRecord(payload, fetchedAt, etag)
private fun HealthEntity.record() = CacheRecord(payload, fetchedAt, etag)

private fun <T> Flow<T>.mapEntity(transform: suspend (T) -> CacheRecord?): Flow<CacheRecord?> =
    map(transform)
