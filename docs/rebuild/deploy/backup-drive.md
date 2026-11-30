# Backup to Google Drive

Run these steps on the PC, in this order. Do not enable Oracle deletion until the final check passes.

1. Install 7-Zip:

   ```powershell
   winget install --id 7zip.7zip --exact
   ```

2. Measure the backup and record the reported byte count:

   ```powershell
   gplm backup --dry-run
   ```

3. Install rclone:

   ```powershell
   winget install --id Rclone.Rclone --exact
   ```

4. Configure Google Drive in the browser. Name the remote `gdrive`:

   ```powershell
   rclone config
   ```

   Run this as the same Windows service account that runs Stock GPLM, so that account owns and can read the rclone config file.

5. Store the archive password in Windows Credential Manager for that service account. Replace the placeholders; do not save the completed command in a script or log:

   ```powershell
   cmdkey /generic:stock-gplm-backup /user:stock-gplm /pass:<archive-password>
   ```

6. Create and verify the local per-session archives, then upload only verified archives and manifests:

   ```powershell
   gplm backup
   gplm backup --upload
   ```

7. Prove that Drive has enough free space and that every upload-ledger archive and manifest is present with the expected size:

   ```powershell
   gplm backup --check-remote
   ```

8. Only after the command reports `"ok": true`, enable backup-gated deletion for the account that runs the cloud-retention worker and restart that worker:

   ```powershell
   setx GPLM_BACKUP_GATED_DELETION 1
   ```

Deletion remains paused by default. Each session still needs a matching verified PC transfer receipt, a valid local archive, a matching upload-ledger entry, and a successful remote confirmation.
