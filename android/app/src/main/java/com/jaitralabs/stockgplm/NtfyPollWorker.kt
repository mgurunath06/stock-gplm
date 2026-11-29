package com.jaitralabs.stockgplm

import android.content.Context
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import java.util.concurrent.TimeUnit

class NtfyPollWorker(
    appContext: Context,
    parameters: WorkerParameters,
) : CoroutineWorker(appContext, parameters) {
    override suspend fun doWork(): Result {
        if (!NtfySubscriber.isConfiguredAndPaired(applicationContext)) return Result.success()
        val config = NtfySettingsStore(applicationContext).config() ?: return Result.success()
        val delivery = NtfyDeliveryStore(applicationContext)
        val tracker = delivery.tracker()
        val url = "${config.serverUrl}/gplm-alerts,gplm-system/json".toHttpUrl().newBuilder()
            .addQueryParameter("poll", "1")
            .addQueryParameter("since", tracker.sinceId() ?: "all")
            .build()
        val request = Request.Builder()
            .url(url)
            .header("Authorization", "Bearer ${config.readerToken}")
            .get()
            .build()
        return try {
            OkHttpClient().newCall(request).execute().use { response ->
                if (!response.isSuccessful) return Result.retry()
                val dispatcher = NtfyNotificationDispatcher(applicationContext)
                requireNotNull(response.body).source().use { source ->
                    while (!source.exhausted()) {
                        val line = source.readUtf8Line() ?: break
                        val event = try {
                            NtfyJsonLineParser.parse(line)
                        } catch (_: Exception) {
                            continue
                        }
                        val message = (event as? NtfyStreamEvent.Message)?.value ?: continue
                        if (!tracker.accept(message.id)) continue
                        dispatcher.show(message)
                        delivery.save(tracker)
                    }
                }
            }
            Result.success()
        } catch (_: Exception) {
            Result.retry()
        }
    }
}

object NtfyPollScheduler {
    private const val WORK_NAME = "stock-gplm-ntfy-fallback"

    fun schedule(context: Context) {
        if (!NtfySubscriber.isConfiguredAndPaired(context)) return
        val constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()
        val request = PeriodicWorkRequestBuilder<NtfyPollWorker>(15, TimeUnit.MINUTES)
            .setConstraints(constraints)
            .build()
        WorkManager.getInstance(context).enqueueUniquePeriodicWork(
            WORK_NAME,
            ExistingPeriodicWorkPolicy.UPDATE,
            request,
        )
    }

    fun cancel(context: Context) {
        WorkManager.getInstance(context).cancelUniqueWork(WORK_NAME)
    }
}
