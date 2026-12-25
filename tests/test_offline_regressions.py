"""Offline audit only: no Twitch, Emby, Jellyfin or Dispatcharr calls.
Six previously reproduced defects are asserted as ordinary regressions after the local patch.
"""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from twitcharr import media_server, recorder, schedule, epg
import sys, types, os
from types import SimpleNamespace
if sys.platform == "win32":
    # Import the pure policy helper only. Any use of actual POSIX locking fails.
    sys.modules["fcntl"] = types.ModuleType("fcntl")
from twitcharr import plugin


class FakeServer:
    def __init__(self, *_a, **_kw): self.deadline = float('inf')
    timers = []
    def get(self, path, **_kw):
        if path == '/LiveTv/Timers': return self.timers
        if path == '/LiveTv/Channels': return []
        raise AssertionError(path)
    def call(self, method, path):
        assert method == 'DELETE' and path == '/LiveTv/Timers/fake'
        return SimpleNamespace(status_code=204)


def check(entries, *, dropping=(), untouched=(), dropped=None):
    from twitcharr.lineup import Lineup
    lineup = Lineup(dropping=list(dropping), untouched=set(untouched), dropped=dropped or {})
    return plugin._Check(lineup, [], entries, {}, [], [], [])


class BaselineTests(unittest.TestCase):
    def test_schedule_dst_and_exdate(self):
        data = '''BEGIN:VCALENDAR
BEGIN:VEVENT
UID:series
DTSTART;TZID=Europe/Berlin:20260322T190000
DTEND;TZID=Europe/Berlin:20260322T210000
RRULE:FREQ=WEEKLY;COUNT=3
EXDATE;TZID=Europe/Berlin:20260329T190000
SUMMARY:Sunday stream
END:VEVENT
END:VCALENDAR'''
        results = schedule.parse_icalendar(data,
            window_start=datetime(2026, 3, 21, tzinfo=timezone.utc),
            window_end=datetime(2026, 4, 6, tzinfo=timezone.utc))
        self.assertEqual([x.start.isoformat() for x in results],
                         ['2026-03-22T18:00:00+00:00', '2026-04-05T17:00:00+00:00'])
        self.assertEqual([x.title for x in results], ['Sunday stream'] * 2)

    def test_schedule_cache(self):
        calls = []
        data = '''BEGIN:VCALENDAR
BEGIN:VEVENT
UID:single
DTSTART:20261225T210000Z
DTEND:20261225T220000Z
SUMMARY:Friday stream
END:VEVENT
END:VCALENDAR'''
        now = datetime(2026, 12, 25, 18, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as td, patch.object(os, "fchmod", return_value=None, create=True) if sys.platform == "win32" else __import__("contextlib").nullcontext():
            def download(uid):
                calls.append(uid)
                return data
            first = schedule.load_schedules({'tester': '42'}, td, now=now, downloader=download)
            second = schedule.load_schedules({'tester': '42'}, td, now=now, downloader=download)
            self.assertEqual(first, second)
            self.assertEqual(calls, ['42'])

    def test_recorder_utc_timestamp(self):
        self.assertEqual(recorder._parse_time('2026-12-25T18:00:00.1234567Z'),
                         datetime(2026, 12, 25, 18, 0, 0, 123456, tzinfo=timezone.utc))

    def test_record_setting(self):
        self.assertEqual(recorder.parse_record_setting('tester, https://www.twitch.tv/guest; *'),
                         ({'tester', 'guest'}, True))

    def test_tuner_scope(self):
        self.assertTrue(media_server._is_twitcharr_tuner_host({'Type':'M3U', 'ProviderOptions': {'RequiredTags':['Twitch']}}))
        self.assertFalse(media_server._is_twitcharr_tuner_host({'Type':'M3U', 'ProviderOptions': {'RequiredTags':['other']}}))
        self.assertEqual(media_server._safe_m3u_url('http://dispatcharr:9191/old', '/output/m3u?format=ts'),
                         'http://dispatcharr:9191/output/m3u?format=ts')

    def test_normal_url_redacted(self):
        self.assertEqual(media_server._normalize_url('https://user:FAKE@localhost:8096/emby?api_key=FAKE'),
                         'https://localhost:8096/emby')

    def test_cancelled_timer_404_preserves_user_stop(self):
        with patch.object(recorder, 'Server', FakeServer), patch.object(recorder, '_start_recording', side_effect=AssertionError('must not restart')):
            state, actions = recorder.sync_recordings(base_url='http://example.invalid', api_key='FAKE',
                entries=[{'login':'tester', 'live':True}], wanted={'tester'},
                recordings={'tester':{'timer_id':'fake', 'active':True}})
        self.assertTrue(state['tester']['stopped_by_user'])
        self.assertEqual(actions[0]['action'], 'cancelled-in-media-server')


    def test_offline_programmes_off_keeps_only_future_schedule(self):
        now = datetime(2026, 12, 25, 18, 0, tzinfo=timezone.utc)
        entry = {'login':'tester', 'display_name':'Tester', 'live':False, 'offline_programmes':False,
                 'title':'Offline', 'description':'', 'schedule':[{'start':'2026-12-25T19:00:00+00:00',
                 'end':'2026-12-25T20:00:00+00:00', 'title':'Planned', 'time_zone':'UTC'}]}
        with patch.object(epg, '_clock', return_value='19:00'), patch.object(epg, '_day_and_clock', return_value='19:00'):
            programmes = epg.programmes_for_entry(entry, now)
        self.assertEqual(len(programmes), 1)
        self.assertTrue(programmes[0]['scheduled'])
        self.assertFalse(programmes[0]['live'])
        self.assertGreater(programmes[0]['start'], now)

class RegressionTests(unittest.TestCase):
    def test_recorder_preserves_fractional_nonzero_offset(self):
        got = recorder._parse_time('2026-12-25T18:00:00.1234567+02:00')
        self.assertEqual(got.astimezone(timezone.utc),
                         datetime(2026, 12, 25, 16, 0, 0, 123456, tzinfo=timezone.utc))

    def test_invalid_port_never_returns_raw_url_with_fake_key(self):
        got = media_server._normalize_url('http://example.invalid:bad?api_key=FAKE_TEST_KEY')
        self.assertNotIn('FAKE_TEST_KEY', got)

    def test_tuner_malformed_value_is_nonfatal(self):
        self.assertEqual(media_server._safe_m3u_url('http://[invalid', '/output/m3u'), '')

    def test_dvr_star_does_not_keep_removed_channel_after_complete_lookup(self):
        settings = {'auto_record':'*', 'channels':'kept', 'media_server_url':'http://example.invalid', 'media_server_api_key':'FAKE'}
        state = {'recordings':{'removed':{'timer_id':'fake'}}}
        wanted = plugin._recordings_wanted(settings, state['recordings'], check([{'login':'kept','live':True}], dropped={'removed': {'named': True}}))
        self.assertEqual(wanted, {'kept'})

    def test_cancelled_status_not_restarted(self):
        class FakeAPI(FakeServer):
            timers = [{'Id':'fake', 'Status':'Cancelled'}]
        stub = {'status':'started', 'timer_id':'new', 'channel_id':'fake-channel', 'program_id':'prog', 'name':'test', 'ends_at': 2000000000}
        with patch.object(recorder, 'Server', FakeAPI), patch.object(recorder, '_start_recording', return_value=stub) as start:
            state, actions = recorder.sync_recordings(base_url='http://example.invalid', api_key='FAKE',
                entries=[{'login':'tester', 'live':True}], wanted={'tester'},
                recordings={'tester':{'timer_id':'fake', 'active':True}})
        start.assert_not_called()


    def test_recorded_stream_first_minute_has_stable_guide_identity(self):
        entry = {'live': True, 'record': True, 'started_at':'2026-12-25T18:00:00+00:00'}
        first = epg._programme_window(entry, datetime(2026, 12, 25, 18, 0, 5, tzinfo=timezone.utc))[0]
        second = epg._programme_window(entry, datetime(2026, 12, 25, 18, 0, 35, tzinfo=timezone.utc))[0]
        self.assertEqual(first, second)

    def test_explicit_partial_lookup_retains_selected_previous_recording(self):
        settings = {'auto_record':'*', 'channels':'kept,missing', 'media_server_url':'http://example.invalid', 'media_server_api_key':'FAKE'}
        state = {'recordings':{'missing':{'timer_id':'fake'}}}
        wanted = plugin._recordings_wanted(settings, state['recordings'], check([{'login':'kept','live':True}], untouched={'missing'}))
        self.assertEqual(wanted, {'kept', 'missing'})

    def test_discovery_change_does_not_cancel_unconfirmed_recording(self):
        settings = {'auto_record':'*', 'channels':'top:10', 'media_server_url':'http://example.invalid', 'media_server_api_key':'FAKE'}
        state = {'recordings':{'old':{'timer_id':'fake'}}}
        wanted = plugin._recordings_wanted(settings, state['recordings'], check([{'login':'new','live':True}], untouched={'old'}))
        self.assertEqual(wanted, {'new', 'old'})

    def test_malformed_tuner_port_is_nonfatal(self):
        self.assertEqual(media_server._safe_m3u_url('http://example.invalid:bad', '/output/m3u'), '')

    def test_recoverable_recording_error_still_restarts(self):
        class FakeAPI(FakeServer):
            timers = [{'Id':'fake', 'Status':'Error'}]
        stub = {'status':'started', 'timer_id':'new', 'channel_id':'fake-channel', 'program_id':'prog', 'name':'test', 'ends_at': 2000000000}
        with patch.object(recorder, 'Server', FakeAPI), patch.object(recorder, '_start_recording', return_value=stub) as start:
            state, actions = recorder.sync_recordings(base_url='http://example.invalid', api_key='FAKE',
                entries=[{'login':'tester', 'live':True}], wanted={'tester'},
                recordings={'tester':{'timer_id':'fake', 'active':True}})
        start.assert_called_once()
        self.assertEqual(state['tester']['timer_id'], 'new')

if __name__ == '__main__':
    unittest.main(verbosity=2)
