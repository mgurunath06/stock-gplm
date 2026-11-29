package com.jaitralabs.stockgplm

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.detectVerticalDragGestures
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.sizeIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.flow.collectLatest
import java.util.Locale

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun TodayScreen(
    repository: StockRepository,
    onOpenHealth: () -> Unit,
    onOpenStock: (String) -> Unit,
    onOpenAlerts: () -> Unit,
    onOpenJournal: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val reducer = remember { TodayViewModel() }
    var filters by remember { mutableStateOf(TodayFilters()) }
    var state by remember { mutableStateOf(TodayState(refreshing = true)) }
    var latestPayload by remember { mutableStateOf<String?>(null) }
    var latestRepositoryState by remember { mutableStateOf<RepositoryState?>(null) }
    var refreshRequest by remember { mutableIntStateOf(0) }
    var showWatchlists by remember { mutableStateOf(false) }

    fun applyFilters(next: TodayFilters) {
        filters = next
        latestPayload?.let { state = reducer.reduce(it, next, latestRepositoryState) }
    }

    LaunchedEffect(repository, refreshRequest) {
        repository.today().collectLatest { repoState ->
            latestRepositoryState = repoState
            val payload = repoState.payload
            if (payload != null) {
                latestPayload = payload
                state = try {
                    reducer.reduce(payload, filters, repoState)
                } catch (error: Exception) {
                    reducer.failed(state, repoState, error.message ?: "Could not read Today data")
                }
            } else {
                state = state.copy(
                    refreshing = repoState.refreshing,
                    offlineLabel = repoState.status,
                    error = if (repoState.offline) "Today data is not cached yet" else null,
                )
            }
        }
    }

    if (showWatchlists) {
        ModalBottomSheet(
            onDismissRequest = { showWatchlists = false },
            containerColor = CardColor,
        ) {
            Text(
                "Choose watchlist",
                modifier = Modifier.padding(horizontal = 20.dp, vertical = 8.dp),
                color = TextPrimary,
                fontWeight = FontWeight.Bold,
            )
            state.watchlists.forEach { item ->
                TextButton(
                    enabled = item.available,
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                    onClick = {
                        applyFilters(filters.copy(watchlist = item.key))
                        showWatchlists = false
                    },
                ) {
                    Text(
                        if (item.available) item.label else "${item.label} · unavailable",
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }
            Spacer(Modifier.height(16.dp))
        }
    }

    var pullDistance = 0f
    LazyColumn(
        modifier = modifier
            .fillMaxSize()
            .background(Background)
            // pull-to-refresh stays dependency-free and starts a normal cache-first repository load.
            .pointerInput(refreshRequest) {
                detectVerticalDragGestures(
                    onVerticalDrag = { change, distance ->
                        if (distance > 0f) {
                            change.consume()
                            pullDistance += distance
                        }
                    },
                    onDragEnd = {
                        if (pullDistance >= 110f) refreshRequest += 1
                        pullDistance = 0f
                    },
                    onDragCancel = { pullDistance = 0f },
                )
            }
            .padding(horizontal = 16.dp),
        verticalArrangement = Arrangement.spacedBy(14.dp),
    ) {
        item { Spacer(Modifier.height(2.dp)) }
        item {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Column {
                    Text("Today", color = TextPrimary, fontWeight = FontWeight.Bold)
                    Text(state.date.ifBlank { "Local market view" }, color = TextMuted)
                }
                ReadinessPill(state.readinessText, state.readinessTone, onOpenHealth)
            }
        }
        state.offlineLabel?.let { label ->
            item { Text(label, color = Amber) }
        }
        if (state.refreshing) {
            item { Text("Refreshing…", color = TextMuted) }
        }
        item {
            Button(
                modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                onClick = { showWatchlists = true },
            ) {
                val current = state.watchlists.firstOrNull { it.key == filters.watchlist }?.label ?: "Nifty 200"
                Text("Watchlist · $current")
            }
        }
        item {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                OutlinedButton(
                    modifier = Modifier.weight(1f).sizeIn(minHeight = 44.dp),
                    onClick = onOpenAlerts,
                ) { Text("Alerts history") }
                OutlinedButton(
                    modifier = Modifier.weight(1f).sizeIn(minHeight = 44.dp),
                    onClick = onOpenJournal,
                ) { Text("Trade journal") }
            }
        }
        item { IndexCards(state.indices) }
        item { SectorChips(state.sectors) }
        if (state.decisionsCount > 0) {
            item { DecisionsWaitingBanner(state.decisionsCount) }
        }
        item {
            SignalFilterRow(filters) { applyFilters(it) }
        }
        if (state.isEmpty) {
            item {
                EmptySignals {
                    applyFilters(TodayFilters())
                }
            }
        } else {
            item { SectionTitle("Open signals", state.openSignals.size) }
            items(state.openSignals, key = { "open-${it.symbol}-${it.strategy}-${it.time}" }) { signal ->
                SignalCard(signal, onOpenStock)
            }
            if (state.closedSignals.isNotEmpty()) {
                item { SectionTitle("Closed signals", state.closedSignals.size) }
                items(state.closedSignals, key = { "closed-${it.symbol}-${it.strategy}-${it.time}" }) { signal ->
                    SignalCard(signal, onOpenStock)
                }
            }
        }
        state.error?.let { message -> item { Text(message, color = ShortColor) } }
        item { Spacer(Modifier.height(8.dp)) }
    }
}

@Composable
private fun ReadinessPill(text: String, tone: ReadinessTone, onClick: () -> Unit) {
    val color = when (tone) {
        ReadinessTone.GREEN -> LongColor
        ReadinessTone.AMBER -> Amber
        ReadinessTone.RED -> ShortColor
    }
    TextButton(
        modifier = Modifier.sizeIn(minHeight = 44.dp),
        onClick = onClick,
    ) {
        Box(Modifier.size(9.dp).background(color, RoundedCornerShape(50)))
        Spacer(Modifier.size(7.dp))
        Text(text, color = color, maxLines = 1)
    }
}

@Composable
private fun IndexCards(indices: List<IndexItem>) {
    Row(
        modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
        horizontalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        listOf("NIFTY 50", "BANK NIFTY").forEach { name ->
            val item = indices.firstOrNull { it.name == name }
                ?: IndexItem(name, false, null, null, emptyList(), null)
            Card(
                modifier = Modifier.sizeIn(minWidth = 220.dp, minHeight = 150.dp),
                colors = CardDefaults.cardColors(containerColor = CardColor),
                border = BorderStroke(1.dp, Border),
            ) {
                Column(Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    Text(item.name, color = TextMuted)
                    if (!item.available) {
                        Text("Unavailable", color = TextMuted)
                    } else {
                        Text(formatNumber(item.last), color = TextPrimary, fontWeight = FontWeight.Bold)
                        val rising = (item.changePct ?: 0.0) >= 0.0
                        Text(
                            "${if (rising) "↑" else "↓"} ${signed(item.changePct)}% · ${item.trendVsEma20} EMA20",
                            color = if (rising) LongColor else ShortColor,
                        )
                        Sparkline(item.sparkline, if (rising) LongColor else ShortColor)
                    }
                }
            }
        }
    }
}

@Composable
private fun Sparkline(points: List<Double>, color: Color) {
    Canvas(Modifier.fillMaxWidth().height(42.dp)) {
        if (points.size < 2) return@Canvas
        val low = points.min()
        val range = (points.max() - low).takeIf { it > 0.0 } ?: 1.0
        val step = size.width / (points.size - 1)
        points.zipWithNext().forEachIndexed { index, pair ->
            fun y(value: Double) = size.height - (((value - low) / range) * size.height).toFloat()
            drawLine(
                color = color,
                start = Offset(index * step, y(pair.first)),
                end = Offset((index + 1) * step, y(pair.second)),
                strokeWidth = 3f,
                cap = StrokeCap.Round,
            )
        }
    }
}

@Composable
private fun SectorChips(sectors: List<SectorItem>) {
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Text("Sectors", color = TextPrimary, fontWeight = FontWeight.Bold)
        LazyRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            if (sectors.isEmpty()) {
                item { Text("Sector data unavailable", color = TextMuted) }
            } else {
                items(sectors, key = SectorItem::name) { sector ->
                    val up = sector.changePct >= 0.0
                    Card(
                        modifier = Modifier.sizeIn(minHeight = 44.dp),
                        colors = CardDefaults.cardColors(containerColor = CardColor),
                        border = BorderStroke(1.dp, Border),
                    ) {
                        Text(
                            "${sector.name}  ${signed(sector.changePct)}% · ${sector.signalCount}",
                            modifier = Modifier.padding(horizontal = 12.dp, vertical = 12.dp),
                            color = if (up) LongColor else ShortColor,
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun DecisionsWaitingBanner(count: Int) {
    Card(
        modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
        colors = CardDefaults.cardColors(containerColor = Color(0xFF2B2113)),
        border = BorderStroke(1.dp, Amber),
    ) {
        Text(
            "Decisions waiting · $count",
            modifier = Modifier.padding(14.dp),
            color = Amber,
            fontWeight = FontWeight.Bold,
        )
    }
}

@Composable
private fun SignalFilterRow(filters: TodayFilters, onChange: (TodayFilters) -> Unit) {
    // Exactly one horizontally swipeable row owns timeframe and side chips.
    LazyRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        items(TodayFilters.DEFAULT_TIMEFRAMES.toList(), key = { "tf-$it" }) { timeframe ->
            FilterChip(
                modifier = Modifier.sizeIn(minHeight = 44.dp),
                selected = timeframe in filters.timeframes,
                onClick = {
                    val next = filters.timeframes.toMutableSet().apply {
                        if (!add(timeframe)) remove(timeframe)
                    }
                    onChange(filters.copy(timeframes = next))
                },
                label = { Text(timeframe) },
                colors = filterColors(),
            )
        }
        item {
            FilterChip(
                modifier = Modifier.sizeIn(minHeight = 44.dp),
                selected = filters.showLong,
                onClick = { onChange(filters.copy(showLong = !filters.showLong)) },
                label = { Text("↑ Long") },
                colors = filterColors(LongColor),
            )
        }
        item {
            FilterChip(
                modifier = Modifier.sizeIn(minHeight = 44.dp),
                selected = filters.showShort,
                onClick = { onChange(filters.copy(showShort = !filters.showShort)) },
                label = { Text("↓ Short") },
                colors = filterColors(ShortColor),
            )
        }
    }
}

@Composable
private fun filterColors(selected: Color = Accent) = FilterChipDefaults.filterChipColors(
    containerColor = CardColor,
    labelColor = TextMuted,
    selectedContainerColor = selected.copy(alpha = 0.18f),
    selectedLabelColor = selected,
)

@Composable
private fun SectionTitle(title: String, count: Int) {
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
        Text(title, color = TextPrimary, fontWeight = FontWeight.Bold)
        Text(count.toString(), color = TextMuted)
    }
}

@Composable
private fun SignalCard(signal: TodaySignal, onOpenStock: (String) -> Unit) {
    val sideColor = if (signal.side == "Short") ShortColor else LongColor
    Card(
        modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
        colors = CardDefaults.cardColors(containerColor = CardColor),
        border = BorderStroke(1.dp, Border),
        onClick = { onOpenStock(signal.symbol) },
    ) {
        Column(Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(7.dp)) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Text(signal.symbol, color = TextPrimary, fontWeight = FontWeight.Bold)
                Text(
                    "${if (signal.side == "Short") "↓" else "↑"} ${signal.side.uppercase()}",
                    color = sideColor,
                    fontWeight = FontWeight.Bold,
                )
            }
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                Text(signal.strategy, color = TextPrimary)
                if (signal.shadow) Text("Shadow", color = ShadowViolet, fontWeight = FontWeight.Bold)
            }
            Text("${signal.timeframe} · ${clockTime(signal.time)}", color = TextMuted)
            Text(
                "Entry ${formatNumber(signal.entry)}  /  Stop ${formatNumber(signal.stop)}  /  Target ${formatNumber(signal.target)}  /  R ${formatNumber(signal.riskReward)}",
                color = TextPrimary,
            )
            Text(signal.earlierFiresLine, color = TextMuted)
            signal.outcome?.let { outcome ->
                Text("$outcome · net ${signed(signal.netR)} R", color = sideColor, fontWeight = FontWeight.Bold)
            }
        }
    }
}

@Composable
private fun EmptySignals(onReset: () -> Unit) {
    Card(
        modifier = Modifier.fillMaxWidth(),
        colors = CardDefaults.cardColors(containerColor = CardColor),
        border = BorderStroke(1.dp, Border),
    ) {
        Column(
            modifier = Modifier.fillMaxWidth().padding(20.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            Text("No signals match these filters", color = TextMuted)
            Button(modifier = Modifier.sizeIn(minHeight = 44.dp), onClick = onReset) {
                Text("Reset filters")
            }
        }
    }
}

private fun formatNumber(value: Double?): String = value?.let {
    String.format(Locale.US, "%.2f", it)
} ?: "—"

private fun signed(value: Double?): String = value?.let {
    String.format(Locale.US, "%+.2f", it)
} ?: "—"

private fun clockTime(value: String): String = value.substringAfter('T', value).take(5).ifBlank { "—" }
