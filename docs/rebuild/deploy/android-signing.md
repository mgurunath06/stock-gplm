# Android release signing

Keep the release keystore outside this repository. A suitable primary location is
`H:\Guru\Secrets\StockGLPM\stock-gplm-release.jks`; keep a second copy on an encrypted offline drive.
The keystore and its passwords are required for every future update, so losing either prevents updates
to the same installed app.

## Create the owner's release key

Run in PowerShell with JDK 21:

```powershell
& 'H:\Guru\Learning\AndroidStudio\jbr\bin\keytool.exe' -genkeypair -v -keystore 'H:\Guru\Secrets\StockGLPM\stock-gplm-release.jks' -alias stock-gplm -keyalg RSA -keysize 4096 -validity 10000
```

Enter the store and key passwords only at the prompts. Do not place them in shell history or the repository.
For a local signed build, either set `GPLM_KEYSTORE`, `GPLM_KEYSTORE_PASSWORD`, `GPLM_KEY_ALIAS`, and
`GPLM_KEY_PASSWORD` in the process environment, or create the ignored `android/keystore.properties`:

```properties
storeFile=H:\\Guru\\Secrets\\StockGLPM\\stock-gplm-release.jks
storePassword=<owner enters locally>
keyAlias=stock-gplm
keyPassword=<owner enters locally>
```

Without all four values, `assembleRelease` deliberately produces an unsigned APK and reports that signing
was not configured.

## Configure GitHub Actions

Encode the keystore locally without printing it:

```powershell
$bytes = [IO.File]::ReadAllBytes('H:\Guru\Secrets\StockGLPM\stock-gplm-release.jks')
[Convert]::ToBase64String($bytes) | Set-Clipboard
Remove-Variable bytes
```

In the GitHub repository, open **Settings > Secrets and variables > Actions** and add these four repository
secrets:

- `ANDROID_KEYSTORE_B64`: the base64 value copied above
- `ANDROID_KEYSTORE_PASSWORD`: the store password
- `ANDROID_KEY_ALIAS`: `stock-gplm`
- `ANDROID_KEY_PASSWORD`: the key password

The workflow decodes the keystore only into the runner's temporary directory and never prints any secret.

