package com.jaitralabs.stockgplm

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.sizeIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.launch
import java.time.Instant
import java.util.Locale

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun StrategiesScreen(
    repository: StockRepository,
    controller: StrategyController,
    modifier: Modifier = Modifier,
) {
    val mapper = remember { StrategiesViewModel() }
    var rows by remember { mutableStateOf(emptyList<StrategySummary>()) }
    var state by remember { mutableStateOf("Draft") }
    var timeframe by remember { mutableStateOf("All") }
    var detail by remember { mutableStateOf<StrategyDetail?>(null) }
    var writeAction by remember { mutableStateOf<StrategyWriteAction?>(null) }
    var status by remember { mutableStateOf<String?>(null) }
    var refresh by remember { mutableIntStateOf(0) }
    val scope = rememberCoroutineScope()

    LaunchedEffect(repository, refresh) {
        repository.strategies().collect { result ->
            result.payload?.let { payload ->
                runCatching { mapper.parseList(payload) }
                    .onSuccess { rows = it }
                    .onFailure { status = "Could not read strategy data." }
            }
            status = result.status.takeIf { result.offline } ?: status?.takeIf { result.payload == null }
        }
    }
    val counts = remember(rows) { StrategyRules.counts(rows) }
    val visible = remember(rows, state, timeframe) { StrategyRules.filter(rows, state, timeframe) }
    val waiting = remember(rows) { StrategyRules.waitingRecommendation(rows) }

    Column(modifier.fillMaxSize().background(Background).padding(horizontal = 16.dp)) {
        Text(
            "Strategies",
            modifier = Modifier.padding(top = 16.dp),
            style = MaterialTheme.typography.headlineSmall,
            fontWeight = FontWeight.Bold,
        )
        Text("Research evidence -> owner decision -> next candle", color = TextMuted)
        status?.let { Text(it, color = Amber, style = MaterialTheme.typography.bodySmall) }
        LazyRow(
            modifier = Modifier.padding(top = 14.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            items(StrategyStates, key = { it }) { item ->
                FilterChip(
                    modifier = Modifier.sizeIn(minHeight = 44.dp),
                    selected = state == item,
                    onClick = { state = item },
                    label = { Text("$item ${counts[item] ?: 0}") },
                    colors = strategyChipColors(if (item == "Shadow") ShadowViolet else Accent),
                )
            }
        }
        LazyRow(
            modifier = Modifier.padding(vertical = 8.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            items(StrategyTimeframes, key = { it }) { item ->
                FilterChip(
                    modifier = Modifier.sizeIn(minHeight = 44.dp),
                    selected = timeframe == item,
                    onClick = { timeframe = item },
                    label = { Text(item) },
                    colors = strategyChipColors(),
                )
            }
        }
        LazyColumn(
            modifier = Modifier.fillMaxSize(),
            verticalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            waiting?.let { strategy ->
                item(key = "recommendation-${strategy.id}") {
                    RecommendationCard(strategy) { action -> writeAction = action }
                }
            }
            if (visible.isEmpty()) {
                item { Text("No strategies match this state and timeframe.", color = TextMuted) }
            }
            items(visible, key = StrategySummary::id) { strategy ->
                StrategyCard(
                    strategy = strategy,
                    onAlerts = { enabled ->
                        writeAction = StrategyWriteAction(
                            StrategyWriteKind.ALERTS,
                            strategy.id,
                            "${if (enabled) "Enable" else "Mute"} alerts for ${strategy.name}",
                            enabled = enabled,
                        )
                    },
                    onOpen = {
                        scope.launch {
                            runCatching { controller.detail(strategy.id) }
                                .onSuccess { detail = it }
                                .onFailure { status = "Could not load ${strategy.name}." }
                        }
                    },
                )
            }
            item { Spacer(Modifier.height(16.dp)) }
        }
    }

    detail?.let { value ->
        StrategyDetailSheet(
            detail = value,
            onDismiss = { detail = null },
            onWrite = { action ->
                detail = null
                writeAction = action
            },
        )
    }
    writeAction?.let { action ->
        StrategyConfirmationSheet(
            action = action,
            controller = controller,
            onDismiss = { writeAction = null },
            onCompleted = {
                writeAction = null
                refresh++
            },
        )
    }
}

@Composable
private fun RecommendationCard(strategy: StrategySummary, onWrite: (StrategyWriteAction) -> Unit) {
    val recommendation = strategy.recommendation ?: return
    Card(
        modifier = Modifier.fillMaxWidth(),
        colors = CardDefaults.cardColors(containerColor = CardColor),
        border = BorderStroke(1.dp, Accent),
    ) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Text("Recommendation waiting", fontWeight = FontWeight.Bold)
                Text(recommendation.badge, color = badgeColor(recommendation.badge), fontWeight = FontWeight.Bold)
            }
            Text(strategy.name, color = TextPrimary)
            recommendation.reasons.forEach { Text("- $it", color = TextMuted) }
            GateSummary(recommendation.evidence)
            Text("Source stage: ${recommendation.sourceStage.ifBlank { recommendation.evidence.sourceStage }}", color = TextMuted)
            Button(
                modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                onClick = {
                    onWrite(
                        StrategyWriteAction(
                            StrategyWriteKind.RECOMMENDATION,
                            strategy.id,
                            "${recommendation.badge} ${strategy.name} to ${recommendation.targetState}",
                            targetState = recommendation.targetState,
                        ),
                    )
                },
            ) { Text(recommendation.badge) }
        }
    }
}

@Composable
private fun StrategyCard(
    strategy: StrategySummary,
    onAlerts: (Boolean) -> Unit,
    onOpen: () -> Unit,
) {
    val short = strategy.side.equals("Short", true)
    val evidence = strategy.recommendation?.evidence ?: StrategyEvidence()
    Card(
        modifier = Modifier.fillMaxWidth().clickable(onClick = onOpen),
        colors = CardDefaults.cardColors(containerColor = CardColor),
        border = BorderStroke(1.dp, Border),
    ) {
        Column(Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(7.dp)) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Column(Modifier.weight(1f)) {
                    Text(strategy.name, fontWeight = FontWeight.Bold)
                    Text("${strategy.id} - v${strategy.version}", color = TextMuted)
                }
                Text(
                    "${if (short) "↓" else "↑"} ${strategy.side.uppercase()}",
                    color = if (short) ShortColor else LongColor,
                    fontWeight = FontWeight.Bold,
                )
            }
            Text("${strategy.timeframes.joinToString(" - ")} - ${strategy.state}", color = stateColor(strategy.state))
            GateSummary(evidence)
            Row(verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f)) {
                    Text("Phone alerts", color = TextPrimary)
                    Text(
                        if (strategy.state == "Active") {
                            if (strategy.alertPushEnabled) "Enabled" else "Muted"
                        } else {
                            "Only Active strategies send alerts"
                        },
                        color = TextMuted,
                        style = MaterialTheme.typography.bodySmall,
                    )
                    if (strategy.state == "Shadow") {
                        Text("Shadow never pushes", color = ShadowViolet, style = MaterialTheme.typography.bodySmall)
                    }
                }
                Switch(
                    checked = strategy.alertPushEnabled,
                    enabled = StrategyRules.canToggleAlerts(strategy.state),
                    onCheckedChange = onAlerts,
                )
            }
        }
    }
}

@Composable
private fun GateSummary(evidence: StrategyEvidence) {
    Text(
        "Trades ${evidence.trades ?: "-"}  -  avg R ${metric(evidence.averageNetR, 3)}  -  PF ${metric(evidence.profitFactor, 2)}",
        color = TextMuted,
        style = MaterialTheme.typography.bodySmall,
    )
    Text(
        "Null test: ${when (evidence.nullTestResult) { true -> "Pass"; false -> "Fail"; null -> "Pending" }}",
        color = TextMuted,
        style = MaterialTheme.typography.bodySmall,
    )
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun StrategyDetailSheet(
    detail: StrategyDetail,
    onDismiss: () -> Unit,
    onWrite: (StrategyWriteAction) -> Unit,
) {
    ModalBottomSheet(onDismissRequest = onDismiss, containerColor = CardColor) {
        Column(
            Modifier.fillMaxWidth().verticalScroll(rememberScrollState()).padding(20.dp),
            verticalArrangement = Arrangement.spacedBy(14.dp),
        ) {
            Text(detail.name, style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
            Text("${detail.id} - ${detail.state}", color = stateColor(detail.state))
            Text("Definition in words", fontWeight = FontWeight.Bold)
            Text("Entry: ${detail.definitionWords.entry.ifBlank { "Not described" }}", color = TextMuted)
            Text("Exit: ${detail.definitionWords.exit.ifBlank { "Configured exit rules" }}", color = TextMuted)
            Text("${detail.side} - ${detail.timeframes.joinToString(" - ")}", color = TextMuted)
            Text("Version history", fontWeight = FontWeight.Bold)
            detail.versions.forEach {
                Text("v${it.version} - ${it.state} - ${it.definitionSha256.take(12)}", color = TextMuted)
            }
            Text("Gate rows", fontWeight = FontWeight.Bold)
            if (detail.gateRows.isEmpty()) Text("No gate rows recorded.", color = TextMuted)
            detail.gateRows.forEach {
                Text(
                    "${it.timeframe} - ${it.metrics.tradeCount ?: 0} trades - R ${metric(it.metrics.averageNetR, 3)} - PF ${metric(it.metrics.profitFactor, 2)}",
                    color = TextMuted,
                )
            }
            Text("Paper results", fontWeight = FontWeight.Bold)
            Text(
                "${detail.paper.closed} closed - avg R ${metric(detail.paper.averageRMultiple, 3)} - avg net ${metric(detail.paper.averageNetReturnPct, 2)}%",
                color = TextMuted,
            )
            detail.recommendation?.takeIf { it.changesState }?.let { recommendation ->
                Button(
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                    onClick = {
                        onWrite(
                            StrategyWriteAction(
                                StrategyWriteKind.RECOMMENDATION,
                                detail.id,
                                "${recommendation.badge} ${detail.name} to ${recommendation.targetState}",
                                targetState = recommendation.targetState,
                            ),
                        )
                    },
                ) { Text(recommendation.badge) }
            }
            if (detail.state in setOf("Shadow", "Active")) {
                OutlinedButton(
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                    onClick = {
                        onWrite(
                            StrategyWriteAction(
                                StrategyWriteKind.STATE,
                                detail.id,
                                "Pause ${detail.name}",
                                targetState = "Paused",
                            ),
                        )
                    },
                ) { Text("Pause") }
            }
            if (detail.state != "Retired") {
                OutlinedButton(
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                    onClick = {
                        onWrite(
                            StrategyWriteAction(
                                StrategyWriteKind.STATE,
                                detail.id,
                                "Retire ${detail.name}",
                                targetState = "Retired",
                            ),
                        )
                    },
                ) { Text("Retire", color = ShortColor) }
            }
            Text("All lifecycle changes take effect from the next candle.", color = Amber)
            Spacer(Modifier.height(20.dp))
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun StrategyConfirmationSheet(
    action: StrategyWriteAction,
    controller: StrategyController,
    onDismiss: () -> Unit,
    onCompleted: () -> Unit,
) {
    var reason by remember(action) { mutableStateOf("") }
    var pending by remember(action) { mutableStateOf<PendingConfirmation?>(null) }
    var remaining by remember(action) { mutableLongStateOf(120) }
    var message by remember(action) { mutableStateOf("") }
    var busy by remember(action) { mutableStateOf(false) }
    val requestTap = remember(action) { ConfirmationTapSession() }
    val confirmTap = remember(action) { ConfirmationTapSession() }
    val scope = rememberCoroutineScope()

    LaunchedEffect(pending) {
        val value = pending ?: return@LaunchedEffect
        val countdown = controller.countdown(value)
        while (!countdown.isExpired(Instant.now())) {
            remaining = countdown.remainingSeconds(Instant.now())
            delay(1_000)
        }
        remaining = 0
        message = "Expired - request again"
    }

    ModalBottomSheet(onDismissRequest = onDismiss, containerColor = CardColor) {
        Column(
            Modifier.fillMaxWidth().padding(20.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Text("Confirm owner action", style = MaterialTheme.typography.headlineSmall)
            Text(action.description, color = TextPrimary)
            Text("This will change the strategy from the next candle.", color = Amber)
            OutlinedTextField(
                value = reason,
                onValueChange = { reason = it },
                enabled = pending == null,
                modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                label = { Text("Reason (required)") },
                supportingText = { Text("At least 3 characters; stored in the audit trail") },
            )
            pending?.let {
                Text("%d:%02d remaining".format(remaining / 60, remaining % 60), color = Amber)
            }
            if (message.isNotBlank()) Text(message, color = if (remaining > 0) TextMuted else ShortColor)
            if (pending == null) {
                Button(
                    enabled = StrategyRules.isReasonValid(reason) && !busy,
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                    onClick = {
                        busy = true
                        scope.launch {
                            runCatching { controller.request(action, reason, requestTap.idempotencyKey()) }
                                .onSuccess {
                                    pending = it
                                    message = "Review the change, then confirm within 2:00."
                                }
                                .onFailure { message = it.message ?: "Request failed" }
                            busy = false
                        }
                    },
                ) { Text("Create pending confirmation") }
            } else {
                Button(
                    enabled = remaining > 0 && !busy,
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                    onClick = {
                        val value = pending ?: return@Button
                        busy = true
                        scope.launch {
                            runCatching { controller.confirm(value, confirmTap.idempotencyKey()) }
                                .onSuccess { onCompleted() }
                                .onFailure { message = it.message ?: "Confirmation failed" }
                            busy = false
                        }
                    },
                ) { Text("Confirm now") }
            }
            OutlinedButton(
                modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                onClick = onDismiss,
            ) { Text("Cancel") }
            Spacer(Modifier.height(12.dp))
        }
    }
}

@Composable
private fun strategyChipColors(selected: Color = Accent) = FilterChipDefaults.filterChipColors(
    containerColor = CardColor,
    labelColor = TextMuted,
    selectedContainerColor = selected.copy(alpha = 0.18f),
    selectedLabelColor = selected,
)

private fun stateColor(state: String): Color = when (state) {
    "Active" -> LongColor
    "Shadow" -> ShadowViolet
    "Paused", "Retired" -> Amber
    else -> TextPrimary
}

private fun badgeColor(badge: String): Color = when (badge) {
    "Promote" -> LongColor
    "Pause", "Retire" -> Amber
    else -> TextMuted
}

private fun metric(value: Double?, digits: Int): String =
    value?.let { String.format(Locale.US, "%.${digits}f", it) } ?: "-"
