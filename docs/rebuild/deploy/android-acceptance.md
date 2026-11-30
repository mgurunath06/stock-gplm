# Android real-device acceptance (Gate 4)

Run this checklist on the owner's phone on **two trading days**. Keep Wi-Fi off for every item that says
office mobile data. Mark the matching item in the app's hidden checklist too: **Health > About**, then
long-press the version text. The app stores those results only on the phone and can share a plain-text report.

Use a release APK when the signing key exists. Until then, the debug APK is acceptable for this gate.

## Install and connect

From PowerShell in the repository, install by USB/adb:

```powershell
adb devices
adb install -r .\android\app\build\outputs\apk\release\app-release.apk
```

If the release APK is unsigned or no release keystore exists yet, use:

```powershell
adb install -r .\android\app\build\outputs\apk\debug\app-debug.apk
```

Alternatively, copy the chosen APK to the phone, open it in Files, allow installation from that source when
Android asks, and install it. On the PC, open the Stock GPLM Health page and create a pairing QR. On the phone,
join the same tailnet, open Stock GPLM, scan the QR, and pair.

In **Health > Phone alerts**, keep the server as `https://130-210-5-183.sslip.io`, enter the phone reader token,
and save. To send the acceptance test alert from the PC, run this exact PowerShell command while
`%APPDATA%\stock-gplm\ntfy.env` contains the PC publisher token:

```powershell
$ntfy = Get-Content -LiteralPath "$env:APPDATA\stock-gplm\ntfy.env" -Raw | ConvertFrom-StringData
$close = (Get-Date).ToUniversalTime().ToString('o')
$body = @{ topic = 'gplm-alerts'; title = 'ACCEPTANCE LONG 1m'; message = "candle close: $close"; tags = @('signal'); extras = @{ kind = 'signal'; symbol = 'ACCEPTANCE'; strategy_id = 'acceptance-test'; signal_id = 'acceptance-test' } } | ConvertTo-Json -Depth 4 -Compress
Invoke-RestMethod -Method Post -Uri 'https://130-210-5-183.sslip.io/' -Headers @{ Authorization = "Bearer $($ntfy.GPLM_NTFY_TOKEN)" } -ContentType 'application/json' -Body $body
```

The hidden Acceptance screen automatically records the latency item when this message arrives. Compare the
`candle close` time printed in the notification message with the phone notification arrival time; record both
times and the measured difference in the report.

## Two-day checklist

<!-- acceptance-id: install -->
- [ ] **Install the app.** Expected: the release APK installs and opens; use the debug APK only when no release key exists yet.

<!-- acceptance-id: pair -->
- [ ] **Pair over Tailscale.** Expected: scanning the PC QR opens Today and stores the private pairing.

<!-- acceptance-id: ntfy-test -->
- [ ] **Connect ntfy and receive a test alert.** Expected: the private server accepts the phone reader token and the exact PC command above produces a phone alert.

Turn Wi-Fi off and leave the phone on office mobile data for the next seven checks.

<!-- acceptance-id: today-mobile -->
- [ ] **Today on office mobile data.** Expected: Today loads its readiness and signal summary.

<!-- acceptance-id: stocks-mobile -->
- [ ] **Stocks on office mobile data.** Expected: the full live universe loads and can be searched.

<!-- acceptance-id: stock-mobile -->
- [ ] **Stock on office mobile data.** Expected: one stock detail page and its chart load.

<!-- acceptance-id: strategies-mobile -->
- [ ] **Strategies on office mobile data.** Expected: strategy rows and one strategy detail load.

<!-- acceptance-id: health-mobile -->
- [ ] **Health on office mobile data.** Expected: readiness, processes, storage, and paired devices load.

<!-- acceptance-id: alerts-mobile -->
- [ ] **Alerts on office mobile data.** Expected: pushed and Shadow alert history loads.

<!-- acceptance-id: journal-mobile -->
- [ ] **Journal on office mobile data.** Expected: taken-trade journal history loads.

<!-- acceptance-id: alert-latency -->
- [ ] **G4 alert latency.** Expected: the alert arrives no more than 60 seconds after candle close. Record candle-close time, phone notification time, and the difference; do not pass this item from a subjective estimate.

Use suitable signal and drift test notifications for each action below.

<!-- acceptance-id: action-open-chart -->
- [ ] **Notification action: Open chart.** Expected: the matching stock chart opens.

<!-- acceptance-id: action-snooze -->
- [ ] **Notification action: Snooze.** Expected: the notification clears and matching alerts stay snoozed for 30 minutes.

<!-- acceptance-id: action-taken -->
- [ ] **Notification action: Taken and confirm.** Expected: the two-minute confirmation completes once and the trade appears in Journal.

<!-- acceptance-id: action-keep-paused -->
- [ ] **Notification action: Keep paused.** Expected: confirmation keeps the drift decision paused.

<!-- acceptance-id: action-resume -->
- [ ] **Notification action: Resume and confirm.** Expected: confirmation resumes an eligible drift decision.

<!-- acceptance-id: battery-saver -->
- [ ] **Battery saver.** Expected: with Android battery saver on and the screen locked, the PC test alert still arrives.

<!-- acceptance-id: phone-restart -->
- [ ] **Phone restart.** Expected: after reboot, an alert arrives without opening Stock GPLM; the subscriber has returned automatically.

<!-- acceptance-id: killed-app -->
- [ ] **Force-stopped or swiped-away app.** Expected: the WorkManager fallback delivers an alert within 15 minutes, and opening the app resumes the foreground subscriber service.

<!-- acceptance-id: offline-cache -->
- [ ] **Offline open.** Expected: in airplane mode, Today, Stocks/Stock, Strategies, and Health show cached data with the offline label rather than a blank screen.

<!-- acceptance-id: revoke-pc -->
- [ ] **Revoke from the PC.** Expected: revoke this device in the PC Health page; the phone returns to Pair and the old token stops working.

Re-pair before continuing.

<!-- acceptance-id: revoke-phone -->
- [ ] **Revoke this phone on the phone.** Expected: in Health > Paired devices, revoke this phone and confirm; the app returns to Pair and clears its local pairing.

Re-pair before the final live check.

<!-- acceptance-id: pc-silent -->
- [ ] **PC silent alert.** Expected: during market hours, stop the Stock GPLM PC processes long enough for three missed heartbeats; the phone receives one PC silent alert. Restart the PC and verify the back alert too.

<!-- acceptance-id: two-trading-days -->
- [ ] **Repeat for two trading days.** Expected: every item above passes on two separate trading days and both locally exported reports are retained by the owner.

## Gate decision

Do not tag the gate for a partial pass, a late alert, or a one-day run. Only after every box passes on both
trading days, run:

```powershell
git tag gate-4
git push origin gate-4
```
