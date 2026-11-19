import secrets
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from callback_runtime import CallbackRuntime,tunnel_environment
from integrations import Invalid


class CallbackRuntimeTests(unittest.TestCase):
    def test_windows_tunnel_uses_existing_proxy_without_changing_environment(self):
        import os
        with patch.dict(os.environ,{'KEEP':'yes','TUNNEL_TOKEN':'fixture-secret'},clear=True),patch('callback_runtime.os.name','nt'),patch('callback_runtime.urllib.request.getproxies',return_value={'http':'http://127.0.0.1:7890','https':'http://127.0.0.1:7890'}):
            env=tunnel_environment()
            self.assertEqual(env['HTTPS_PROXY'],'http://127.0.0.1:7890')
            self.assertEqual(env['HTTP_PROXY'],'http://127.0.0.1:7890')
            self.assertEqual(env['KEEP'],'yes');self.assertNotIn('TUNNEL_TOKEN',env)
            self.assertNotIn('HTTPS_PROXY',os.environ)

    def test_explicit_proxy_environment_takes_precedence(self):
        import os
        with patch.dict(os.environ,{'https_proxy':'http://127.0.0.1:8888'},clear=True),patch('callback_runtime.os.name','nt'),patch('callback_runtime.urllib.request.getproxies',return_value={'https':'http://127.0.0.1:7890'}):
            env=tunnel_environment()
            self.assertEqual([v for k,v in env.items() if k.upper()=='HTTPS_PROXY'],['http://127.0.0.1:8888'])

    def test_receipts_are_bounded_redacted_metadata_and_survive_restart(self):
        directory=Path(__file__).resolve().parents[1]/'.test-artifacts'/('callback-receipts-'+secrets.token_hex(5))
        runtime=CallbackRuntime(directory,18765)
        for i in range(30):runtime.record_callback('/api/bridge/result',401 if i%2 else 200,'authorization_placeholder' if i%2 else 'accepted')
        self.assertEqual(len(runtime.callback_history()),20)
        restored=CallbackRuntime(directory,18765)
        self.assertEqual(restored.callback_history(),runtime.callback_history())
        for e in restored.callback_history():self.assertEqual(set(e),{'time','route','status','reason'})
        restored.record_callback('/api/bridge/result',401,'authorization_placeholder')
        self.assertEqual(restored.callback_history(),runtime.callback_history())

    def test_startup_is_local_and_tunnel_requires_boolean_confirmation(self):
        directory=Path(__file__).resolve().parents[1]/'.test-artifacts'/('callback-runtime-'+secrets.token_hex(5))
        with patch('callback_runtime.subprocess.Popen') as launch:
            runtime=CallbackRuntime(directory,18765)
            self.assertFalse(runtime.snapshot()['running'])
            for data in ({},{'confirmed':False},{'confirmed':1},{'confirmed':True,'url':'http://127.0.0.1:18765'}):
                with self.assertRaises(Invalid):runtime.start(data)
            launch.assert_not_called()
            self.assertFalse(directory.exists())


if __name__=='__main__':unittest.main()
