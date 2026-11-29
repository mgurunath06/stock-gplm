package com.jaitralabs.stockgplm

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.sizeIn
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.NavigationBarItemDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp

private val Background = Color(0xFF070B14)
private val Card = Color(0xFF0E1424)
private val Border = Color(0xFF1C2640)
private val TextPrimary = Color(0xFFE6EBF5)
private val TextMuted = Color(0xFF93A0B8)
private val Accent = Color(0xFF4C8DFF)
val LongColor = Color(0xFF2BD4A4)
val ShortColor = Color(0xFFFF6B6B)
val ShadowViolet = Color(0xFFB9A6FF)
val Amber = Color(0xFFFFC46B)

private val StockColors = darkColorScheme(
    primary = Accent,
    secondary = LongColor,
    tertiary = ShadowViolet,
    background = Background,
    surface = Card,
    surfaceVariant = Border,
    onPrimary = TextPrimary,
    onSecondary = Background,
    onTertiary = Background,
    onBackground = TextPrimary,
    onSurface = TextPrimary,
    onSurfaceVariant = TextMuted,
    error = ShortColor,
    onError = Background,
)

private enum class AppTab(val label: String) {
    Today("Today"),
    Stocks("Stocks"),
    Strategies("Strategies"),
    Health("Health"),
}

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            StockGplmTheme { AppShell() }
        }
    }
}

@Composable
private fun StockGplmTheme(content: @Composable () -> Unit) {
    MaterialTheme(colorScheme = StockColors, content = content)
}

@Composable
private fun AppShell() {
    var selectedIndex by remember { mutableIntStateOf(0) }
    val tabs = AppTab.entries

    Scaffold(
        containerColor = Background,
        bottomBar = {
            NavigationBar(containerColor = Card) {
                tabs.forEachIndexed { index, tab ->
                    NavigationBarItem(
                        modifier = Modifier.sizeIn(minWidth = 44.dp, minHeight = 44.dp),
                        selected = selectedIndex == index,
                        onClick = { selectedIndex = index },
                        icon = { Text(tab.label.take(1)) },
                        label = { Text(tab.label) },
                        colors = NavigationBarItemDefaults.colors(
                            selectedIconColor = Accent,
                            selectedTextColor = TextPrimary,
                            indicatorColor = Border,
                            unselectedIconColor = TextMuted,
                            unselectedTextColor = TextMuted,
                        ),
                    )
                }
            }
        },
    ) { padding ->
        PlaceholderScreen(
            title = tabs[selectedIndex].label,
            modifier = Modifier.padding(padding),
        )
    }
}

@Composable
private fun PlaceholderScreen(title: String, modifier: Modifier = Modifier) {
    Box(
        modifier = modifier
            .fillMaxSize()
            .background(Background),
        contentAlignment = Alignment.Center,
    ) {
        Text(text = title, color = TextPrimary, style = MaterialTheme.typography.headlineMedium)
    }
}

