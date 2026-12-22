<p align="center">
  <img src="docs/social-preview.jpg" alt="Twitcharr – Twitch as live TV for Dispatcharr, Emby and Jellyfin" width="100%">
</p>

<p align="center">
  <a href="https://github.com/eliasbruno124-dev/Twitcharr/releases/latest"><img src="https://img.shields.io/github/v/release/eliasbruno124-dev/Twitcharr?label=release&color=9146FF" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/eliasbruno124-dev/Twitcharr?color=555" alt="MIT license"></a>
  <a href="https://github.com/Dispatcharr/Dispatcharr"><img src="https://img.shields.io/badge/plugin%20for-Dispatcharr-3BA776" alt="Plugin for Dispatcharr"></a>
  <a href="https://paypal.me/eliasbruno123"><img src="https://img.shields.io/badge/donate-PayPal-0070BA?logo=paypal&logoColor=white" alt="Donate with PayPal"></a>
</p>

# Twitcharr

**Watch Twitch like TV.** Twitcharr is a plugin for
[Dispatcharr](https://github.com/Dispatcharr/Dispatcharr). It turns the Twitch
streamers you choose into normal live-TV channels: their avatar becomes the
channel logo, and the TV guide shows who is live, what they are playing and how
many people are watching. Open Emby, Jellyfin or any IPTV app and switch to
Twitch as you would to any other TV channel. Twitch ads are filtered out.

You don't need a Twitch account or API key – Twitcharr only reads public Twitch
data. Playback runs through Streamlink inside the Dispatcharr container, so a
change on Twitch's side can occasionally break a stream until it is fixed.

## Screenshots

<p align="center">
  <img src="docs/screenshots/tv-guide.jpg" alt="Dispatcharr TV guide with Twitch channels: streamer, category, viewer count and LIVE marker" width="100%">
</p>

<table>
<tr>
<td width="62%"><img src="docs/screenshots/channels.jpg" alt="Twitcharr-managed channels in Dispatcharr with Twitch avatars as logos"></td>
<td width="38%"><img src="docs/screenshots/plugin.png" alt="Twitcharr in Dispatcharr's plugin list"></td>
</tr>
<tr>
<td align="center"><sub>Channels are created and kept up to date automatically</sub></td>
<td align="center"><sub>Settings and actions in one place</sub></td>
</tr>
</table>

<sub>Screenshots from a test instance of Dispatcharr 0.33 with Twitcharr 1.3.3 and public Twitch channels.</sub>

## Features

| Area | Current behavior |
|---|---|
| Channel input | Accepts Twitch login names and Twitch URLs, separated by commas, semicolons, or line breaks. |
| Discovery | Supports `top`, `top:25`, `top:de:25`, `top:de,en:50`, `game:Just Chatting:10`, and `search:gronkh:5`. |
| Channel names | Supports an optional prefix and suffix while retaining the broadcaster name when offline. |
| Channel profiles | Adds managed channels to Dispatcharr channel profiles: globally via the **Channel profiles** setting, per entry via `name(profile1, profile2)`. |
| Dispatcharr objects | Creates and updates Twitcharr-owned Channels, Streams, a Channel Group, an EPG source, one StreamProfile, and an Emby-safe OutputProfile. |
| Guide data | Writes Dispatcharr `EPGData` / `ProgramData` rows and `<data_dir>/twitch.xmltv`. |
| Ad-free playback | Plays through the ttv.lol proxies and reads Twitch's playlist itself. When ad segments show up, Twitcharr asks all proxies at once and continues with the first one that has the stream without the ad, at exactly the next segment: all proxies and the embedded Twitch player serve the same segments, so there is no jump, no restart and no change of resolution. Only if no proxy is ad-free, it tries the embedded player. It keeps searching until a source has picture; proxies that played an ad are tried last for five minutes. A pre-roll at the start is skipped the same way. Since December 2026 Twitch decides about ads where the playlist is requested from: Twitcharr asks for it through the TTV LOL PRO HTTP proxies first. If no source is ad-free in time, the picture does not freeze: an `Ad break` card with the channel name and a countdown fills the gap until the content continues. See [Ads and a slow line](#ads-and-a-slow-line). |
| Fast start | Playback starts ten finished segments behind live, so the media server gets about 20 s of video at once and fills its start buffer right away (measured with Emby: cold start 5.5-8 s instead of 14 s). The picture runs about 14 s further behind Twitch than with Streamlink's default. This lead is also what lets an ad switch happen without a visible gap. |
| ttv.lol | Checks for and installs the newest stable streamlink-ttvlol release after SHA-256 verification. |
| Offline channels | **Show offline channels** is on by default so Emby/Jellyfin lineups stay stable. Turn it off for a live-only lineup. **Offline programmes in the guide** off keeps the channels but leaves their offline time empty in the guide, so only live channels show under "On Now". |
| Stream schedule | The guide shows the public Twitch stream schedule of each channel for the next 7 days, also after a live programme. Shortly before a planned stream the guide says `⏰ Coming up at 19:00`; with **Show offline channels** off, the channel appears that early. See [Stream Schedule](#stream-schedule). |
| Images | Uses stable Twitch channel avatars for channel logos and the game/category box art for programme images by default. A live preview frame of the stream and category logos are selectable. |
| Media servers | With URL and API key set, triggers the Emby/Jellyfin `Refresh Guide` task when the guide visibly changes, keeps the tagged Twitch M3U tuner on the safe URL and uploads changed channel logos. Optionally records selected streams with the Emby/Jellyfin DVR. See [Emby and Jellyfin](#emby-and-jellyfin). |

## Install

Twitcharr is listed in the official Dispatcharr plugin catalog, so the easiest
way is right inside Dispatcharr:

1. Open Dispatcharr and go to **Plugins → Find Plugins**.
2. Search for **Twitcharr** and click **Install**.
3. Switch Twitcharr on under **Plugins → My Plugins**.
4. Continue with [Quick Setup](#quick-setup): add your channels and click **Sync now**.

<details>
<summary>Alternative: install the ZIP manually</summary>

1. Download [`twitcharr.zip`](https://github.com/eliasbruno124-dev/Twitcharr/releases/latest/download/twitcharr.zip)
   from the [latest release](https://github.com/eliasbruno124-dev/Twitcharr/releases/latest).
   Do not unpack it.
2. In Dispatcharr go to **Plugins → My Plugins** and click **Import Plugin**.
3. Choose the ZIP and click **Upload**.
4. Switch Twitcharr on and continue with [Quick Setup](#quick-setup).

</details>

## Quick Setup

Open the Twitcharr plugin settings and fill **Twitch channels and discovery**.

Examples:

```text
gronkh, papaplatte, knossi
https://www.twitch.tv/gronkh
top:de:25
game:Just Chatting:10
search:trymacs:5
```

Then click **Sync now**.

Global prefix and suffix settings apply to every channel. To format individual
channels differently, add one template per line under **Per-channel name templates**:

```text
handofblood = TTV | {name}
tolkin = {name} | TTV
```

`Sync now` creates or updates the StreamProfile, the Emby-safe OutputProfile,
EPG source, guide rows, Channels, Streams, and the background scheduler. If no
Twitch channels are configured, setup still prepares the StreamProfile,
OutputProfile, EPG source, ttv.lol file, and scheduler.

For Emby or Jellyfin, the safest option is the Twitcharr media-server M3U with
the managed OutputProfile and MPEG-TS forced:

```text
http://dispatcharr:9191/output/m3u?tvg_id_source=tvg_id&output_format=mpegts&output_profile=<output_profile_id>
```

The `<output_profile_id>` is returned by **Sync now**, **Sync channels**, and
**Measure bandwidth**. In Emby/Jellyfin, tag the Twitch M3U tuner with `Twitch`
so Twitcharr can keep this URL up to date automatically.

Do not paste OAuth tokens, Client IDs, API keys, or Twitch account credentials into
the channel field. Twitcharr does not use them. A line containing `oauth` or
starting with `client-id`, `client_id`, `client secret` or `client-secret` stops
every action with a settings error.

## Discovery Tokens

| Token | Meaning |
|---|---|
| `gronkh` | Adds one channel by login name. |
| `https://www.twitch.tv/gronkh` | Adds one channel from a Twitch URL. |
| `top` | Adds the top 10 live streams globally. |
| `top:25` | Adds the top 25 live streams globally. |
| `top:de:25` | Adds the top 25 German-language live streams. |
| `top:de,en:50` | Adds the top 50 German- or English-language live streams. |
| `game:Just Chatting` | Adds the top 10 live streams in that category. |
| `game:Just Chatting:25` | Adds the top 25 live streams in that category. |
| `search:gronkh` | Adds the first 10 channel-search results. |
| `search:cooking:5` | Adds the first 5 channel-search results. |
| `gronkh(family)` | Adds the channel and puts it into the Dispatcharr channel profile `family`. |
| `top:de:25(Livestreams, TV)` | Adds the top 25 German streams to both profiles. |

Without a number, `top`, `game:` and `search:` add 10 channels. The highest
number is 100 for `top` and `game:`, and 50 for `search:`.

Entries are separated by commas, semicolons or line breaks. Category and search
names with commas or semicolons are therefore ambiguous; put those tokens on
their own line.

Multi-language `top` tokens can be mixed with other comma-separated entries,
for example `gronkh, top:de,en:25`.

## Settings

| Setting | Default | Actual behavior |
|---|---|---|
| Twitch channels and discovery | empty | Login names, Twitch URLs, or discovery tokens. Append `(profile1, profile2)` to assign channel profiles per entry. |
| Channel group | `Twitch` | Channel group used for Twitcharr-managed Channels. |
| Channel name prefix | empty | Optional text placed before every broadcaster name, for example `TTV \| `. |
| Channel name suffix | empty | Optional text placed after every broadcaster name. |
| Per-channel name templates | empty | Optional `login = template` lines such as `handofblood = TTV \| {name}`. These replace the global prefix/suffix only for that login. |
| Channel profiles | empty | Comma-separated Dispatcharr channel profile names applied to every Twitcharr-managed channel. `*` selects all profiles. |
| Starting channel number | `9000` | First number used for new Twitcharr Channels. Existing Twitcharr channel numbers are kept stable when possible. |
| Maximum quality | `Automatic` | Automatic measures the internet connection right before each stream starts (at most 2 seconds) and plays the best quality it can carry, 50 and 60 fps included; the stream keeps that resolution and frame rate. When the line gets too slow while playing, a lower quality is scaled up to it on the CPU and the stream returns to the full quality when the line allows (see [Ads and a slow line](#ads-and-a-slow-line)); this also applies below a fixed maximum. Streams already playing are taken into account. See [Automatic quality](#automatic-quality). `1080p`, `720p` or `480p` cap the quality, for example for a device on weak Wi-Fi; streams without that exact quality fall back to the next lower one. A quality chosen in an earlier version is converted automatically. |
| Show offline channels | `true` | Offline configured channels stay in the lineup with offline guide data. Turn off to prune offline streamers during sync. |
| Offline programmes in the guide | `true` | Fills offline time with `⚫ Offline`, `⏰ Coming up` and `⏰ Scheduled since` programmes. Off: offline channels stay in the lineup, but their offline time is empty in the guide, so Jellyfin and Emby list only live channels under "On Now". Live programmes and planned streams that have not started yet stay. |
| Show stream schedule | `true` | Adds the public Twitch stream schedule to the guide for the next 7 days, for offline channels and after the live programme of live channels. Off: one live or `⚫ Offline` programme per channel as before. |
| Coming up lead time (minutes) | `30` | How long before a scheduled stream the current programme says `⏰ Coming up at <time>`. With **Show offline channels** off, the channel is created this early and stays until the stream goes live, at most one hour past the planned start (or the planned end, if earlier). `0`: no advance notice, the channel appears at the planned start. Allowed: 0 to 1440. |
| Time zone for guide texts | empty (automatic) | Clock times in guide titles and descriptions (`Coming up at 19:00`). Empty: Dispatcharr's time zone, otherwise the container's `TZ`; when both are plain UTC (common in Docker), the time zone the streamer planned the stream in. An IANA name such as `Europe/Berlin` overrides this; unknown names are reported as a settings error. Programme start and end times are always correct and not affected. |
| Live indicator | `XMLTV <live /> tag` | Select the XMLTV tag, red-dot title prefix, both, or neither. |
| Channel logo | `Twitch channel avatar` | Stable profile avatar by default; current game/category artwork remains optional. |
| Programme artwork | `Current game/category artwork` | Box art of the game or category being streamed. `Live preview of the stream` shows a fresh frame of the stream instead, updated with every guide refresh. |
| Ad blocker | `true` | Plays through the ad-free ttv.lol proxies: Twitcharr downloads the project's server list once a day, tests all servers every 10 minutes and uses the working ones best first (HTTP proxies only when no playlist proxy works). Twitcharr reads the HLS playlist itself (Streamlink only looks up the playlist address for each proxy). When ad segments appear, before the first picture or mid-stream, it asks all proxies at once and continues with the first that has content at that point, from the next segment on; only if none has, it asks the embedded Twitch player. The search repeats until a source has picture, and the stream never ends because of an ad. Seamless works while an ad-free source is found within Twitch's playlist window (about 28 s, usually 1-3 s per proxy); if every source plays the ad longer than that, the skipped part is lost and playback continues right after the ad. If no source is ad-free about 3 seconds after the ad showed up, each ad segment is replaced by an `Ad break` card with silence, so the picture never stands still. Off: plays the standard Twitch player. |
| Emby / Jellyfin URL | empty | Optional media-server base URL, for example `http://emby:8096`. Without `http://` or `https://`, Twitcharr adds `http://`. Query parameters such as `?api_key=` are removed; the key belongs in the next field. |
| Emby / Jellyfin API key | empty | Emby/Jellyfin API key, used for the guide refresh, the tuner URL and the logo upload. This is not a Twitch key. If only one of URL and key is set, actions report a warning. |
| Record automatically | empty | Twitch names, separated by commas or line breaks, whose streams the Emby/Jellyfin DVR records while they are live; `*` records every channel. Needs URL and API key. See [Automatic recording](#automatic-recording). |

## Actions

| Action | Actual behavior |
|---|---|
| Sync now | Updates ttv.lol if needed, creates StreamProfile, OutputProfile and EPG source, resolves Twitch inputs, writes guide data, syncs Channels/Streams, starts scheduler, and refreshes Emby/Jellyfin if configured. |
| Refresh guide | Resolves Twitch inputs, writes XMLTV plus Dispatcharr EPG rows, opportunistically checks ttv.lol freshness, and refreshes Emby/Jellyfin if configured. |
| Sync channels | Writes guide data, creates or updates Channels/Streams, links Channels to fresh EPG rows, prunes stale Twitcharr-owned Channels/Streams, refreshes Emby/Jellyfin if configured, then repeats the EPG link/programme repair pass after refresh tasks settle. |
| Full refresh | Runs ttv.lol update check, resolves Twitch inputs once, syncs Channels/Streams, writes guide data, and refreshes Emby/Jellyfin if configured. |
| Measure bandwidth | Measures the internet connection for at most 2 seconds with a Cloudflare speed-test download, adds the bandwidth of Twitch streams playing at that moment and saves the result. With Maximum quality Automatic every stream start measures by itself anyway; the saved value is the fallback when that measurement fails. Also updates the StreamProfile and media-server OutputProfile. |
| Test proxies | Tests all ttv.lol proxies (built-in and from the project list) and reports reachability, HTTP status, latency and the order currently used. |
| Refresh Emby / Jellyfin | Updates the tagged Twitch M3U tuner URL, triggers the server's `Refresh Guide` task, warms the image cache and uploads all changed channel logos. |
| Update ttv.lol | Checks GitHub and installs or verifies the newest stable streamlink-ttvlol release, rejecting any SHA-256 mismatch. |
| Uninstall | Stops the scheduler, deletes Twitcharr-managed Channels, Streams, StreamProfile, OutputProfile, EPG source and Twitcharr logos no other channel uses, then refreshes Emby/Jellyfin if configured. Plugin files and settings remain. |

## Background Refresh

Dispatcharr's web workers run with gevent, where a blocking background thread
would freeze the web interface. Twitcharr therefore runs its scheduler only in
Dispatcharr's Celery worker processes. Actions still run directly in the web
request. The scheduler checks every 30 seconds what is due:

| Job | When |
|---|---|
| Twitch stream schedule | Read from the cache on every check. Each offline channel's calendar is downloaded again at most once an hour (after a failed download: 10 minutes), at most 8 seconds of downloads per check. The switch to `Coming up` and new or moved schedule entries count as visible guide changes. |
| Twitch live check | Every 30 seconds (anonymous Twitch has no push). Skipped while the channel field is empty. |
| Dispatcharr guide, Channels and Streams | Only when the check finds a visible change. Going live is applied at once; going offline must still hold about 30 seconds later, so short stream drops do not remove the channel. Without changes at most every 10 minutes (viewer counts, guide self-heal). |
| Emby/Jellyfin `Refresh Guide` | Only if the guide visibly changed (live/offline, stream title, category, names or artwork) or channels were created or changed; changes within a minute are bundled into one refresh, a failed refresh is retried after 5 minutes. Otherwise once every 20 hours, before the 24-hour programmes would run out. Viewer counts alone do not trigger it. |
| Emby/Jellyfin channel logos | After a refresh, only for logos that changed. A full check after every guide refresh the scheduler triggered, because the media server may recreate channel items then. Failed or unmatched logos are retried every 30 minutes. |
| ttv.lol proxy ranking | Every 10 minutes while the ad blocker is on. |
| ttv.lol update check | Once a day after midnight, server time. |
| Bandwidth measurement | Once after installation while **Maximum quality** is `Automatic`. After that each stream start measures for itself (see [Automatic quality](#automatic-quality)). |

## Automatic quality

With **Maximum quality** set to `Automatic`, Twitcharr measures the internet
connection of the Dispatcharr server right before each Twitch stream starts:

1. It downloads a Cloudflare speed-test file for at most 2 seconds, connection
   set-up included, also on a slow or stalled line. This makes the start up to
   2 seconds longer.
2. It plays the highest quality whose bitrate plus a 50 % safety margin fits
   into what it measured. Streams that are already playing hold their part of
   the line, so a second stream gets what is left.
3. The stream keeps that resolution and frame rate until it ends: Emby's and
   Jellyfin's hardware transcoding (VAAPI) aborts when the resolution changes
   mid-stream. When the line gets slow while playing, a lower quality is scaled
   up to it instead (next section).

If the measurement fails, the stream gets an equal share of the last measured
capacity. The measurement sees the line as it is at that moment: while other
traffic on the server (for example a large download) uses the line, it
measures less and the stream cannot go above that lower quality until it is restarted. The measurement covers the internet line of the server only. The
connection from Emby or Jellyfin to the playback device is the media server's
business (its own bitrate limit per device or user).

## Ads and a slow line

Every Twitch stream keeps the format it started with (resolution and frame
rate, "start quality"). Normally Twitcharr copies Twitch's segments unchanged.
Two situations go through a short CPU encode (`libx264`, needs the `ffmpeg`
of the Dispatcharr container) that produces the same format with the original
timestamps, so Emby and Jellyfin see one continuous stream:

- **Ads.** Since December 2026 Twitch stitches ads into the variant playlist
  depending on where that request comes from; the ttv.lol playlist proxies
  only fetch the master playlist, so their sessions get ads too (measured:
  14 of 20 sessions with an ad when everything was fetched directly, 0 of 20
  when only the variant playlist went through an HTTP proxy). Twitcharr
  therefore tries the HTTP proxies of TTV LOL PRO first
  (`chromium.api.cdn-perfprod.com:2023`, `firefox.api.cdn-perfprod.com:2023`,
  or the `httpproxy://` entries of the daily proxy list): only the small
  playlist requests (and the session lookup) go through them, the video comes
  straight from Twitch. Mid-stream the playing session is asked again through
  the proxy (no new session, no new pre-roll) and, in parallel, a new session
  is opened through it, then the ttv.lol proxies and the embedded player as
  before. The newest two segments (4 seconds) are held back, so this search
  starts before the ad would be played.
- **No ad-free source in time.** About 3 seconds after the ad showed up,
  each ad segment is replaced by a piece of an `Ad break` card of the same
  length: the stream's resolution and frame rate, the channel name and
  `back in m:ss` (the time left, from Twitch's ad markers), with silence. The
  search keeps running; when the content continues, or a source without the
  ad is found, Twitcharr copies Twitch's segments again. The content of the
  ad break itself cannot be shown. Right after the start a short card without
  the countdown is ready within about a second; the full card (a two-minute
  countdown, longer breaks show 2:00 until the rest fits) is built once per
  channel and format in the background (about 10 seconds of CPU at low
  priority) and kept in the plugin's data folder (`cards/`, at most 30).
- **Slow line.** Twitcharr watches how long each segment takes to download.
  When 3 of the last 5 segments took more than 70 % of their playing time, it
  switches to the next lower quality of the same Twitch session and scales it
  back up to the start quality (one step at a time, at most one change every
  10 seconds). After 60 seconds in which all downloads but one would also
  have been fast enough for the next higher quality (under 50 % of the
  playing time), it goes one step back up, and finally back to copying. A
  step up that has to be taken back within 10 minutes counts as failed: the
  next try waits twice as long (up to 16 minutes) and needs more room; after
  10 minutes at the higher step this resets. Without it the quality swung
  between two steps every minute or two on a busy line. A
  segment that takes more than three times its playing time to download is
  skipped instead of holding up the stream; if content is lost that way, the
  card covers the gap so the timestamps stay continuous.
- **Several streams on one line.** The running streams tell each other their
  playing quality and whether their downloads are too slow (small files in
  the plugin's `running` folder). When the line gets tight, the stream with
  the highest bitrate steps down first, also if only another stream noticed
  it; a slow stream that is not the highest waits 10 seconds for the others
  before it steps down itself. Back up goes the stream with the lowest
  bitrate first, and only while the next quality with a 50 % margin fits
  into what the other streams leave of the last measured capacity. So four streams on a line for three end up at the same lower
  quality instead of one of them stuttering.

The encode runs only while it is needed (no second stream is kept open). On a
current CPU it runs about 3-9 times faster than real time (measured on 16
threads: 720p60 to 1080p60 2.7-4.6x, 360p to 1080p60 3.8-8.7x). If it takes more than 80 % of real time twice in three segments, the
stream goes back to copying and stops scaling for that stream (the ad break
card stays available). While scaling, the next segment downloads while the
previous one is encoded. Card and scaled segments carry the stream's own
aspect ratio and colour description (read from its first picture), so Emby's
and Jellyfin's hardware transcoding does not have to rebuild its filters.
Channels that
Twitch delivers as fragmented MP4 instead of MPEG-TS (a few, e.g. measured on
three of 13 live channels) are repacked to MPEG-TS segment by segment before
the muxer (no re-encode, original timestamps), so they get the same card,
scaling and gap filling. Without the DejaVu
fonts of the Dispatcharr image there is no card either.

Dispatcharr's log shows each change as an info line, for example
`stream at 1080p60 loads too slowly (...): continues at 720p60, scaled to 1080p60 on the CPU`,
`stream back at 1080p60 copied 1:1 after 64 s at 720p60 (...)`,
`no ad-free source found in 3 s: the stream shows the ad break card (30 s of ad) ...` and
`ad break over after 30 s, the stream continues (...)`.

## Emby and Jellyfin

With **Emby / Jellyfin URL** and **API key** set, Twitcharr talks to the media
server through its API. Emby 4.x and Jellyfin 10.8+ use the same calls.

- Guide refresh: Twitcharr starts the scheduled task with the key `RefreshGuide`
  (or a task whose name contains "refresh" and "guide") and waits up to 30
  seconds for the run to finish. When a sync created or changed channels, it
  triggers the task a second time after the EPG repair pass, so the media
  server reads programmes that Dispatcharr re-parsed after the first run.
- Jellyfin guide cache: Jellyfin keeps a downloaded XMLTV file for one hour, and
  `Refresh Guide` alone re-reads that old copy. Before the refresh, Twitcharr
  saves every Jellyfin XMLTV listing provider whose path contains `/output/epg`
  (Dispatcharr's guide) or `twitch.xmltv` once more, unchanged. That is
  Jellyfin's own way to drop the cached file, so live and offline changes show
  up at once. Emby is not affected and left alone.
- Tuner URL: every M3U tuner with the tag `Twitch` gets the Twitcharr
  media-server M3U path (`output_format=mpegts` and the managed OutputProfile).
  Host and port of the tuner stay as they are.
- Channel logos: Emby keeps the first logo of a tuner channel forever, so
  Twitcharr uploads the current Dispatcharr logo itself (Emby: `LogoLightColor`
  and `LogoLight`, Jellyfin: `Primary`). Channels are matched by name; a name
  that exists twice in the media server is skipped.
- Image cache: manual actions ask the server for up to 80 channel and programme
  images so they appear sooner, within a 25-second limit.

Without URL and API key, all of this is skipped and Emby/Jellyfin read the
guide on their own schedule.

### Automatic recording

**Record automatically** lists Twitch names (or `*` for every channel) whose
streams the media server's DVR records, from going live to going offline. It
needs URL and API key above and a recording folder set up in the media server.
Tested end to end with Jellyfin; Emby uses the same API but needs Emby Premiere
for recordings and has not been tested with this feature.

- Going live: in the next live check after the guide refresh, Twitcharr creates
  a one-off recording timer for the live programme (`POST /LiveTv/Timers`,
  no pre-padding, 12 hours post-padding so a stream that runs past its planned
  end is not cut). The media server starts recording at once.
- Going offline: once the offline state is confirmed (about 30 seconds, as for
  channels), Twitcharr cancels the timer, which stops the recording. The file
  stays in the media server's recordings.
- Stream drops: Jellyfin does not end a recording when the connection to
  Dispatcharr closes; the file just stops growing. If a recorded channel has no
  running Dispatcharr stream for 60 seconds while Twitch still reports it live,
  Twitcharr ends that recording and starts a new one, in a new file. A recording
  that ended on its own while the stream still runs is restarted the same way.
- A recording you cancel in the media server is not restarted until the
  streamer goes offline and live again.
- The live programme of a recorded channel keeps the Twitch stream start as its
  start time for the whole stream, and its title has no viewer count (the
  description still has it). Jellyfin names recordings after the programme
  title and drops a recording timer whose programme start changed, after which
  the recording could no longer be stopped. In Emby a title change of a
  recorded channel (new category) can show up later than on other channels.
- Recordings are named like the programme, for example `Gronkh • Minecraft`,
  and the category at the start of the recording stays in the name.

## Offline Behavior

`Show offline channels` controls configured streamer channels and is on by default:

- On: offline streamers stay in the Dispatcharr lineup with offline guide data.
- Off: offline streamers are removed during sync and recreated when they are live again.

`Offline programmes in the guide` is a separate switch for the guide only.
Jellyfin and Emby show every channel with a programme airing now under "On
Now", the `⚫ Offline` programme included. With the switch off, offline
channels stay in the lineup (stable channel list and channel IDs), but the
guide has no programme for their offline time: only the live programme and
planned streams that have not started yet. Rows written before are replaced on
the next guide refresh. Dispatcharr does not fill the gaps with its own dummy
programmes, because the channels keep their Twitcharr guide source.

If `Show offline channels` is off and nobody in the configured lineup is live,
Twitcharr prunes its managed Channels/Streams instead of creating a placeholder
channel.

With `Show stream schedule` on, an exception applies: a channel with a planned
stream is added `Coming up lead time` minutes before the planned start and
stays for up to one hour past the planned start (at most until the planned end),
so a late streamer still shows up. A channel whose stream ended before the
planned end disappears as usual once it is offline. Scheduled channels
that are not live yet cannot be played; Dispatcharr answers with "no playable
stream" until the stream starts.

## Stream Schedule

Many streamers publish a schedule on their Twitch channel page. Twitcharr reads
it from Twitch's public schedule calendar
(`https://api.twitch.tv/helix/schedule/icalendar?broadcaster_id=<id>`), which
Twitch documents as needing no Client-ID and no sign-in. Weekly series,
cancelled dates and moved single dates are taken into account; times keep their
local clock time across daylight-saving changes.

For a channel with a schedule the guide then shows, for the next 7 days:

| Programme | Title | Details |
|---|---|---|
| Now, while live | the live programme as before | It ends at the planned end of the stream it belongs to (a plan that started, or starts within 60 minutes), otherwise at the next planned start; at least 30 more minutes. |
| Now, more than the lead time before the next stream | `⚫ Offline` | `Next stream: tomorrow 19:00 • <title>` |
| Now, within the lead time | `⏰ Coming up at 19:00 • <title>` | Status, next stream; image: the Twitcharr `UPCOMING` card |
| Now, planned start passed less than an hour ago, not live yet | `⏰ Scheduled since 19:00 • <title>` | Status, next stream |
| Each planned stream | `📅 <streamer> • <title>` | Planned time, title, category (also as XMLTV `<category>`); image: the streamer's offline picture |
| Between planned streams | `⚫ Offline` | Next stream |

With `Offline programmes in the guide` off, the `⚫ Offline`, `⏰ Coming up` and
`⏰ Scheduled since` rows are left out; the live programme and the `📅` planned
streams that have not started yet stay.

`<title>` is the stream title from the schedule, or its category when the title
is empty. Planned streams and the `Coming up` programme carry the XMLTV `<new />`
flag, so Emby and Jellyfin show their own badge next to them, like the LIVE
badge of live programmes. Text and colour of that badge come from the media
server and cannot be set by Twitcharr; the time stays in the title. Clock times in titles and descriptions are chosen automatically:
Dispatcharr's time zone, otherwise the container's `TZ`. Many Docker setups run
in plain UTC; then Twitcharr uses the time zone the streamer planned the stream
in, which Twitch includes in the schedule. **Time zone for guide texts**
overrides all of this. The guide's own start and end times are written in UTC as usual and are
shown by Emby/Jellyfin in the viewer's time zone. Channels without a schedule look
exactly as before.

## Guide And Images

Twitcharr writes guide data where Dispatcharr and TV clients expect it:

- Dispatcharr `EPGData` and `ProgramData` rows
- `<data_dir>/twitch.xmltv`
- channel icons from stable Twitch profile images by default, with category artwork available as an option
- programme icons from Twitch category artwork by default, or the live stream preview as an option
- programme titles with streamer, category, and viewer count for live streams
- standards-based XMLTV `<live />` markers by default
- offline programme title `⚫ Offline`; its image is the streamer's own offline picture from Twitch (the 16:9 image Twitch shows on an offline channel page) when they set one, otherwise the profile image. The channel logo stays the profile image.
- planned streams from the public Twitch schedule and `⏰ Coming up at <time>` shortly before them (see [Stream Schedule](#stream-schedule))

## Troubleshooting

| Problem | What to check |
|---|---|
| No channels appear | Add valid channel names or discovery tokens, then run **Sync now**. |
| OAuth/API-key confusion | Remove Twitch credentials from the channel field. Twitcharr does not use Twitch credentials. |
| Offline channels do not disappear | Turn **Show offline channels** off, then run **Sync channels**. |
| Streams do not start | Run **Update ttv.lol** and **Test proxies**, then **Sync now** so the managed StreamProfile uses the current MPEG-TS normalizer. For Emby/Jellyfin, use the Twitcharr M3U with `output_format=mpegts&output_profile=<output_profile_id>`. |
| Ads still interrupt the stream | The Dispatcharr log shows each switch as `Twitcharr: ad in the stream at …` and `stream continues seamlessly at …`. If it says `every source played the ad`, no proxy and not the embedded player had the stream without the ad in time; **Test proxies** shows which ttv.lol servers work. |
| Guide looks stale | Run **Refresh guide** or **Sync channels**. For Emby/Jellyfin, also run **Refresh Emby / Jellyfin**. |
| Emby/Jellyfin does not update | Set both media-server URL and API key, then run **Refresh Emby / Jellyfin**. |
| Automatic quality is too high or too low | Run **Measure bandwidth** again, or set **Maximum quality** to a fixed value such as 720p. |

## Sources

- [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr)
- [streamlink-ttvlol](https://github.com/2bc4/streamlink-ttvlol)
- [Streamlink plugin sideloading](https://streamlink.github.io/latest/cli/plugin-sideloading.html)
- [Streamlink Twitch plugin docs](https://streamlink.github.io/latest/cli/plugins/twitch.html)
- [Jellyfin Scheduled Tasks API](https://api.jellyfin.org/#tag/ScheduledTasks)

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.

## Support the Developer

This plugin is free and open-source, maintained with a lot of love in my spare time. If it brings value to your Dispatcharr setup, a small donation would mean the world to me.

<p align="center">
  <a href="https://paypal.me/eliasbruno123">
    <img src="https://img.shields.io/badge/Donate%20with-PayPal-0070BA?style=for-the-badge&logo=paypal&logoColor=white" alt="Donate with PayPal">
  </a>
</p>
