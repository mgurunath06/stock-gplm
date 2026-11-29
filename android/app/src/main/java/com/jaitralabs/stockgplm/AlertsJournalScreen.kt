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
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.launch
import java.time.Instant
import java.util.Locale

enum class HistoryTab { ALERTS, JOURNAL }

@Composable
fun AlertsJournalScreen(
    repository: StockRepository,
    controller: JournalController,
    initialTab: HistoryTab,
    onBack: () -> Unit,
    onOpenStock: (String) -> Unit,
    modifier: Modifier = Modifier,
) {
    val viewModel = remember { AlertJournalViewModel() }
    var selectedTab by remember(initialTab) { mutableStateOf(initialTab) }
    var filters by remember { mutableStateOf(AlertFilters()) }
    var alerts by remember { mutableStateOf(emptyList<AlertHistoryRow>()) }
    var nextCursor by remember { mutableStateOf<String?>(null) }
    var requestedCursor by remember { mutableStateOf<String?>(null) }
    var hasMore by remember { mutableStateOf(false) }
    var journal by remember { mutableStateOf(JournalPayload()) }
    var offlineLabel by remember { mutableStateOf<String?>(null) }
    var error by remember { mutableStateOf<String?>(null) }
    var editing by remember { mutableStateOf<JournalTrade?>(null) }
    var journalReload by remember { mutableIntStateOf(0) }

    LaunchedEffect(repository, filters, requestedCursor) {
        repository.alerts(filters, requestedCursor).collectLatest { state ->
            offlineLabel = state.status
            state.payload?.let { payload ->
                runCatching { viewModel.alerts(payload) }
                    .onSuccess { page ->
                        alerts = if (requestedCursor == null) page.alerts else AlertPaging.merge(alerts, page.alerts)
                        nextCursor = page.nextCursor
                        hasMore = page.hasMore
                        error = null
                    }
                    .onFailure { error = it.message ?: "Could not read alerts" }
            }
        }
    }
    LaunchedEffect(repository, selectedTab, journalReload) {
        if (selectedTab != HistoryTab.JOURNAL) return@LaunchedEffect
        repository.journal().collectLatest { state ->
            offlineLabel = state.status
            state.payload?.let { payload ->
                runCatching { viewModel.journal(payload) }
                    .onSuccess { journal = it; error = null }
                    .onFailure { error = it.message ?: "Could not read journal" }
            }
        }
    }

    editing?.let { trade ->
        JournalNoteSheet(
            trade = trade,
            controller = controller,
            onDismiss = { editing = null },
            onSaved = {
                editing = null
                journalReload += 1
            },
        )
    }

    Column(modifier.fillMaxSize().background(Background)) {
        Row(
            Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            TextButton(modifier = Modifier.sizeIn(minHeight = 44.dp), onClick = onBack) { Text("Back") }
            HistoryTab.entries.forEach { tab ->
                FilterChip(
                    selected = selectedTab == tab,
                    onClick = { selectedTab = tab },
                    label = { Text(if (tab == HistoryTab.ALERTS) "Alerts history" else "Trade journal") },
                    modifier = Modifier.sizeIn(minHeight = 44.dp),
                )
            }
        }
        offlineLabel?.let { Text(it, color = Amber, modifier = Modifier.padding(horizontal = 16.dp)) }
        error?.let { Text(it, color = ShortColor, modifier = Modifier.padding(horizontal = 16.dp)) }
        if (selectedTab == HistoryTab.ALERTS) {
            AlertsList(
                rows = alerts,
                filters = filters,
                hasMore = hasMore,
                onFilters = {
                    filters = it
                    alerts = emptyList()
                    requestedCursor = null
                },
                onLoadMore = { requestedCursor = nextCursor },
                onOpenStock = onOpenStock,
                modifier = Modifier.weight(1f),
            )
        } else {
            JournalList(
                payload = journal,
                viewModel = viewModel,
                onOpenStock = onOpenStock,
                onEditNote = { editing = it },
                modifier = Modifier.weight(1f),
            )
        }
    }
}

@Composable
private fun AlertsList(
    rows: List<AlertHistoryRow>,
    filters: AlertFilters,
    hasMore: Boolean,
    onFilters: (AlertFilters) -> Unit,
    onLoadMore: () -> Unit,
    onOpenStock: (String) -> Unit,
    modifier: Modifier,
) {
    LazyColumn(modifier.padding(horizontal = 16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        item {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    listOf(null, AlertKind.SIGNAL, AlertKind.DRIFT, AlertKind.SYSTEM).forEach { kind ->
                        FilterChip(
                            selected = filters.kind == kind,
                            onClick = { onFilters(filters.copy(kind = kind)) },
                            label = { Text(kind?.wireValue?.replaceFirstChar(Char::uppercase) ?: "All") },
                            modifier = Modifier.sizeIn(minHeight = 44.dp),
                        )
                    }
                }
                OutlinedTextField(
                    value = filters.strategy,
                    onValueChange = { onFilters(filters.copy(strategy = it)) },
                    label = { Text("Strategy") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                )
                OutlinedTextField(
                    value = filters.symbol,
                    onValueChange = { onFilters(filters.copy(symbol = it.uppercase())) },
                    label = { Text("Symbol") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                )
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedTextField(
                        value = filters.from,
                        onValueChange = { onFilters(filters.copy(from = it)) },
                        label = { Text("From YYYY-MM-DD") },
                        singleLine = true,
                        modifier = Modifier.weight(1f).sizeIn(minHeight = 44.dp),
                    )
                    OutlinedTextField(
                        value = filters.to,
                        onValueChange = { onFilters(filters.copy(to = it)) },
                        label = { Text("To YYYY-MM-DD") },
                        singleLine = true,
                        modifier = Modifier.weight(1f).sizeIn(minHeight = 44.dp),
                    )
                }
            }
        }
        items(rows, key = AlertHistoryRow::id) { row -> AlertRow(row, onOpenStock) }
        if (rows.isEmpty()) item { Text("No alerts match these filters.", color = TextMuted) }
        if (hasMore) item {
            OutlinedButton(
                modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                onClick = onLoadMore,
            ) { Text("Load older alerts") }
        }
        item { Spacer(Modifier.height(8.dp)) }
    }
}

@Composable
private fun AlertRow(row: AlertHistoryRow, onOpenStock: (String) -> Unit) {
    val sideColor = if (row.side.equals("Short", true)) ShortColor else LongColor
    Card(
        modifier = Modifier.fillMaxWidth().clickable(enabled = row.symbol.isNotBlank()) { onOpenStock(row.symbol) },
        colors = CardDefaults.cardColors(containerColor = CardColor),
        border = BorderStroke(1.dp, Border),
    ) {
        Column(Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(5.dp)) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Text("${row.symbol}  ${row.sideArrow}", color = sideColor, fontWeight = FontWeight.Bold)
                row.marker?.let { Text(it, color = ShadowViolet, fontWeight = FontWeight.Bold) }
            }
            Text("${row.strategy} · ${row.timeframe} · ${row.time}", color = TextMuted)
            Text("Entry ${price(row.entry)} · Stop ${price(row.stop)} · Target ${price(row.target)}")
            row.outcome?.let { Text("${it.replace('_', ' ')} · net R ${number(row.netR)}", color = outcomeColor(it)) }
        }
    }
}

@Composable
private fun JournalList(
    payload: JournalPayload,
    viewModel: AlertJournalViewModel,
    onOpenStock: (String) -> Unit,
    onEditNote: (JournalTrade) -> Unit,
    modifier: Modifier,
) {
    LazyColumn(modifier.padding(horizontal = 16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        item { WeeklySummaryCard(payload.weeklySummary) }
        items(payload.journal, key = JournalTrade::signalId) { trade ->
            Card(
                colors = CardDefaults.cardColors(containerColor = CardColor),
                border = BorderStroke(1.dp, Border),
                modifier = Modifier.fillMaxWidth(),
            ) {
                Column(Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    Text(
                        "${trade.symbol}  ${if (trade.side.equals("Short", true)) "SHORT ↓" else "LONG ↑"}",
                        color = if (trade.side.equals("Short", true)) ShortColor else LongColor,
                        fontWeight = FontWeight.Bold,
                        modifier = Modifier.clickable { onOpenStock(trade.symbol) },
                    )
                    Text("${trade.strategy} · ${trade.timeframe}", color = TextMuted)
                    Text("Entry ${price(trade.entry)} · Exit ${price(trade.exit)} · net R ${number(trade.netR)}")
                    Text("Holding ${viewModel.holdingLabel(trade.holdingSeconds)}", color = TextMuted)
                    Text(trade.note.ifBlank { "No owner note" }, color = TextMuted)
                    OutlinedButton(
                        modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                        onClick = { onEditNote(trade) },
                    ) { Text(if (trade.note.isBlank()) "Add note" else "Edit note") }
                }
            }
        }
        if (payload.journal.isEmpty()) item { Text("No Taken trades yet.", color = TextMuted) }
        item { Spacer(Modifier.height(8.dp)) }
    }
}

@Composable
private fun WeeklySummaryCard(summary: WeeklySummary) {
    Card(
        modifier = Modifier.fillMaxWidth(),
        colors = CardDefaults.cardColors(containerColor = CardColor),
        border = BorderStroke(1.dp, Border),
    ) {
        Column(Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Text("This week", fontWeight = FontWeight.Bold)
            Text("${summary.trades} trades · win rate ${percent(summary.winRate)} · average net R ${number(summary.averageNetR)}")
            Text("Best ${number(summary.bestNetR)} · worst ${number(summary.worstNetR)}", color = TextMuted)
        }
    }
}

@Composable
@OptIn(ExperimentalMaterial3Api::class)
private fun JournalNoteSheet(
    trade: JournalTrade,
    controller: JournalController,
    onDismiss: () -> Unit,
    onSaved: () -> Unit,
) {
    var note by remember(trade) { mutableStateOf(trade.note) }
    var pending by remember(trade) { mutableStateOf<PendingConfirmation?>(null) }
    var remaining by remember(trade) { mutableLongStateOf(120) }
    var message by remember(trade) { mutableStateOf("") }
    var busy by remember(trade) { mutableStateOf(false) }
    val requestTap = remember(trade) { ConfirmationTapSession() }
    val confirmTap = remember(trade) { ConfirmationTapSession() }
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
        Column(Modifier.fillMaxWidth().padding(20.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
            Text("Owner note · ${trade.symbol}", style = MaterialTheme.typography.headlineSmall)
            Text("No reason is required. The confirmed write is audited.", color = TextMuted)
            OutlinedTextField(
                value = note,
                onValueChange = { if (it.length <= 2_000) note = it },
                enabled = pending == null,
                label = { Text("Note") },
                minLines = 3,
                modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 96.dp),
            )
            pending?.let { Text("%d:%02d remaining".format(remaining / 60, remaining % 60), color = Amber) }
            if (message.isNotBlank()) Text(message, color = if (remaining > 0) TextMuted else ShortColor)
            if (pending == null) {
                Button(
                    enabled = !busy,
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                    onClick = {
                        busy = true
                        scope.launch {
                            runCatching { controller.requestNote(trade.signalId, note, requestTap.idempotencyKey()) }
                                .onSuccess { pending = it; message = "Review, then confirm within 2:00." }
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
                                .onSuccess { onSaved() }
                                .onFailure { message = it.message ?: "Confirmation failed" }
                            busy = false
                        }
                    },
                ) { Text("Confirm note") }
            }
            OutlinedButton(
                modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                onClick = onDismiss,
            ) { Text("Cancel") }
        }
    }
}

private fun price(value: Double?): String = value?.let { String.format(Locale.US, "%.2f", it) } ?: "-"
private fun number(value: Double?): String = value?.let { String.format(Locale.US, "%.2f", it) } ?: "-"
private fun percent(value: Double?): String = value?.let { String.format(Locale.US, "%.0f%%", it * 100) } ?: "-"
private fun outcomeColor(outcome: String): Color = if (outcome == "target") LongColor else ShortColor
