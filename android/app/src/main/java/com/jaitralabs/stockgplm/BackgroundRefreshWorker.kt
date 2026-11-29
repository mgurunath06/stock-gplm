package com.jaitralabs.stockgplm

import android.content.Context
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import java.util.concurrent.TimeUnit

class BackgroundRefreshWorker(
    appContext: Context,
    parameters: WorkerParameters,
) : CoroutineWorker(appContext, parameters) {
    override suspend fun doWork(): Result {
        val repository = StockGplmRuntime.repository(applicationContext) ?: return Result.success()
        return try {
            // Background work is deliberately read-only: no write or confirmation API is reachable here.
            repository.refreshToday()
            repository.refreshSignals()
            repository.refreshHealth()
            Result.success()
        } catch (_: Exception) {
            Result.retry()
        }
    }
}

object BackgroundRefreshScheduler {
    private const val WORK_NAME = "stock-gplm-read-cache-refresh"

    fun schedule(context: Context) {
        val constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .setRequiresBatteryNotLow(true)
            .build()
        val request = PeriodicWorkRequestBuilder<BackgroundRefreshWorker>(15, TimeUnit.MINUTES)
            .setConstraints(constraints)
            .build()
        WorkManager.getInstance(context).enqueueUniquePeriodicWork(
            WORK_NAME,
            ExistingPeriodicWorkPolicy.UPDATE,
            request,
        )
    }
}

object StockGplmRuntime {
    fun repository(context: Context): StockRepository? {
        val pcStore = PairedPcStore(context)
        if (pcStore.api().isNullOrBlank()) return null
        val tokenStore = SecureTokenStore(context)
        if (tokenStore.load().isNullOrBlank()) return null
        val authState = AuthStateMachine(initiallyPaired = true)
        val service = StockApiFactory.create(pcStore, tokenStore, authState) {
            pcStore.clear()
        }
        val cache = RoomCacheStore(StockGplmDatabase.get(context).cacheDao())
        return StockRepository(RetrofitReadApi(service), cache)
    }
}
