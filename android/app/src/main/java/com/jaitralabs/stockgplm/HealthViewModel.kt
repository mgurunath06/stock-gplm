package com.jaitralabs.stockgplm

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import java.util.UUID

enum class HealthTone(val colorArgb: Long) {
    GREEN(0xFF2BD4A4),
    AMBER(0xFFFFC46B),
    RED(0xFFFF6B6B),
    MISSING(0xFFFFC46B),
}

data class ReadinessStep(
    val name: String,
    val label: String,
    val status: String,
    val tone: HealthTone,
    val time: String?,
    val reason: String,
)

data class ReadinessDay(
    val date: String,
    val missing: Boolean,
    val tone: HealthTone,
)

data class HealthProcess(
    val name: String,
    val displayName: String,
    val state: String,
    val uptime: String,
    val heartbeatAge: String,
)

data class CollectorHealth(
    val state: String = "unknown",
    val heartbeatAge: String = "No heartbeat",
    val lastBarTime: String? = null,
    val authError: Boolean = false,
    val message: String? = null,
)

data class StorageHealth(
    val pcDisk: String = "Unavailable",
    val oracleDisk: String = "Unavailable",
    val minuteFiles: String = "Unavailable",
    val lastBackup: String = "Unavailable",
    val warnings: List<HealthWarning> = emptyList(),
)

data class HealthWarning(val level: HealthTone, val message: String)

data class PairedDevice(
    val id: String,
    val name: String,
    val lastSeen: String?,
    val revoked: Boolean,
    val isThisPhone: Boolean,
)

data class HealthState(
    val todaySteps: List<ReadinessStep> = emptyList(),
    val readinessDays: List<ReadinessDay> = emptyList(),
    val processes: List<HealthProcess> = emptyList(),
    val collector: CollectorHealth = CollectorHealth(),
    val storage: StorageHealth = StorageHealth(),
    val devices: List<PairedDevice> = emptyList(),
    val offlineLabel: String? = null,
    val refreshing: Boolean = false,
    val apiRestarting: Boolean = false,
    val error: String? = null,
)

/** Pure reducer and formatters for the System screen. */
class HealthViewModel(private val json: Json = Json { ignoreUnknownKeys = true }) {
    fun reduce(payload: String, repositoryState: RepositoryState? = null): HealthState {
        val source = json.decodeFromString<HealthPayload>(payload)
        val today = source.readiness.days.firstOrNull()
        val currentDevice = source.currentDeviceId
        return HealthState(
            todaySteps = STEP_ORDER.map { name ->
                val step = today?.steps?.get(name) ?: ReadinessStepWire(status = "missing")
                step.toStep(name)
            },
            readinessDays = source.readiness.days.map { day ->
                ReadinessDay(
                    date = day.date,
                    missing = day.missing,
                    tone = if (day.missing) HealthTone.MISSING else aggregateTone(day.steps.values),
                )
            },
            processes = source.processes.map { process ->
                HealthProcess(
                    name = process.name,
                    displayName = process.displayName.ifBlank { process.name },
                    state = process.state,
                    uptime = formatAge(process.uptimeSeconds, "Not running"),
                    heartbeatAge = formatAge(process.lastHeartbeatAgeSeconds),
                )
            },
            collector = CollectorHealth(
                state = source.collector.state,
                heartbeatAge = formatAge(source.collector.heartbeatAgeSeconds),
                lastBarTime = source.collector.lastBarTime,
                authError = source.collector.authError || source.collector.exitCode == 78,
                message = if (source.collector.authError || source.collector.exitCode == 78) {
                    "Shoonya sign-in needed"
                } else source.collector.message,
            ),
            storage = source.storage.toHealth(),
            devices = source.pairedDevices.map { device ->
                PairedDevice(
                    id = device.id,
                    name = device.name,
                    lastSeen = device.lastSeen,
                    revoked = device.revoked,
                    isThisPhone = currentDevice != null && device.id == currentDevice,
                )
            },
            offlineLabel = repositoryState?.status,
            refreshing = repositoryState?.refreshing == true,
        )
    }

    fun failed(previous: HealthState, repositoryState: RepositoryState, message: String): HealthState =
        previous.copy(
            offlineLabel = repositoryState.status,
            refreshing = repositoryState.refreshing,
            error = message,
        )

    companion object {
        val STEP_ORDER = listOf("SERVICE_UP", "AUTHENTICATED", "SUBSCRIBED", "FIRST_DATA_RECEIVED")

        fun tone(status: String): HealthTone = when (status.lowercase()) {
            "green", "ready", "ok", "passed" -> HealthTone.GREEN
            "red", "failed", "error" -> HealthTone.RED
            "missing" -> HealthTone.MISSING
            else -> HealthTone.AMBER
        }

        fun formatAge(seconds: Int?, unavailable: String = "No heartbeat"): String = when {
            seconds == null -> unavailable
            seconds < 60 -> "${seconds}s"
            seconds < 3_600 -> "${seconds / 60}m ${seconds % 60}s"
            seconds < 86_400 -> "${seconds / 3_600}h ${(seconds % 3_600) / 60}m"
            else -> "${seconds / 86_400}d ${(seconds % 86_400) / 3_600}h"
        }

        private fun aggregateTone(steps: Collection<ReadinessStepWire>): HealthTone {
            val tones = steps.map { tone(it.status) }
            return when {
                HealthTone.RED in tones -> HealthTone.RED
                HealthTone.MISSING in tones -> HealthTone.MISSING
                HealthTone.AMBER in tones -> HealthTone.AMBER
                tones.isNotEmpty() -> HealthTone.GREEN
                else -> HealthTone.MISSING
            }
        }
    }
}

enum class HealthActionKind { PROCESS, REVOKE_DEVICE }

data class HealthAction(
    val kind: HealthActionKind,
    val target: String,
    val command: String = "",
    val displayName: String = target,
    val isThisPhone: Boolean = false,
) {
    val path: String get() = when (kind) {
        HealthActionKind.PROCESS -> "api/v1/processes/$target/$command"
        HealthActionKind.REVOKE_DEVICE -> "api/v1/devices/$target/revoke"
    }
    val warning: String get() = when {
        kind == HealthActionKind.REVOKE_DEVICE && isThisPhone ->
            "Revoke this phone? You will return to Pair and this token will stop working immediately."
        kind == HealthActionKind.REVOKE_DEVICE -> "Revoke $displayName? Its token will stop working immediately."
        else -> "${command.replaceFirstChar(Char::uppercase)} $displayName?"
    }
}

data class HealthActionOutcome(val apiRestarting: Boolean, val revokedThisPhone: Boolean)

/** One confirmation request and one idempotency key are reused across repeat taps. */
class ConfirmedHealthAction(
    val action: HealthAction,
    private val helper: ConfirmationHelper,
    private val requestKey: String = UUID.randomUUID().toString(),
    private val tapSession: ConfirmationTapSession = ConfirmationTapSession(),
) {
    private var pending: PendingConfirmation? = null

    suspend fun prepare(): PendingConfirmation {
        pending?.let { return it }
        return helper.request(action.path, buildJsonObject {}, requestKey).also { pending = it }
    }

    suspend fun confirm(): HealthActionOutcome {
        helper.confirm(prepare(), tapSession.idempotencyKey())
        return HealthActionOutcome(
            apiRestarting = action.kind == HealthActionKind.PROCESS &&
                action.target == "api" && action.command == "restart",
            revokedThisPhone = action.kind == HealthActionKind.REVOKE_DEVICE && action.isThisPhone,
        )
    }
}

class ApiRestartReconnectState {
    var reconnecting: Boolean = false
        private set
    var attempts: Int = 0
        private set

    val label: String? get() = if (reconnecting) "API restarting - reconnecting" else null

    fun started() {
        reconnecting = true
        attempts = 0
    }

    fun attempted(connected: Boolean) {
        if (!reconnecting) return
        attempts++
        if (connected) reconnecting = false
    }
}

private fun ReadinessStepWire.toStep(name: String): ReadinessStep {
    val ownerAuthFailure = name == "AUTHENTICATED" && needsOwner
    return ReadinessStep(
        name = name,
        label = when (name) {
            "SERVICE_UP" -> "Service up"
            "AUTHENTICATED" -> "Authenticated"
            "SUBSCRIBED" -> "Subscribed by 08:45"
            else -> "First data by 09:16"
        },
        status = status,
        tone = HealthViewModel.tone(status),
        time = greenAt?.substringAfter('T')?.take(8),
        reason = if (ownerAuthFailure) "Shoonya sign-in needed" else message,
    )
}

private fun StorageWire.toHealth(): StorageHealth = StorageHealth(
    pcDisk = diskLabel(pc.usedPercent),
    oracleDisk = diskLabel(oracle.usedPercent),
    minuteFiles = when {
        minuteFiles.missing.isNotEmpty() -> "${minuteFiles.missing.size} missing"
        minuteFiles.count != null -> "${minuteFiles.count} files"
        else -> "No missing files reported"
    },
    lastBackup = lastBackupTime ?: "Unavailable",
    warnings = warnings.map { HealthWarning(HealthViewModel.tone(it.level), it.message) },
)

private fun diskLabel(value: Double?): String = value?.let { "%.1f%% used".format(it) } ?: "Unavailable"

@Serializable
private data class HealthPayload(
    val readiness: HealthReadinessWire = HealthReadinessWire(),
    val processes: List<ProcessWire> = emptyList(),
    val collector: CollectorWire = CollectorWire(),
    val storage: StorageWire = StorageWire(),
    @SerialName("paired_devices") val pairedDevices: List<DeviceWire> = emptyList(),
    @SerialName("current_device_id") val currentDeviceId: String? = null,
)

@Serializable private data class HealthReadinessWire(val days: List<ReadinessDayWire> = emptyList())
@Serializable private data class ReadinessDayWire(
    val date: String = "",
    val missing: Boolean = true,
    val steps: Map<String, ReadinessStepWire> = emptyMap(),
)
@Serializable private data class ReadinessStepWire(
    val status: String = "amber",
    val message: String = "No readiness event recorded",
    @SerialName("green_at") val greenAt: String? = null,
    @SerialName("needs_owner") val needsOwner: Boolean = false,
)
@Serializable private data class ProcessWire(
    val name: String = "",
    @SerialName("display_name") val displayName: String = "",
    val state: String = "unknown",
    @SerialName("uptime_seconds") val uptimeSeconds: Int? = null,
    @SerialName("last_heartbeat_age_seconds") val lastHeartbeatAgeSeconds: Int? = null,
)
@Serializable private data class CollectorWire(
    val state: String = "unknown",
    @SerialName("heartbeat_age_seconds") val heartbeatAgeSeconds: Int? = null,
    @SerialName("last_bar_time") val lastBarTime: String? = null,
    @SerialName("auth_error") val authError: Boolean = false,
    @SerialName("exit_code") val exitCode: Int? = null,
    val message: String? = null,
)
@Serializable private data class StorageWire(
    val oracle: DiskWire = DiskWire(),
    val pc: DiskWire = DiskWire(),
    @SerialName("minute_files") val minuteFiles: MinuteFilesWire = MinuteFilesWire(),
    @SerialName("last_backup_time") val lastBackupTime: String? = null,
    val warnings: List<WarningWire> = emptyList(),
)
@Serializable private data class DiskWire(@SerialName("used_percent") val usedPercent: Double? = null)
@Serializable private data class MinuteFilesWire(
    val count: Int? = null,
    val missing: List<String> = emptyList(),
)
@Serializable private data class WarningWire(val level: String = "amber", val message: String = "")
@Serializable private data class DeviceWire(
    val id: String = "",
    val name: String = "Unknown device",
    @SerialName("last_seen") val lastSeen: String? = null,
    val revoked: Boolean = false,
)
