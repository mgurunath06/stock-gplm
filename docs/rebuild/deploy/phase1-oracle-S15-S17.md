# Phase 1 install on Oracle: S15 + S16 + S17 together

Run these yourself when you choose to switch Oracle to the stream collector. Nothing here has been run by Claude or Codex. Best time: a non-trading day or after 15:35, so no session is interrupted.

Why together: S15 stops writing `bars.jsonl`; only the S16 reconciler writes it now, and S17's systemd timer starts both at 08:30 on trading days. Installing S15 alone would leave the PC without bars.

## 0. From the PC: copy the files to Oracle

```powershell
cd H:\Guru\Learning\StockGLPM\app
git switch rebuild/p1
scp deploy/oracle/live/live_collector.py deploy/oracle/live/reconcile.py sne-cloud:~/gplm-live/staging/
scp -r deploy/oracle/live/systemd sne-cloud:~/gplm-live/staging/
ssh sne-cloud "mkdir -p ~/gplm-live/config/calendar"
scp config/calendar/nse_2026.json sne-cloud:~/gplm-live/config/calendar/
```

(If `~/gplm-live/staging` does not exist, first run `ssh sne-cloud "mkdir -p ~/gplm-live/staging"`.)

## 1. On Oracle: back up and stop the old collector

```bash
cd ~/gplm-live
stamp=$(date +%Y%m%d-%H%M)
cp live_collector.py live_collector.py.before-phase1-$stamp
~/stock-gplm-venv/bin/python gplm_live_ctl.py stop collector   # the old REST-polling collector
```

## 2. Put the new code in place

```bash
cp staging/live_collector.py staging/reconcile.py ~/gplm-live/
sudo install -d -m 0755 /usr/local/lib/stock-gplm
sudo install -m 0755 staging/systemd/gplm-calendar-gate.py /usr/local/lib/stock-gplm/gplm-calendar-gate.py
for u in gplm-collector.service gplm-reconcile.service gplm-market.target gplm-calendar-gate.service gplm-start.timer; do
  sudo install -m 0644 staging/systemd/$u /etc/systemd/system/$u
done
sudo systemctl daemon-reload
sudo systemctl enable --now gplm-start.timer
```

cloud_sync stays on its existing cron watchdog; nothing changes there.

## 3. Check it

```bash
systemctl list-timers gplm-start.timer --no-pager          # next run 08:30 IST on the next day
sudo systemctl start gplm-calendar-gate.service             # optional dry check now; on a closed day it logs why and does nothing
journalctl -u gplm-calendar-gate -n 20 --no-pager
```

On the next trading day after 09:16:

```bash
systemctl status gplm-collector gplm-reconcile --no-pager
ls -l ~/gplm-live/data/$(date +%F)/                         # raw-ticks.jsonl, raw-bars.jsonl, bars.jsonl growing
tail -n 2 ~/gplm-live/data/$(date +%F)/bars.jsonl           # lines carry "source":"stream"
```

## 4. Roll back (if anything looks wrong)

```bash
sudo systemctl disable --now gplm-start.timer
sudo systemctl stop gplm-market.target
cd ~/gplm-live && cp live_collector.py.before-phase1-<stamp> live_collector.py
~/stock-gplm-venv/bin/python gplm_live_ctl.py start collector
```

The PC side (`cloud_link.py`, `live_lab.py` on `rebuild/p1`) reads both the old and the new `bars.jsonl` format, so rolling Oracle back needs no PC change.
