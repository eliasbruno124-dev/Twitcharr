# Twitcharr

Watch Twitch channels in your TV guide. Twitcharr is a plugin for [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr) that keeps your selected streamers, channel logos and programme guide up to date. Watch through Dispatcharr, Emby, Jellyfin or a compatible IPTV client.

[Latest release](https://github.com/eliasbruno124-dev/Twitcharr/releases/latest) · [Download ZIP](https://github.com/eliasbruno124-dev/Twitcharr/releases/latest/download/twitcharr.zip) · [User guide](docs/usage.md) · [Report an issue](https://github.com/eliasbruno124-dev/Twitcharr/issues)

**Current release:** 1.5.0 · Tested with Dispatcharr 0.35.1 · [MIT license](LICENSE)

## See it in action

<p align="center">
  <img src="docs/screenshots/tv-guide-v1.5.0.png" alt="Dispatcharr TV guide showing six synthetic Twitcharr channels, live programmes and upcoming entries" width="100%">
</p>
<p align="center">
  <img src="docs/screenshots/plugin-v1.5.0.png" alt="Twitcharr 1.5.0 plugin card in Dispatcharr" width="390">
</p>

<sub>Actual Dispatcharr 0.35.1 frontend with Twitcharr 1.5.0 manifest and synthetic demo data. No live streams or real viewer counts.</sub>

## Install

1. Open Dispatcharr → **Plugins** → **Find Plugins**.
2. Install Twitcharr and enable it under **My Plugins**.
3. Open its settings, enter your channels and click **Sync now**.

If it is not in your plugin catalog yet, download `twitcharr.zip` from the release page and upload it under **My Plugins → Install Plugin**. Do not unpack it first.

## What you get

- Individual Twitch channels or automatically updated channel lists.
- Channel artwork, live status and upcoming programmes in your TV guide.
- Automatic quality selection and optional media-server DVR integration.

Twitcharr does not need a Twitch account or API key. It has no ads of its own, but Twitch controls stream availability and advertising. Interruptions during ad breaks are possible; uninterrupted or universally ad-free playback is not guaranteed.

## Documentation

| I want to… | Read |
| --- | --- |
| Set up channel lists and profiles | [Channels and rules](docs/usage.md#channels-and-rules) |
| Connect Emby or Jellyfin | [Media-server setup](docs/usage.md#emby-and-jellyfin) |
| Change quality, guide or other settings | [Settings](docs/usage.md#settings) |
| Configure recording | [Automatic recording](docs/usage.md#automatic-recording) |
| Fix a problem | [Troubleshooting](docs/usage.md#troubleshooting) |
| Understand optional external services | [External services](docs/usage.md#external-services) |

DVR behaviour varies by media server; real Emby DVR recording has not been verified. See the [release notes](https://github.com/eliasbruno124-dev/Twitcharr/releases/latest) for the latest test scope.

This plugin is free and open source, and I maintain it in my spare time. If it is
useful to you, a small donation would make me happy.

<p align="center">
  <a href="https://paypal.me/eliasbruno123">
    <img src="https://img.shields.io/badge/Donate%20with-PayPal-0070BA?style=for-the-badge&logo=paypal&logoColor=white" alt="Donate with PayPal">
  </a>
</p>
