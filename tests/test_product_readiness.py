"""Synthetic readiness checks: no real channels, recordings or network."""
import contextlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

if sys.platform == "win32":
    sys.modules.setdefault("fcntl", types.ModuleType("fcntl"))
from twitcharr import plugin
# Dispatcharr aliases its plugin package at runtime; patch the exact relative imports.
package = __import__(plugin.__package__, fromlist=["lineup", "streamlink_setup", "epg"])
lineup = package.lineup
streamlink_setup = package.streamlink_setup
epg = package.epg


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        work = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.settings = {'data_dir': work}
        self.marker = Path(work) / "lineup.json"
        self.marker.write_text("{}", encoding="utf-8")
        self.wait = self.stack.enter_context(patch.object(plugin, '_wait_for_job_lock'))
        self.release = self.stack.enter_context(patch.object(plugin, '_release_job_lock'))
        self.pause = self.stack.enter_context(patch.object(plugin, '_set_paused'))
        self.stop = self.stack.enter_context(patch.object(plugin, '_stop_scheduler'))
        self.end = self.stack.enter_context(patch.object(plugin, '_release_recordings', return_value=[]))
        self.memory = self.stack.enter_context(patch.object(plugin, '_lineup_memory', return_value={}))
        self.delete = self.stack.enter_context(patch.object(streamlink_setup, 'uninstall_managed_objects', return_value={'channels_deleted': 3}))
        self.refresh = self.stack.enter_context(patch.object(plugin, '_trigger_media_server', return_value={'status':'ok'}))
        self.jobs = ['action', 'epg_refresh', 'media_server', 'upkeep']

    def assert_no_cleanup(self):
        for op in (self.pause, self.stop, self.end, self.memory, self.delete, self.refresh):
            op.assert_not_called()
        self.assertTrue(self.marker.exists())

    def test_every_lock_timeout_preserves_state_and_releases_partial_locks(self):
        for index, job in enumerate(self.jobs):
            with self.subTest(job=job):
                self.wait.reset_mock(); self.release.reset_mock()
                self.wait.side_effect = [f'lock-{name}' for name in self.jobs[:index]] + ['']
                result = plugin._run_uninstall(self.settings)
                self.assertEqual(result['status'], 'partial')
                self.assertEqual(result['busy_job'], job)
                self.assertFalse(result['cleanup_started'])
                self.assertIn('Cleanup not started', result['message'])
                self.assertEqual([x.args[1] for x in self.wait.call_args_list], self.jobs[:index+1])
                self.assertEqual([x.args[0] for x in self.release.call_args_list], [f'lock-{name}' for name in reversed(self.jobs[:index])])
                self.assert_no_cleanup()

    def test_success_waits_for_every_lock_then_pauses_and_releases_after_refresh(self):
        sequence=[]
        self.wait.side_effect=lambda settings,job,seconds: sequence.append(f'lock:{job}') or job
        self.pause.side_effect=lambda *a: sequence.append('pause')
        self.stop.side_effect=lambda: sequence.append('stop')
        self.end.side_effect=lambda *a: sequence.append('recordings') or []
        self.delete.side_effect=lambda *a: sequence.append('delete') or {'channels_deleted': 3}
        def refresh(*a, **kw):
            self.assertFalse(self.marker.exists(), "lineup memory must be cleared before refresh")
            sequence.append("refresh")
            return {"status": "ok"}
        self.refresh.side_effect=refresh
        self.release.side_effect=lambda job: sequence.append(f'release:{job}')
        result=plugin._run_uninstall(self.settings)
        self.assertEqual(result['status'],'ok')
        self.assertTrue(result['cleanup_started'])
        self.pause.assert_called_once_with(self.settings,True)
        self.assertEqual(sequence,[f'lock:{x}' for x in self.jobs]+['pause','stop','recordings','delete','refresh']+[f'release:{x}' for x in reversed(self.jobs)])

    def test_exception_during_lock_wait_does_not_change_state(self):
        self.wait.side_effect=['action','epg_refresh',OSError('synthetic lock failure')]
        with self.assertRaises(OSError): plugin._run_uninstall(self.settings)
        self.assertEqual([x.args[0] for x in self.release.call_args_list],['epg_refresh','action'])
        self.assert_no_cleanup()

    def test_exception_after_pause_releases_all_locks_and_leaves_retry_paused(self):
        self.wait.side_effect=self.jobs[:]
        self.delete.side_effect=RuntimeError('synthetic database failure')
        with self.assertRaises(RuntimeError): plugin._run_uninstall(self.settings)
        self.pause.assert_called_once_with(self.settings,True)
        self.assertEqual([x.args[0] for x in self.release.call_args_list],self.jobs[::-1])
        self.assertTrue(self.marker.exists());self.refresh.assert_not_called()

    def test_partial_cleanup_reports_recording_failure_truthfully(self):
        self.wait.side_effect=self.jobs[:]
        self.end.return_value=['fixture']
        self.refresh.return_value={'status':'error','message':'temporary failure'}
        result=plugin._run_uninstall(self.settings)
        self.assertEqual(result['status'],'partial')
        self.assertTrue(result['cleanup_started'])
        self.assertIn('End these recordings',result['message'])
        self.assertIn('temporary failure',result['message'])

    def test_busy_cleanup_retry_is_safe(self):
        self.wait.side_effect=['action','']
        first=plugin._run_uninstall(self.settings)
        self.assertFalse(first['cleanup_started']);self.assert_no_cleanup()
        self.wait.side_effect=self.jobs[:]
        second=plugin._run_uninstall(self.settings)
        self.assertTrue(second['cleanup_started']);self.delete.assert_called_once()


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.instance=object.__new__(plugin.Plugin)
        self.stack=contextlib.ExitStack();self.addCleanup(self.stack.close)
        self.validation=self.stack.enter_context(patch.object(plugin,'_validate_settings',return_value={'errors':[],'warnings':[]}))
        self.stack.enter_context(patch.object(plugin,'_migrate_legacy_settings',return_value=False))
        self.progress=Mock()
        self.ctx={'settings':{},'report_progress':self.progress}

    def test_action_progress_matches_status(self):
        for status,text in [('ok','Completed'),('partial','Not fully completed: see result'),('error','Action failed: see result'),('skipped','Skipped: see result')]:
            with self.subTest(status=status),patch.object(plugin,'_run_uninstall',return_value={'status':status,'message':'fixture'}):
                result=self.instance.run('uninstall',{},self.ctx)
                self.assertEqual(result['status'],status)
                self.progress.assert_called_with(100,text)

    def test_invalid_settings_progress_not_success(self):
        self.validation.return_value={'errors':['invalid fixture'],'warnings':[]}
        result=self.instance.run('setup',{},self.ctx)
        self.assertEqual(result['status'],'error')
        self.progress.assert_called_with(100,'Action not completed: invalid settings')

    def test_busy_action_progress_not_success(self):
        with patch.object(plugin,'_sync_action',side_effect=plugin._Busy('fixture busy')):
            result=self.instance.run('setup',{},self.ctx)
        self.assertEqual(result['status'],'partial')
        self.progress.assert_called_with(100,'Not completed: another task is running')

    def test_empty_setup_never_writes_lineup_or_claims_success(self):
        with tempfile.TemporaryDirectory() as work, contextlib.ExitStack() as stack:
            def stub(obj,name,**kw): return stack.enter_context(patch.object(obj,name,**kw))
            stub(plugin,'_ensure_schedule_running',return_value={})
            stub(plugin,'_settings_have_twitch_inputs',return_value=False)
            stub(plugin,'_write_player_files_anew')
            stub(plugin,'_update_stream_profile',return_value=types.SimpleNamespace(id=42))
            stub(streamlink_setup,'get_or_create_media_server_output_profile',return_value=types.SimpleNamespace(id=43))
            stub(streamlink_setup,'media_server_integration_info',return_value={'media_server_m3u_path':'/fixture'})
            stub(epg,'get_or_create_epg_source',return_value=types.SimpleNamespace(id=44))
            sync=stub(plugin,'_run_sync_channels')
            result=plugin._run_setup({'data_dir':work},github=False)
            self.assertEqual(result['status'],'partial');self.assertIn('No channels configured',result['message']);sync.assert_not_called()

    def test_paused_scheduler_does_not_resume_jobs_waiting_before_cleanup(self):
        with patch.object(plugin,'_job_lock',return_value='locked'),patch.object(plugin,'_release_job_lock') as release,patch.object(plugin,'_automatic_work_allowed',return_value=False),patch.object(plugin,'_gather_entries',side_effect=AssertionError('unexpected network or data work')):
            self.assertIsNone(plugin._live_check({}));release.assert_called_once_with('locked')
        with patch.object(plugin,'_job_lock',return_value='locked'),patch.object(plugin,'_release_job_lock') as release,patch.object(plugin,'_automatic_work_allowed',return_value=False),patch.object(plugin,'_release_recordings',side_effect=AssertionError('unexpected recording work')):
            plugin._serve_media_server({},Mock());release.assert_called_once_with('locked')

if __name__ == '__main__': unittest.main(verbosity=2)
