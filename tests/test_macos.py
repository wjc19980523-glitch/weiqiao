"""Mac integration contracts with fake OS APIs; no credentials or external sends."""
import ctypes as C
import importlib.util
import json
import os
from pathlib import Path
import struct
import tempfile
from contextlib import ExitStack
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import local_credentials
import macos_keychain
import macos_process
import runtime_platform

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('mac_bundle_builder',ROOT/'packaging/macos/build.py')
builder=importlib.util.module_from_spec(spec);spec.loader.exec_module(builder)


class MacTests(unittest.TestCase):
    def test_platform_assets_and_data_directory(self):
        with patch('runtime_platform.MAC',True):
            self.assertEqual(runtime_platform.default_data_dir(),Path.home()/'Library/Application Support/微桥')
        with patch('sys.platform','darwin'),patch('platform.machine',return_value='arm64'):
            runtime_platform.require_supported()
        with patch('sys.platform','darwin'),patch('platform.machine',return_value='x86_64'):
            with self.assertRaises(ValueError):runtime_platform.require_supported()

    def test_mac_token_uses_keychain_and_no_plaintext_file(self):
        with tempfile.TemporaryDirectory() as directory,patch('sys.platform','darwin'),patch('macos_keychain.token',return_value='unit-only-key') as keychain:
            local_credentials.save_bot_token(directory,'unit-only-key')
            keychain.assert_called_once_with(directory,'unit-only-key')
            self.assertEqual(list(Path(directory).iterdir()),[])
            self.assertEqual(local_credentials.bot_token(directory),'unit-only-key')

    def test_keychain_error_cannot_fall_back_to_another_credential(self):
        with patch('sys.platform','darwin'),patch.dict(os.environ,{'BOT_WEBHOOK_TOKEN':'environment-fixture'}):
            with patch('macos_keychain.token',side_effect=ValueError('locked')):
                self.assertEqual(local_credentials.bot_token('unit-directory'),'')
            with patch('macos_keychain.token',return_value=None):
                self.assertEqual(local_credentials.bot_token('unit-directory'),'environment-fixture')

    def keychain_library(self,found=True):
        self.stored=C.create_string_buffer(b'unit-keychain-value')
        def find(_keychain,_sl,_service,_al,_account,length,data,item):
            if not found:return -25300
            C.cast(item,C.POINTER(C.c_void_p))[0]=123
            if length is not None:C.cast(length,C.POINTER(C.c_uint32))[0]=len(b'unit-keychain-value')
            if data is not None:C.cast(data,C.POINTER(C.c_void_p))[0]=C.addressof(self.stored)
            return 0
        sec=SimpleNamespace(SecKeychainFindGenericPassword=Mock(side_effect=find),
            SecKeychainAddGenericPassword=Mock(return_value=0),SecKeychainItemModifyAttributesAndData=Mock(return_value=0),
            SecKeychainItemFreeContent=Mock(return_value=0))
        cf=SimpleNamespace(CFRelease=Mock())
        return sec,cf

    def test_keychain_ffi_read_releases_owned_resources(self):
        sec,cf=self.keychain_library()
        with patch('macos_keychain.C.CDLL',side_effect=[sec,cf]):
            self.assertEqual(macos_keychain.token('unit-directory'),'unit-keychain-value')
        sec.SecKeychainItemFreeContent.assert_called_once();cf.CFRelease.assert_called_once()
        self.assertEqual(self.stored.value,b'')

    def test_keychain_ffi_updates_existing_item_without_reading_secret(self):
        sec,cf=self.keychain_library()
        with patch('macos_keychain.C.CDLL',side_effect=[sec,cf]):macos_keychain.token('unit-directory','changed-fixture')
        sec.SecKeychainItemModifyAttributesAndData.assert_called_once();sec.SecKeychainAddGenericPassword.assert_not_called()
        self.assertIsNone(sec.SecKeychainFindGenericPassword.call_args.args[5])
        sec.SecKeychainItemFreeContent.assert_not_called();cf.CFRelease.assert_called_once()

    def test_keychain_ffi_adds_missing_item(self):
        sec,cf=self.keychain_library(False)
        with patch('macos_keychain.C.CDLL',side_effect=[sec,cf]):macos_keychain.token('unit-directory','new-fixture')
        sec.SecKeychainAddGenericPassword.assert_called_once();sec.SecKeychainItemModifyAttributesAndData.assert_not_called()
        account=sec.SecKeychainAddGenericPassword.call_args.args[4]
        self.assertEqual(len(account),64)

    def test_keychain_ffi_refuses_authorization_errors(self):
        sec,cf=self.keychain_library();sec.SecKeychainFindGenericPassword.side_effect=None
        sec.SecKeychainFindGenericPassword.return_value=-25293
        with patch('macos_keychain.C.CDLL',side_effect=[sec,cf]):
            with self.assertRaisesRegex(ValueError,'钥匙串'):macos_keychain.token('unit-directory','unit-key')
        sec.SecKeychainAddGenericPassword.assert_not_called();sec.SecKeychainItemModifyAttributesAndData.assert_not_called()

    def test_mac_process_refuses_reused_pid_and_wrong_executable(self):
        path=Path('unit-python').resolve()
        with patch('macos_process.identity',return_value=(path,123)):
            with self.assertRaises(ValueError):macos_process.MacOwnedProcess(100,path,122)
            with self.assertRaises(ValueError):macos_process.MacOwnedProcess(100,'another-executable',123)
            owned=macos_process.MacOwnedProcess(100,path,123)
        with patch('macos_process.identity',return_value=(path,124)),patch('os.kill') as kill,patch('macos_process.signal.SIGKILL',9,create=True):
            owned.terminate();owned.kill();self.assertIsNotNone(owned.poll());kill.assert_not_called()

    def test_mac_process_signals_only_current_owned_process(self):
        path=Path('unit-python').resolve()
        with patch('macos_process.identity',return_value=(path,123)),patch('os.kill') as kill:
            owned=macos_process.MacOwnedProcess(100,path,123);owned.terminate()
            kill.assert_called_once_with(100,macos_process.signal.SIGTERM)
            with self.assertRaises(Exception):owned.wait(0)

    def test_libproc_struct_layout_matches_apple_64bit_abi(self):
        self.assertEqual(C.sizeof(macos_process.BSDInfo),136)
        self.assertEqual(macos_process.BSDInfo.seconds.offset,120)
        self.assertEqual(macos_process.BSDInfo.microseconds.offset,128)

    def test_macho_architecture_and_minimum_os_are_checked(self):
        header=struct.pack('<8I',0xfeedfacf,0x100000c,0,2,1,24,0,0)
        command=struct.pack('<6I',0x32,24,1,15<<16,15<<16,0)
        self.assertEqual(builder.macho(header+command)['minimum_macos'],[15,0,0])
        wrong=bytearray(header+command);struct.pack_into('<I',wrong,4,0x1000007)
        with self.assertRaisesRegex(ValueError,'ARM64'):builder.macho(wrong)
        newer=header+struct.pack('<6I',0x32,24,1,16<<16,16<<16,0)
        with self.assertRaisesRegex(ValueError,'OS requirement'):builder.Bundle().add(builder.CODE+'tool',newer)

    def test_archive_paths_and_links_cannot_escape(self):
        for path in ('/outside','../outside','python/../outside','C:/outside','bad\\outside'):
            with self.assertRaises(ValueError):builder.clean_path(path)
        bundle=builder.Bundle()
        for target in (b'/etc/passwd',b'../../../../../../outside'):
            with self.assertRaises(ValueError):bundle.add(builder.PYTHON+'bin/python',target,link=True)

    def test_missing_private_data_and_missing_libraries_are_detected(self):
        bundle=builder.Bundle();bundle.add(builder.CODE+'data/console.sqlite3',b'not-a-db')
        with self.assertRaisesRegex(ValueError,'private|Private'):bundle.validate()
        bundle=builder.Bundle();bundle.add(builder.PYTHON+'bin/python',b'missing',link=True)
        with self.assertRaisesRegex(ValueError,'Dangling'):bundle.validate()

    def test_untrusted_launcher_record_fails_closed(self):
        import macos_launcher
        with tempfile.TemporaryDirectory() as directory:
            file=Path(directory)/'macos-console-owner.json'
            file.write_text(json.dumps({'pid':100,'created':None,'port':18765,'data_dir':str(Path(directory).resolve())}))
            with patch('owned_process.OwnedProcess') as owned:
                self.assertIsNone(macos_launcher.read_owner(file));owned.assert_not_called()

    def launcher(self,directory,child):
        import macos_launcher
        stack=ExitStack();self.addCleanup(stack.close)
        stack.enter_context(patch('sys.platform','darwin'))
        stack.enter_context(patch('macos_launcher.require_supported'))
        stack.enter_context(patch('macos_launcher.platform.mac_ver',return_value=('15.0',(),'arm64')))
        stack.enter_context(patch('macos_launcher.default_data_dir',return_value=Path(directory)))
        stack.enter_context(patch('macos_launcher.os.umask'))
        stack.enter_context(patch('macos_launcher.read_owner',return_value=child))
        stack.enter_context(patch.dict('sys.modules',{'fcntl':SimpleNamespace(flock=Mock(),LOCK_EX=2)}))
        return macos_launcher

    def test_reopening_existing_mac_app_does_not_start_another_backend(self):
        with tempfile.TemporaryDirectory() as directory:
            launcher=self.launcher(directory,Mock())
            with patch('macos_launcher.running',return_value=True),patch('subprocess.Popen') as popen,patch('subprocess.run') as run:
                launcher.run();popen.assert_not_called()
                self.assertEqual(run.call_args.args[0],['/usr/bin/open','http://127.0.0.1:18765/'])

    def test_first_mac_launch_is_detached_and_writes_exact_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            launcher=self.launcher(directory,None);child=Mock(pid=345)
            with patch('macos_launcher.running',side_effect=[False,True]),patch('subprocess.Popen',return_value=child) as popen,patch('subprocess.run'),patch('owned_process.OwnedProcess',return_value=SimpleNamespace(created=987654)):
                launcher.run()
            record=json.loads((Path(directory)/'macos-console-owner.json').read_text())
            self.assertEqual(record['pid'],345);self.assertEqual(record['created'],987654)
            self.assertTrue(popen.call_args.kwargs['start_new_session'])
            command=popen.call_args.args[0]
            self.assertEqual(command[-2:],['--data-dir',directory]);self.assertIn('-E',command);self.assertIn('-s',command)

    def test_mac_stop_refuses_stale_owner_before_touching_native_service(self):
        with tempfile.TemporaryDirectory() as directory:
            launcher=self.launcher(directory,None)
            (Path(directory)/'macos-console-owner.json').write_text('{}')
            with patch('native_runtime.lifecycle') as lifecycle:
                with self.assertRaisesRegex(ValueError,'无法核验'):launcher.run(stop=True)
                lifecycle.assert_not_called()

    def test_mac_stop_waits_for_owned_backend_before_stopping_wechat(self):
        with tempfile.TemporaryDirectory() as directory:
            child=Mock();launcher=self.launcher(directory,child)
            (Path(directory)/'macos-console-owner.json').write_text('{}')
            def lifecycle(action,data):
                child.terminate.assert_called_once();child.wait.assert_called_once_with(timeout=120)
                self.assertEqual(action,'stop');self.assertEqual(data,Path(directory))
            with patch('native_runtime.lifecycle',side_effect=lifecycle):launcher.run(stop=True)
            self.assertFalse((Path(directory)/'macos-console-owner.json').exists())


if __name__=='__main__':unittest.main()
