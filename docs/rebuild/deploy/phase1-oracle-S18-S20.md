# Phase 1 install on Oracle, part 2: readiness, ntfy and watchdog (S18-S20)

Run after part 1 (`phase1-oracle-S15-S17.md`). Nothing here has been run by Claude or Codex.

## 1. Open the HTTPS ports (once)

- Oracle console -> the instance's VCN -> security list: add ingress rules for TCP 80 and TCP 443 from 0.0.0.0/0.
- On the instance (this image uses iptables; its INPUT chain ends with a REJECT rule):

```bash
sudo iptables -I INPUT 5 -p tcp --dport 80 -m state --state NEW -j ACCEPT
sudo iptables -I INPUT 5 -p tcp --dport 443 -m state --state NEW -j ACCEPT
sudo netfilter-persistent save
```

## 2. Copy the files from the PC

```powershell
cd H:\Guru\Learning\StockGLPM\app
git switch rebuild/p1
scp -r deploy/oracle/ntfy sne-cloud:~/gplm-live/staging/
scp deploy/oracle/live/readiness.py deploy/oracle/live/watchdog.py sne-cloud:~/gplm-live/
scp deploy/oracle/live/systemd/gplm-watchdog.service deploy/oracle/live/systemd/gplm-collector.service sne-cloud:~/gplm-live/staging/systemd/
scp deploy/oracle/live/live_collector.py sne-cloud:~/gplm-live/   # S18: exits 78 on a rejected token
```

## 3. Install ntfy and Caddy, create the users

```bash
cd ~/gplm-live/staging/ntfy
chmod +x install.sh
sudo ./install.sh     # prints the PC, phone and watchdog tokens ONCE: keep them in your password manager
```

Check that an unauthenticated publish is refused (expect 403):

```bash
curl -s -o /dev/null -w '%{http_code}\n' -d test https://130-210-5-183.sslip.io/gplm-alerts
```

## 4. Install the watchdog and the updated collector unit

```bash
sudo install -m 0644 ~/gplm-live/staging/systemd/gplm-collector.service /etc/systemd/system/gplm-collector.service
sudo install -m 0644 ~/gplm-live/staging/systemd/gplm-watchdog.service /etc/systemd/system/gplm-watchdog.service
sudo systemctl daemon-reload
sudo systemctl enable --now gplm-watchdog.service
systemctl status gplm-watchdog --no-pager
```

## 5. PC and phone

- On the PC create `%APPDATA%\stock-gplm\ntfy.env`:

```
GPLM_NTFY_URL=https://130-210-5-183.sslip.io
GPLM_NTFY_TOKEN=<the PC token>
```

- Phone: install ntfy from the Play Store, add the server `https://130-210-5-183.sslip.io` with the phone token, subscribe to `gplm-alerts` and `gplm-system`.

## 6. First trading day

```bash
python3 ~/gplm-live/readiness.py --once
cat ~/gplm-live/data/$(date +%F)/readiness.json
```

Expect SERVICE_UP, AUTHENTICATED and SUBSCRIBED green by 08:45 and FIRST_DATA_RECEIVED by 09:16. Stop the live lab for 4 minutes during market hours once to see the "PC silent" and "PC back" alerts on the phone.

## Roll back

```bash
sudo systemctl disable --now gplm-watchdog.service
sudo systemctl disable --now ntfy caddy
```
