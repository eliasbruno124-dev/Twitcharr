# Twitcharr

Watch Twitch channels in your TV guide. Twitcharr is a plugin for [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr) that keeps your selected streamers, channel logos and programme guide up to date. Watch through Dispatcharr, Emby, Jellyfin or a compatible IPTV client.

[Latest release](https://github.com/eliasbruno124-dev/Twitcharr/releases/latest) · [Download ZIP](https://github.com/eliasbruno124-dev/Twitcharr/releases/latest/download/twitcharr.zip) · [User guide](docs/usage.md) · [Report an issue](https://github.com/eliasbruno124-dev/Twitcharr/issues)

**Version:** 1.5.1 · Tested with Dispatcharr 0.35.1 · [MIT license](LICENSE)

## Inside Twitcharr

Choose the channels you want and organize them into your Dispatcharr channel profiles and groups.

![Twitcharr channel, profile and group settings](docs/screenshots/channel-settings-v1.5.0.png)

Control stream quality, whether offline channels stay in the lineup, and how upcoming streams appear in your guide.

![Twitcharr quality and programme settings](docs/screenshots/quality-settings-v1.5.0.png)

<sub>Real Twitcharr 1.5.0 default settings (the channel-removal warning was clarified in 1.5.1) from an isolated installation, rendered in the Dispatcharr 0.35.1 frontend. No channels configured and no live playback or recording tested in these screenshots.</sub>

## Install

1. Open Dispatcharr → **Plugins** → **Find Plugins**.
2. Install Twitcharr and enable it under **My Plugins**.
3. Open its settings, enter your channels and click **Sync now**.

If it is not in your plugin catalog yet, download `twitcharr.zip` from the release page and upload it under **My Plugins → Install Plugin**. Do not unpack it first.

## Update and backup

Before updating, back up your Dispatcharr configuration, plugin data and recordings. Use the plugin page's update action when available, or its supported ZIP upload. Keep the existing settings. If the installed version is not offered for update, do not delete the plugin or overwrite files manually; check the supported update path first.

**Do not use Clean up managed channels to update.** Removing a named channel or running cleanup can delete the Dispatcharr recordings and recording rules of affected channels. Read the [update and cleanup guide](docs/usage.md#update-and-cleanup) before making these changes.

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
