<p align="center">
  <img src="docs/social-preview.jpg" alt="Twitcharr: Twitch as live TV for Dispatcharr, Emby and Jellyfin" width="100%">
</p>

<p align="center">
  <a href="https://github.com/eliasbruno124-dev/Twitcharr/releases/latest"><img src="https://img.shields.io/github/v/release/eliasbruno124-dev/Twitcharr?label=release&color=9146FF" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/eliasbruno124-dev/Twitcharr?color=555" alt="MIT license"></a>
  <a href="https://github.com/Dispatcharr/Dispatcharr"><img src="https://img.shields.io/badge/plugin%20for-Dispatcharr-3BA776" alt="Plugin for Dispatcharr"></a>
  <a href="https://paypal.me/eliasbruno123"><img src="https://img.shields.io/badge/donate-PayPal-0070BA?logo=paypal&logoColor=white" alt="Donate with PayPal"></a>
</p>

# Twitcharr

Watch Twitch like TV. Twitcharr is a plugin for
[Dispatcharr](https://github.com/Dispatcharr/Dispatcharr) that turns the Twitch
streamers you choose into normal live-TV channels. Their avatar becomes the
channel logo, and the TV guide shows who is live, what they play and how many
people watch. Open Emby, Jellyfin or any IPTV app and switch to Twitch like to
any other channel. Twitch's ads are never shown.

You need no Twitch account and no API key. Twitcharr reads only what Twitch
shows every visitor of its website. A change at Twitch can therefore break
something until there is an update.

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

## What it does

- Creates channels from Twitch names, addresses or rules such as "the 25 biggest
  German streams", and keeps their number, name and logo in order.
- Notices within about 30 seconds that somebody goes live and updates the guide
  at once. Planned streams from the Twitch schedule are in the guide 7 days ahead.
- Plays the picture as Twitch sends it, without re-encoding, 2 to 4 seconds after
  you switch to the channel.
- Bridges ads with another session of the stream or with the recording Twitch
  makes of it: same picture, same sound, no ad. Where neither is possible, a card
  with a countdown is shown.
- Measures the internet connection before each start and picks the best quality
  it carries. When the line gets slow in between, a smaller quality is scaled up
  instead of a stuttering picture.
- Has Emby or Jellyfin read the guide when something changed, updates channel
  logos there and can record streams with the media server's DVR.

## Install

Twitcharr is in the official Dispatcharr plugin catalog:

1. In Dispatcharr, open "Plugins", then "Find Plugins".
2. Search for Twitcharr and click "Install".
3. Switch Twitcharr on under "My Plugins".
4. Add your channels as described in the next section.

<details>
<summary>Alternative: install the ZIP manually</summary>

1. Download [`twitcharr.zip`](https://github.com/eliasbruno124-dev/Twitcharr/releases/latest/download/twitcharr.zip)
   from the [latest release](https://github.com/eliasbruno124-dev/Twitcharr/releases/latest).
   Do not unpack it.
2. In Dispatcharr, open "Plugins", then "My Plugins", and click "Install Plugin".
3. Choose the ZIP and click "Upload".
4. Switch Twitcharr on.

</details>

Twitcharr needs `ffmpeg` with `libx264` and the DejaVu fonts in the Dispatcharr
container; Dispatcharr's own images have both. Version 1.5.0 was tested with
Dispatcharr 0.35.0 and 0.35.1.

To remove Twitcharr, delete the plugin while it is switched on. It then cleans
up by itself, as with [Uninstall](#actions). Dispatcharr does not tell a plugin
that is switched off that it is being deleted, and its buttons do not work then.
So switch Twitcharr on again first, then delete it.

## Quick setup

Open the settings of the plugin, fill in "Twitch channels and discovery" and
click "Sync now":

```text
gronkh, papaplatte, knossi
https://www.twitch.tv/gronkh
top:de:25
game:Just Chatting:10
```

That is all Dispatcharr needs. From then on Twitcharr keeps channels and guide
current by itself. Switch on "Daily updates from GitHub" as well, so that the
playback follows when Twitch changes its ads, see
[Updates from GitHub](#updates-from-github).

### Emby and Jellyfin

Add an M3U tuner with this address and Dispatcharr's guide
(`http://dispatcharr:9191/output/epg?tvg_id_source=tvg_id`):

```text
http://dispatcharr:9191/output/m3u?tvg_id_source=tvg_id&output_format=mpegts&output_profile=<output_profile_id>
```

"Sync now" shows the path with the right `<output_profile_id>` as "Output". This
output profile copies the picture, turns the sound into stereo AAC and always
sends MPEG-TS, which is what both servers handle best. It gets a new id when it is
created anew, for example after "Uninstall".

With the URL and API key of your media server in the settings, Twitcharr also
tells it when to read the guide. In Emby, give the tuner the tag `Twitch`, then
Twitcharr keeps its address up to date as well. Jellyfin has no tags on tuners.
Live TV in Emby needs Emby Premiere.

## Channels and rules

| Entry | Meaning |
|---|---|
| `gronkh`, `@gronkh` | One channel by its Twitch name. |
| `https://www.twitch.tv/gronkh` | The same from an address. Any page of the channel works, for example `twitch.tv/gronkh/videos`. |
| `top` | The 10 streams with the most viewers. |
| `top:25` | The top 25. |
| `top:de:25` | The top 25 in German. Languages are two-letter codes such as `de`, `en` or `pt`; `pt-br` counts as `pt`, because Twitch does not tell them apart. |
| `top:de,en:30` | The top 30 in German or English. |
| `game:Just Chatting:25` | The top 25 in a category. |
| `search:cooking:5` | The first 5 channels with a name like that. |
| `gronkh(family)` | Puts the channel into the Dispatcharr channel profile `family`. |
| `top:de:25(Livestreams, TV)` | Puts all channels of the rule into both profiles. |

Without a number a rule finds 10 channels. The highest number is 30 for `top:`,
50 for `search:` and 100 for `game:`. A higher one counts as the highest, and
"Sync now" says so.

Separate entries with commas, semicolons or line breaks; names can also be
separated by spaces. Everything after `#` is a comment. If the name of a category
contains a comma, put it in quotes: `game:"Papers, Please":5`.

Twitcharr says what it could not use: names nobody has on Twitch, unknown
categories, searches without a result, entries it does not understand. As long as
one of them may be a typo, the channels that are no longer in the list stay. If
nothing is found at all, or the field is empty, all channels stay as they are.

Channels found by a rule stay for 30 minutes after the rule stopped listing them,
and as long as somebody watches or records them. Otherwise two streamers who keep
swapping places would swap channels all the time. If you lower the number of a
rule, that counts at once.

Names in the guide can be changed for all channels with a prefix and a suffix, or
one by one under "Per-channel name templates":

```text
handofblood = TTV | {name}
tolkin = {name} | TTV
```

Do not enter OAuth tokens, client IDs or passwords. Twitcharr has no use for them.
The buttons stop with an error when the field contains the word `oauth` or a line
that starts with `client-id` or `client-secret`.

## Settings

| Setting | Default | What it does |
|---|---|---|
| Twitch channels and discovery | empty | See [Channels and rules](#channels-and-rules). |
| Channel profiles | empty | Dispatcharr channel profiles for all channels, separated by commas. `*` selects all profiles. |
| Channel group | `Twitch` | The channel group in Dispatcharr. |
| Channel name prefix, suffix | empty | Text before or after every name, for example `TTV \| `. |
| Per-channel name templates | empty | `login = template` lines that replace prefix and suffix for one channel. |
| Starting channel number | `9000` | First number for new channels. Numbers of other channels are skipped. A channel keeps its number, also while it is hidden. One that was removed because its rule no longer listed it gets the next free number when it comes back. |
| Maximum quality | `Automatic` | Automatic measures the line before each start, see [Quality](#quality). `1080p`, `720p` and `480p` are upper limits, for example for a device on weak Wi-Fi. |
| Show offline channels | on | Offline streamers stay in the channel list, so Emby and Jellyfin always see the same channels. Off: only live channels exist. |
| Offline programmes in the guide | on | Fills offline time in the guide. Off: offline channels stay, but "On Now" in Emby and Jellyfin lists only those that are live. |
| Show stream schedule | on | Planned streams of the next 7 days, see [Guide](#guide). |
| Coming up lead time (minutes) | `30` | From when on the guide says `⏰ Coming up at 19:00`. With offline channels hidden, the channel appears this early. |
| Time zone for guide texts | empty | For clock times in titles and descriptions. Empty: Dispatcharr's time zone, otherwise the container's `TZ`. If both are UTC, the one the streamer planned the stream in. An IANA name such as `Europe/Berlin` overrides that. |
| Live indicator | XMLTV `<live />` tag | How live programmes are marked: the tag, a red dot in the title, both or nothing. |
| Channel logo | Twitch channel avatar | Or the picture of the current category. |
| Programme artwork | Category artwork | Or a fresh preview picture of the stream. |
| Ad blocker | on | See [Ads](#ads). |
| Public ttv.lol proxies in ad breaks | on | See [Public proxies](#public-proxies). |
| Own HTTP proxy for ad-free playback | empty | See [An HTTP proxy of your own](#an-http-proxy-of-your-own). |
| Daily updates from GitHub | off | Worth switching on, see [Updates from GitHub](#updates-from-github). |
| Emby / Jellyfin URL, API key | empty | See [Emby and Jellyfin in detail](#emby-and-jellyfin-in-detail). |
| Record automatically | empty | See [Automatic recording](#automatic-recording). |

## Actions

| Action | What it does |
|---|---|
| Sync now | Brings channels, guide and StreamProfile up to date, and from GitHub the ttv.lol plugin and the lists against ads. Then the media server reads the guide. You need it after a change of the settings only if you do not want to wait 30 seconds. Settings for the playback count from the next start of a stream. |
| Measure bandwidth | Measures the line for at most 2 seconds and says which quality it carries. With Maximum quality `Automatic` every start measures anyway; this value is the fallback. |
| Test proxies | Opens a live stream through each HTTP proxy, your own and the public ones, and names the country Twitch sees. Also tests the ttv.lol servers. |
| Refresh Emby / Jellyfin | Has the media server read the guide now and uploads the channel logos. |
| Update ttv.lol | Installs the newest stable streamlink-ttvlol release, once its SHA-256 digest matches and the installed Streamlink can load it. |
| Uninstall | Deletes everything Twitcharr created in Dispatcharr: channels, streams, profiles, guide source and logos. Recordings Twitcharr started in the media server end, their files stay. Dispatcharr's own recordings and recording rules of these channels are deleted with them. Your own channels and the streams they play, the channel group and the data folder stay. Nothing comes back until you press "Sync now". |

## Playback

Dispatcharr starts one player per channel, the StreamProfile "Twitcharr
(ad-free, low-latency)". It opens the stream like a website does for a visitor
without an account, loads the segments and hands them on as MPEG-TS. If that
stops working because Twitch has changed something, the player tries the same
through Streamlink. With the public proxies on, it uses the ttv.lol plugin for
that, once "Sync now", "Update ttv.lol" or the daily updates have loaded it.

### Start

A stream starts about 20 seconds behind live. The first 12 of them are there at
once, which fills the buffer of the media server, and they are the reserve for a
line that falters and for ads.

Measured on a home server in December 2026: the player had the first picture
after 1.9 seconds (median), and after 1 to 1.5 seconds when the channel had been
played in the last 5 minutes. Version 1.4.5 needed 6.6 seconds.

In Dispatcharr's proxy settings, "New Client Buffer (seconds)" decides how much
of this has to be there before a viewer gets the picture. Measured through
Dispatcharr 0.35.1, the picture came after 2.2 seconds with the default of 6,
after 2.9 with 12 and after 5.1 with 30, because Dispatcharr then waits for video
that does not exist yet. "Stream Ready Buffer Wait (seconds)", an advanced
setting, limits this wait. With 1 instead of 3, a start with a buffer of 30 took
3.3 seconds. A large buffer has a use as well: whoever joins a channel that is
already running starts with that many seconds in reserve.

### Ads

A stream is opened like the player that other websites embed. Twitch decides
about ads for each session on its own, and an embedded player gets fewer of them
than the website.

When an ad does come, Twitch names it in the playlist a few seconds before it
begins. Twitcharr hands on every piece of video 8 seconds after it was published,
so that is enough time to get the same content without the ad:

1. From a second session of the stream that has been running along over a
   [public proxy](#public-proxies) since before the ad. In the countries these
   proxies are in, Twitch shows few ads. If it has the ad as well or does not
   answer, up to four new ones are opened over the proxies, one after the other.
   As long as nothing else helps, more follow after 5, 10, 15 seconds and so on.
2. From another session without a proxy, which is opened then, too.
3. From the recording Twitch makes of the running stream. It has the same picture
   and the same time stamps, is a few seconds behind live and has no ads. The
   channel must have its recordings switched on and open to everyone. On 23
   December 2026, 37 of 64 live channels had one: 18 of 20 English and 14 of 30
   German ones, and 5 of 14 with few viewers. If the recording of a channel was
   late once, its next streams stay up to 4 seconds further behind live. On a
   channel without one, two more sessions without a proxy are tried.
4. If nothing helps, a card covers the break, in the picture format of the stream
   and with silence:

<p align="center">
  <img src="docs/screenshots/ad-break.jpg" alt="The ad break card: blurred last picture, channel name, Ad break, back in 0:24 and a progress bar" width="62%">
</p>

With another session or the recording nothing is missing: the stream simply goes
on, and after the break it returns to its own session. On the evening of 23
December 2026 and in the night after it the player went through 169 real ad
breaks. 165 of them passed without a card or a missing picture, three showed the
card for 2, 2 and 6 seconds, and once 4 seconds were missing. With the card, what
happened during the ad is lost, because nobody gets to see it.

A stream that begins with an ad is treated the same way, only that two more
sessions are opened at once. When the channel has never been played before, the
format of its picture is not known yet. The card then comes after 5 to 7 seconds,
in the format most channels have. If less than 10 seconds of the ad are left, the
player waits up to 20 seconds for the stream instead. Some channels say nothing
about their aspect ratio or colours. The player writes the usual values into their
stream, without encoding it again, so nothing changes after the card. Only when a
channel names other values, the format changes once when its stream begins, which
can end the playback in Emby and Jellyfin. The same goes for a channel that has
changed its format since the last time, if the CPU is too slow to scale it.

"Ad blocker" off means: no recording, no other sessions, no proxy, only the card.
The ads themselves are never handed on. Their picture has another format than the
stream, and the hardware transcoding of Emby and Jellyfin ends the playback when
the format changes.

Which kinds of players get no ads changes from time to time. Twitcharr comes with
a list of them. The newest one is [`player-types.json`](player-types.json) in this
repository, so a change needs no new version: "Sync now" loads it, and "Daily
updates from GitHub" does so once a day, see [Updates from
GitHub](#updates-from-github).

#### Public proxies

The ttv.lol project runs HTTP proxies in countries where Twitch shows few ads.
15 seconds after the start of a stream Twitcharr opens a second session of it over
such a proxy, and that one takes over when the first one gets an ad. How it is
opened matters. Before noon on 23 December 2026, 8 of 9 sessions that were opened
as an embedded player had no ad in a break, but none of 69 that were opened as the
website. It also changes over the day: of the embedded ones 16 of 25 had none in
the evening, which is why several are tried, and 108 of 114 in the night.

Not every server behind these proxies works all the time: on that day one of three
did not answer. Twitcharr then takes the next one after 0.4 seconds, and it keeps
a connection that works. If there is no second session when an ad comes, or if it
stops loading in the middle of the ad, a new one is opened. It asks for its
playlist, a few kilobytes, every 20 seconds, and every 2 seconds during a break.
The video always comes straight from Twitch. If all of these sessions had the ads in
three breaks in a row, the stream does without them for half an hour.

Volunteers run these proxies, and Twitcharr does not belong to their project. They
see your address and that it talks to Twitch. The connection to Twitch is
encrypted from end to end, so these proxies do not see which channel it is about.
Other servers of the project are asked for a channel by name: once an hour in a
test, sooner again as long as none of them has answered, and in the fallback with
Streamlink. The test takes one of the biggest channels on Twitch, whatever
channels you have.

To do without all of them, switch off "Public ttv.lol proxies in ad breaks". The
player learns about it with the next check, within about 30 seconds. Streams that
start after that ask no server of the project any more, also not in the fallback
with Streamlink. A running stream keeps its proxies until it ends.

#### An HTTP proxy of your own

Twitch decides about ads by the address that asks for the playlist, for each
request. A proxy in a country where Twitch sells no ads therefore keeps the whole
stream free of them, for example a VPN container with an HTTP proxy. Enter it as
`http://host:port` or `http://user:password@host:port`, up to five separated by
commas, special characters in the password as `%40`, `%2C` and so on. The proxy
must support `CONNECT`; SOCKS does not work.

Opening the stream and its playlists go through it, a few kilobytes about every 2
seconds. The video comes straight from Twitch. The proxy has to be reachable as
long as the stream runs; when it is not, Twitcharr goes on without it. The
password appears in no log and no message, the address only in the result of "Test
proxies".

With a proxy of your own there is no second session over the public ones. The
hourly test and the fallback with Streamlink still ask the servers of the ttv.lol
project, unless "Public ttv.lol proxies in ad breaks" is off.

### Quality

With "Maximum quality" set to `Automatic`, the player downloads a test file from
Cloudflare before each start, for at most 2 seconds. It stops after about half a
second when the line is clearly fast enough. The stream gets the best quality
whose bitrate plus 50 % fits, 50 and 60 fps included. One more measurement is made
once, after the first check with channels.

The resolution and frame rate a stream starts with stay until it ends, again
because of the transcoding in Emby and Jellyfin. They follow what the line
usually carries, judged by the last five measurements. If it carries less at that
moment, a smaller quality is scaled up on the CPU, and the full one follows when
there is room.

The same happens when the line gets slow in between:

- Three of the last five segments took more than 70 % of their playing time to
  load, or one is about to come too late: the next quality that fits is loaded and
  scaled up.
- To get back, the player loads a segment that has a few seconds left a second
  time, in the full quality. If that arrives in time, it replaces the small one and
  the stream goes on in full quality. After a single slow download it does so at
  once, after several slow ones it waits 15 seconds.
- Each try in vain doubles the time until the next one, up to a minute. When the
  small segments suddenly load twice as fast as during those tries, it does not
  wait. If the full quality does not last 10 minutes, the 15 seconds double too, up
  to 4 minutes.
- A try that comes too late still shows what the line carries. If that is enough for
  a quality in between, this one is tried right after it. The stream only goes up to
  a quality in which a segment has arrived in time.
- If a quality does not load, the player asks for the same segment in another one.
  When that arrives and the first one still fails, the stream goes on in the other
  quality: at once if a second session could not load it either, otherwise after
  4 seconds. If a single segment is missing, just that one comes from another
  quality. The full quality is tried again and again all the while.
- Several Twitch streams share the line. The one with the highest bitrate gives
  way first, the one with the lowest goes up first.
- If the CPU is too slow for scaling, half the frame rate is used until there is
  room again. If that is still too much for 15 seconds, scaling is off for 10
  minutes. The stream then starts again in a smaller quality if the line does not
  carry the full one.

Scaling two seconds of 720p60 to 1080p60 took 0.7 seconds on a test machine with
four cores. It runs only while it is needed.

The measurement covers the internet line of the server. The way from Emby or
Jellyfin to the device is the media server's business.

### When the line or a server fails

If Twitch has not answered after 2.5 seconds, the same is asked for once more over
another connection, and the first answer counts. A server that does not answer or
reports errors is avoided for 5 minutes, as long as there is another one. A
session whose video does not load is replaced.

When the internet line is gone, the picture stops as soon as the reserve is used
up, but the stream stays open for up to 5 minutes. In tests with outages of up to
80 seconds it went on 0 to 2 seconds after the line was back. What would come more
than 12 seconds late is skipped, so the stream does not fall further and further
behind live.

### Unusual streams

Each segment is checked before it is handed on. If a streamer restarts the
encoder with another resolution or colour format, the stream is converted to the
format it started with. Channels Twitch delivers as fragmented MP4 are repacked to
MPEG-TS, and streams without sound get a silent track, so nothing changes in the
middle of a stream.

When a streamer begins a new broadcast, the old one is played to its end, and
Dispatcharr then starts the player again for the new one. The same happens when
Twitch lists new video for 10 seconds and none of it follows what was played last.

## Guide

| Programme | When |
|---|---|
| `Gronkh • Minecraft • 12,345 viewers` | The channel is live. The description has the title, link, category, viewers, uptime and bio. For channels under "Record automatically" the title has no viewers, because the recording is named after it. |
| `⚫ Offline` | The channel is offline. The picture is the streamer's own offline picture, otherwise the avatar. |
| `⏰ Coming up at 19:00 • <title>` | A planned stream starts within the lead time. |
| `⏰ Scheduled since 19:00 • <title>` | It should have started less than an hour ago. |
| `📅 Gronkh • <title>` | A planned stream of the next 7 days, with time, title and category. |

Planned streams come from the public Twitch schedule
(`https://api.twitch.tv/helix/schedule/icalendar`), which needs no sign-in. Weekly
series, cancelled and moved dates are taken into account.

A live programme ends at the planned end of the stream, or when the next planned
one begins, or after 24 hours; it is extended as long as the channel is live.
Planned streams carry the XMLTV mark `<new />`, for which Emby and Jellyfin show a
badge of their own.

When "Show offline channels" is off, a channel with a planned stream appears at
the beginning of the lead time and stays until the stream goes live, at most one
hour past the planned start.

The guide is written to Dispatcharr's database and to `twitch.xmltv` in the data
folder.

## What happens in the background

One of Dispatcharr's Celery processes checks every 30 seconds what is due. None of
this runs in the web server, so the interface stays responsive.

| What | When |
|---|---|
| Ask Twitch who is live | Every 30 seconds, all channels together. Twitch offers no notifications without an account. |
| Write channels and guide | When something visible has changed, otherwise every 10 minutes for the viewer counts. Going live counts at once, going offline after it was confirmed about 30 seconds later. |
| Have Emby/Jellyfin read the guide | When the guide has visibly changed, at most once a minute, and at the latest after 20 hours. Viewer counts are no reason. |
| Channel logos in Emby/Jellyfin | When one has changed, and checked after each guide refresh. |
| Stream schedules | About once an hour per channel. |
| Measure the line | Once, while there is no measurement yet and "Maximum quality" is `Automatic`. After that only when a stream starts. |
| ttv.lol | Once an hour a test which servers of the project answer, sooner again as long as none has. Only while one of your channels is live and the public proxies are on. |
| Updates from GitHub | Once a day, only when you have switched them on, see the next section. |

If Twitch does not answer for a channel or a rule, everything stays as it was. A
channel that was live counts as offline after 6 hours without an answer. A
suspended or renamed streamer counts as offline, and the channel is removed only
after 14 days. A channel with a recording or a recording rule in Dispatcharr's own
DVR is not removed at all, because Dispatcharr would delete the recordings with
it. That also holds for channels of a rule you take out of the field. Only a name
you take out goes at once, with everything that belongs to its channel.

### Updates from GitHub

Twitch changes from time to time which sessions get ads, and the ttv.lol project
changes its servers. With "Daily updates from GitHub" on, the playback follows
without a new version of Twitcharr. It then downloads once a day:

- [`player-types.json`](player-types.json) from this repository, the kinds of
  sessions that get few ads
- the list of proxies of the streamlink-ttvlol project
- a new release of its plugin, once the SHA-256 digest matches

The setting is off until you switch it on, because Twitcharr does not ask GitHub
without your consent. GitHub sees your address and the name Twitcharr, nothing
else is sent. "Sync now" renews them at once, whether the setting is on or off.
The list of proxies is left out when the ad blocker or the public proxies are off.

Two pictures of the guide are in this repository, too: the one for "Coming up" and
the one for channels without an avatar. Whatever shows the guide loads them from
GitHub.

New versions of Twitcharr itself come through Dispatcharr's plugin page.

## Emby and Jellyfin in detail

With "Emby / Jellyfin URL" and "API key" set, Twitcharr uses the API of Emby 4.x
or Jellyfin 10.8 and newer:

- Guide: it starts the task "Refresh Guide". Jellyfin keeps a downloaded guide for
  an hour and would read the old one again, so Twitcharr saves the guide source
  there once more, unchanged; that clears the copy.
- Tuner (Emby only): every M3U tuner with the tag `Twitch` gets the address from
  [Quick setup](#emby-and-jellyfin). Host and port stay.
- Logos: both servers keep the first logo of a channel, so Twitcharr uploads the
  current one. Channels are matched by name; a name that exists twice is skipped.

If the server redirects to another address, Twitcharr does not send the API key
there. The message names the address to enter instead.

### Automatic recording

"Record automatically" takes Twitch names or `*` for all channels. The DVR of the
media server then records each stream from going live to going offline. It needs
URL and API key and a recording folder in the media server. Tested with Jellyfin
12.4. Emby uses the same calls, but recording there is untested.

- The recording is named like the programme at its start, for example
  `Gronkh • Minecraft`.
- If the stream breaks off for more than a minute, the recording continues in a new
  file.
- If you cancel a recording in the media server, it is not started again until the
  next stream. If you started one yourself, Twitcharr takes it over and ends it
  when the streamer goes offline.
- "Uninstall", switching the plugin off and emptying the field end the recordings.
  The files stay.

## Files

Twitcharr keeps its data in `_data/twitcharr` next to the plugin folders, on
Dispatcharr's `/data` volume.

| File | Content |
|---|---|
| `twitch.xmltv` | The guide. |
| `lineup.json` | What is known about each channel, so an outage at Twitch changes nothing. |
| `player.json`, `twitcharr.streamlinkrc` | Settings for the player. `player.json` holds the address of your own proxy. With a password in it, only the owner of the data folder can read the file. If the folder belongs to root, everyone in the container can. |
| `schedule_cache.json` | The planned streams of each channel. |
| `.scheduler_state.json` | When what was done last, and with what result. |
| `auto_quality.json` | The last bandwidth measurements. |
| `player/` | Per channel: the last session and picture format, for a faster start. Also how fast this machine scales a picture. |
| `running/` | One small file per running stream. |
| `streamlink_plugins/`, `ttvlol-proxies.txt` | The ttv.lol plugin and its server list. |
| `player-types.json` | The list of player types from this repository, see [Ads](#ads). |

Up to version 1.4.5 the data was in `/app/data/plugins/twitcharr`, which is lost
when the container is replaced. It is copied once; the old folder can be deleted.

## Troubleshooting

| Problem | What to do |
|---|---|
| No channels appear | Press "Sync now" and read the message. It names every entry that could not be used. |
| Channels do not come back after "Uninstall" | Press "Sync now". Until then automatic updates are paused. |
| Every start takes 4 seconds and more | In Dispatcharr's proxy settings, set "New Client Buffer (seconds)" to 6, its default, or "Stream Ready Buffer Wait (seconds)" to 1. |
| The ad break card appears often | The channel has no public recording, and Twitch puts the ads into every other session as well. "Test proxies" shows whether the proxies answer. |
| The picture is small or soft | The line was slow when the stream started, or something else is using it. The full quality comes back when there is room. The log says which quality is playing and why. |
| Emby or Jellyfin shows an old guide | Enter URL and API key, then press "Refresh Emby / Jellyfin". |
| A stream does not start | Look for lines with `Twitcharr:` in Dispatcharr's log. |

These lines tell what the player does, for example:

```text
Twitcharr: stream runs after 1.9 s with 1080p60 from Twitch directly
Twitcharr: Twitch announces an ad of 90 s in this stream, it is not shown
Twitcharr: ad break over, the live stream goes on (88 s from the recording)
Twitcharr: stream quality 1080p60 -> 720p60: loads too slowly (3 of the last 5 segments, 5.1 Mbit/s)
```

## Sources

- [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr)
- [streamlink-ttvlol](https://github.com/2bc4/streamlink-ttvlol)
- [Streamlink's Twitch plugin](https://streamlink.github.io/latest/cli/plugins/twitch.html)
- [Jellyfin's API for scheduled tasks](https://api.jellyfin.org/#tag/ScheduledTasks)

## License

MIT, see [LICENSE](LICENSE).

## Support the developer

This plugin is free and open source, and I maintain it in my spare time. If it is
useful to you, a small donation would make me happy.

<p align="center">
  <a href="https://paypal.me/eliasbruno123">
    <img src="https://img.shields.io/badge/Donate%20with-PayPal-0070BA?style=for-the-badge&logo=paypal&logoColor=white" alt="Donate with PayPal">
  </a>
</p>
