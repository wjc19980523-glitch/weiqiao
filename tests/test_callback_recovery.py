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

