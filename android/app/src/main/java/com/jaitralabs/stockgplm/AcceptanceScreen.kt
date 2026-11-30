package com.jaitralabs.stockgplm

import android.content.Intent
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.sizeIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import java.time.Instant

@Composable
fun AcceptanceScreen(onBack: () -> Unit, modifier: Modifier = Modifier) {
    val context = LocalContext.current
    val store = remember(context) { AcceptanceStore(context.applicationContext) }
    val results = remember {
        mutableStateMapOf<String, AcceptanceResult>().apply {
            store.load().forEach { put(it.checkId, it) }
        }
    }

    fun persist(checkId: String, status: AcceptanceStatus, note: String) {
        val model = AcceptanceChecklistModel(results.values)
        val updated = model.record(checkId, status, note, Instant.now())
        results[checkId] = updated
        store.save(model.allResults())
    }

    Column(
        modifier = modifier.fillMaxSize().background(Background)
            .verticalScroll(rememberScrollState()).padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        TextButton(modifier = Modifier.sizeIn(minHeight = 44.dp), onClick = onBack) { Text("Back to Health") }
        Text("Android acceptance", style = MaterialTheme.typography.headlineSmall)
        Text("Results stay only in this app. Complete every item on two trading days.", color = TextMuted)
        val passed = AcceptanceChecklistModel(results.values).gate4Passed()
        Text(
            if (passed) "Gate 4: PASS" else "Gate 4: Pending",
            color = if (passed) LongColor else Amber,
            fontWeight = FontWeight.Bold,
        )

        AcceptanceChecklist.checks.forEachIndexed { index, check ->
            AcceptanceCheckCard(index + 1, check, results[check.id], ::persist)
        }

        Button(
            modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
            onClick = {
                val report = AcceptanceChecklistModel(results.values).report(Instant.now())
                val share = Intent(Intent.ACTION_SEND)
                    .setType("text/plain")
                    .putExtra(Intent.EXTRA_SUBJECT, "Stock GPLM Android acceptance")
                    .putExtra(Intent.EXTRA_TEXT, report)
                context.startActivity(Intent.createChooser(share, "Share acceptance report"))
            },
        ) { Text("Export plain-text report") }
    }
}

@Composable
private fun AcceptanceCheckCard(
    number: Int,
    check: AcceptanceCheck,
    result: AcceptanceResult?,
    onRecord: (String, AcceptanceStatus, String) -> Unit,
) {
    var note by remember(check.id, result?.note) { mutableStateOf(result?.note.orEmpty()) }
    Card(
        modifier = Modifier.fillMaxWidth(),
        colors = CardDefaults.cardColors(containerColor = CardColor),
        border = BorderStroke(1.dp, Border),
        shape = RoundedCornerShape(12.dp),
    ) {
        Column(Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text("$number. ${check.title}", fontWeight = FontWeight.Bold)
            Text(check.expected, color = TextMuted)
            result?.let {
                val color: Color = if (it.status == AcceptanceStatus.PASS) LongColor else ShortColor
                Text("${it.status} - ${it.recordedAt}", color = color)
                it.latencyMillis?.let { latency -> Text("Measured latency: ${latency} ms", color = color) }
            }
            OutlinedTextField(
                value = note,
                onValueChange = { note = it },
                modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                label = { Text("Note") },
                minLines = 2,
            )
            Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                Button(
                    modifier = Modifier.sizeIn(minWidth = 96.dp, minHeight = 44.dp),
                    onClick = { onRecord(check.id, AcceptanceStatus.PASS, note) },
                ) { Text("Pass") }
                OutlinedButton(
                    modifier = Modifier.sizeIn(minWidth = 96.dp, minHeight = 44.dp),
                    onClick = { onRecord(check.id, AcceptanceStatus.FAIL, note) },
                ) { Text("Fail", color = ShortColor) }
            }
        }
    }
}
