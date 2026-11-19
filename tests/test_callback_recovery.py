"""Recovery cannot invent a tunnel or retain a mismatched callback permission."""
import hashlib
import json
from pathlib import Path
import secrets
import unittest
from unittest.mock import patch,MagicMock
import callback_runtime as runtime

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(__file__).resolve().parents[1]/'.test-artifacts'/('recovery-'+secrets.token_hex(6))
        self.directory=self.root/'callback-runtime';self.directory.mkdir(parents=True)
        self.exe=self.root/'fixture.exe';self.exe.write_bytes(b'fixture, never executed')
        self.url='https://local-fixture.trycloudflare.com';self.log=self.directory/'owned.log';self.log.write_text(self.url)
        self.record={'pid':123,'created':456,'url':self.url,'log':str(self.log),'upstream_port':18765}
        self.owner=self.directory/'owner.json';self.save();self.runtime=runtime.CallbackRuntime(self.root,18765)
        for target,value in [('callback_runtime.EXE',self.exe),('callback_runtime.SHA256',hashlib.sha256(self.exe.read_bytes()).hexdigest())]:
            p=patch(target,value);p.start();self.addCleanup(p.stop)
    def save(self):self.owner.write_text(json.dumps(self.record))
    def test_exact_survivor_restores_only_gateway_and_stop_uses_owned_handle(self):
        child=MagicMock();child.poll.return_value=None
        with patch('owned_process.OwnedProcess',return_value=child) as owned,patch('callback_runtime.CallbackServer') as server,patch('callback_runtime.subprocess.Popen') as spawn:
            self.assertTrue(self.runtime.recover(self.url+'/api/connection/result'))
            owned.assert_called_once_with(123,self.exe,456);server.assert_called_once_with(18769,18765,on_result=self.runtime.record_callback);spawn.assert_not_called()
            self.assertEqual(self.runtime.snapshot()['url'],self.url)
            self.runtime.stop();child.terminate.assert_called_once()
    def test_mismatched_callback_and_port_never_adopt(self):
        with patch('owned_process.OwnedProcess') as owned:
            self.assertFalse(self.runtime.recover('https://other.trycloudflare.com/api/connection/result'))
            self.record['upstream_port']=9999;self.save();self.assertFalse(self.runtime.recover(self.url+'/api/connection/result'));owned.assert_not_called()
    def test_outside_log_invalid_hash_and_pid_reuse_never_adopt(self):
        outside=self.root/'outside.log';outside.write_text(self.url)
        with patch('owned_process.OwnedProcess') as owned:
            self.record['log']=str(outside);self.save();self.assertFalse(self.runtime.recover(self.url+'/api/connection/result'));owned.assert_not_called()
        self.record['log']=str(self.log);self.save()
        with patch('callback_runtime.SHA256','wrong'),patch('owned_process.OwnedProcess') as owned:
            self.assertFalse(self.runtime.recover(self.url+'/api/connection/result'));owned.assert_not_called()
        with patch('owned_process.OwnedProcess',side_effect=ValueError('PID reused')),patch('callback_runtime.CallbackServer') as server:
            self.assertFalse(self.runtime.recover(self.url+'/api/connection/result'));server.assert_not_called()
    def test_missing_or_malformed_ownership_fails_closed(self):
        self.owner.write_text('{}');self.assertFalse(self.runtime.recover(self.url+'/api/connection/result'))
        self.owner.write_text('not json');self.assertFalse(self.runtime.recover(self.url+'/api/connection/result'))

    def test_live_pid_with_deleted_tunnel_is_not_a_usable_receiver(self):
        self.log.write_text(self.url+'\nINF Registered tunnel connection\nERR Unauthorized: Tunnel not found\n')
        child=MagicMock();child.poll.return_value=None
        with patch('owned_process.OwnedProcess',return_value=child),patch('callback_runtime.CallbackServer'),patch('callback_runtime.subprocess.Popen') as spawn:
            self.assertFalse(self.runtime.recover(self.url+'/api/connection/result'))
            state=self.runtime.snapshot()
            self.assertTrue(state['running']);self.assertTrue(state['needs_restart'])
            self.assertEqual(state['callback_url'],'');self.assertIn('已失效',state['detail'])
            self.runtime.snapshot();spawn.assert_not_called();child.terminate.assert_not_called()
            self.runtime.stop()

    def test_explicit_prepare_replaces_deleted_tunnel_but_reuses_healthy_process(self):
        self.log.write_text(self.url+'\nERR Unauthorized: Tunnel not found\n')
        child=MagicMock();child.poll.return_value=None
        fresh=MagicMock();fresh.poll.return_value=None
        with patch('owned_process.OwnedProcess',return_value=child),patch('callback_runtime.CallbackServer'),patch('callback_runtime.subprocess.Popen',return_value=fresh) as spawn:
            self.runtime.recover(self.url+'/api/connection/result')
            self.runtime.start({'confirmed':True})
            child.terminate.assert_called_once();spawn.assert_called_once()
            self.assertIs(self.runtime.process,fresh);self.assertFalse(self.runtime.snapshot()['needs_restart'])
            self.runtime.start({'confirmed':True});spawn.assert_called_once()
            self.runtime.stop()

    def test_later_registration_clears_error_and_old_registration_does_not(self):
        child=MagicMock();child.poll.return_value=None
        self.log.write_text(self.url+'\nINF Registered tunnel connection\nERR Unauthorized: Tunnel not found\n')
        with patch('owned_process.OwnedProcess',return_value=child),patch('callback_runtime.CallbackServer'):
            self.runtime.recover(self.url+'/api/connection/result')
            self.assertTrue(self.runtime.snapshot()['needs_restart'])
            with self.log.open('a') as f:f.write('INF Registered tunnel connection connection=fixture\n')
            self.assertFalse(self.runtime.snapshot()['needs_restart'])
            self.assertEqual(self.runtime.snapshot()['callback_url'],self.url+'/api/connection/result')
            self.runtime.stop()

    def test_failure_latches_if_rotating_log_tail_contains_only_retries(self):
        self.log.write_text(self.url+'\nERR Unauthorized: Tunnel not found\n')
        child=MagicMock();child.poll.return_value=None
        with patch('owned_process.OwnedProcess',return_value=child),patch('callback_runtime.CallbackServer'):
            self.runtime.recover(self.url+'/api/connection/result')
            with self.log.open('a') as f:f.write('INF Retrying connection\n'*4000)
            self.assertTrue(self.runtime.snapshot()['needs_restart'])
            self.assertEqual(self.runtime.snapshot()['callback_url'],'')
            self.runtime.stop()

