# Privacy Policy — SpeedForge Browser Extension

**Last Updated:** December 2026

SpeedForge (and its browser extension) operates **100% locally** on your device.

## Data Collection & Storage
- **No external telemetry or analytics:** The extension does not send your browsing history, downloaded URLs, cookies, or personal data to any external server operated by the author.
- **Localhost communication only:** When a download is intercepted (or triggered via the context menu), the extension sends the download URL, filename, `Referer`, `User-Agent`, and applicable site cookies exclusively to your own local SpeedForge daemon running on `http://127.0.0.1` (default port `9742`), authenticated by a locally generated random bearer token.
- **Native Messaging:** Optional Native Messaging (`com.dualdl.host`) communicates strictly with the SpeedForge or SpeedForge Companion executable installed on your own computer to auto-start the local queue daemon and synchronize the local auth token.
- **Companion Installer Download (User-Triggered Only):** On initial setup (`setup.html`), clicking the **"Download SpeedForge Companion (.exe)"** button triggers a standard browser download of `SpeedForgeCompanion-Setup-win64.exe` from the project's official GitHub Releases page. No background downloads or silent executions ever occur.
- **Local Extension Storage:** Extension preferences (daemon port, token, minimum interception size, and excluded domains/extensions) are stored locally in `chrome.storage.local` and never synced to external servers.

## Contact
Project repository: https://github.com/nycure/SpeedForge
