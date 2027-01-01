# Transsion OTA Prober

An independent Python monitor for Infinix, TECNO and itel OTA offers, created for the Tecno Naman Telegram channel (@tecnonamanupdate).

## What it does

- Queries Google's Android check-in endpoint with configured Android build fingerprints.
- Reads OTA URLs, titles, sizes and changelogs when the server offers an update.
- Attempts bounded HTTP range reads of ZIP metadata. It marks packages with source-build constraints as incremental; other packages are unknown until verified.
- Saves discovered records in `data/updates.json` and advances device fingerprints only when matching target metadata is available.
- Runs hourly via GitHub Actions. No firmware or proprietary apps are stored here.
- Sends at most ten new Telegram notifications per run, avoids duplicates by device/region/URL, and skips titles already in the existing user's notification history.

## Device coverage

`configs/devices.json` contains the observed device-region fingerprints, including Infinix HOT 70 X6895B OP. Sources are identified per entry. The list is a set of known probe targets, not a guarantee that Google offers updates for every device or that all models ever released are present. Unresolved device identifiers are listed separately.

## Run

Python 3.10 or newer. No third-party runtime dependencies.

```sh
python -m unittest discover -s tests -v
python checkota.py --device X6895B --region OP --dry-run --skip-telegram
python checkota.py --jobs 4 --skip-telegram
```

For command-line integration: `pip install -e .` creates the `checkota` command.
The dry-run command prints device, region, fingerprint, title, size and URL in the format expected by the existing transsion-apk discovery parser. Consumers should treat URLs as OTA candidates and verify full-package suitability before APK extraction.

## Telegram setup

In repository Settings → Secrets and variables → Actions, add `BOT_TOKEN` for a bot with permission to post in the channel. Optionally add `CHAT_ID`; it defaults to `@tecnonamanupdate`. Do not commit tokens. Without the token, the monitor still builds its local OTA catalog and skips Telegram sending. Run Actions → Transsion OTA Monitor → Run workflow manually to test the connection. Scheduled checks use the default branch.

## Validation and limitations

The detector is an independently written implementation of the check-in wire protocol. It does not use real device IMEIs, account cookies or Google's credentials. The endpoint is not a documented public firmware catalog and may reject synthetic requests or return no update. An OTA offer does not guarantee full firmware availability. Tests use local synthetic responses; a live GitHub Actions run is necessary to validate real detection and Telegram delivery. Existing repositories are unchanged.
