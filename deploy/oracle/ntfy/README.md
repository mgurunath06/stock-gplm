# Oracle ntfy relay

This installs ntfy and Caddy from their official apt repositories. Caddy obtains and renews the Let's Encrypt certificate for `130-210-5-183.sslip.io`; ntfy listens only on `127.0.0.1:2586` behind Caddy. The installer accepts both Oracle `amd64` and `arm64` instances.

## Owner steps

1. In the Oracle VCN security list, allow inbound TCP 80 and 443 to `130.210.5.183`. On the instance (this Oracle image uses iptables, not UFW; its INPUT chain ends in a REJECT rule), insert the ports before that rule and save: `sudo iptables -I INPUT 5 -p tcp --dport 80 -m state --state NEW -j ACCEPT`, `sudo iptables -I INPUT 5 -p tcp --dport 443 -m state --state NEW -j ACCEPT`, then `sudo netfilter-persistent save`. Port 80 is needed for certificate issuance and HTTPS redirects.
2. Copy this directory to the Oracle instance, SSH as `ubuntu`, then run:

   ```bash
   cd deploy/oracle/ntfy
   chmod +x install.sh
   sudo ./install.sh
   ```

3. Save the PC and phone tokens printed once by the installer. The watchdog token is also printed once, but the installer stores it in `/etc/stock-gplm/watchdog.env` (owner `ubuntu`, mode `0600`); never put that file or any token in Git. On the PC, create `%APPDATA%\stock-gplm\ntfy.env` outside this repository:

   ```text
   GPLM_NTFY_URL=https://130-210-5-183.sslip.io
   GPLM_NTFY_TOKEN=tk_REPLACE_WITH_PC_PUBLISHER_TOKEN
   ```

4. Install the ntfy Android app. Add `https://130-210-5-183.sslip.io` as a custom server using the `phone` user and its reader token, then subscribe to `gplm-alerts` and `gplm-system`.
5. Prove the deny-all default after installation. This unauthenticated publish must return HTTP `403`:

   ```bash
   curl -i -d 'unauthenticated test' https://130-210-5-183.sslip.io/gplm-heartbeat
   ```

6. After the S18 live files are installed in `/home/ubuntu/gplm-live`, install and start the watchdog:

   ```bash
   sudo install -o ubuntu -g ubuntu -m 0755 ../live/watchdog.py /home/ubuntu/gplm-live/watchdog.py
   sudo install -o root -g root -m 0644 ../live/systemd/gplm-watchdog.service /etc/systemd/system/gplm-watchdog.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now gplm-watchdog.service
   ```

The default access is deny-all. The `pc` user can only publish to `gplm-alerts`, `gplm-system` and `gplm-heartbeat`; the `phone` user can only read the first two; and the `watchdog` user can only read `gplm-heartbeat` and publish to `gplm-system`. Cache and attachments are deliberately small.

