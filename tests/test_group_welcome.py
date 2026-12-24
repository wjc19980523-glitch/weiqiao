"""Unit tests for new-member group welcome with real WeChat @mentions."""
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_wechat import AgentWeChatAdapter, PREFIX
from connections import Connections
from db import Store
from group_welcome import DEFAULT_TEMPLATES, GroupWelcome
from integrations import Invalid
from native_connection import NativeWeChatConnection
from real_bridge import RealBotBridge
from service import Service
from wechat import ACCOUNT, ProtocolError


class FakeAdapter:
    capabilities = {'text': True, 'image': True, 'voice': True}

    def __init__(self, members):
        self.members = list(members)
        self.sends = []
        self.refreshes = []
        self.fail_once_400 = False

    def health(self):
        return True

    def account(self):
        return {'id': 'console-test', 'authenticated': True, 'connection': 'online', 'ownUsername': 'wxid_bot'}

    def group_members(self, room_id):
        return list(self.members)

    def refresh_group_members(self, room_id):
        self.refreshes.append(room_id)
        return {'id': 'op-refresh', 'state': 'queued'}

    def send(self, kind, wxid, target, text, idempotency_key, *, quote=None, mentions=None):
        if self.fail_once_400:
            self.fail_once_400 = False
            err = ProtocolError('mention_member_unavailable')
            err.status_code = 409
            raise err
        self.sends.append({
            'kind': kind,
            'wxid': wxid,
            'target': target,
            'text': text,
            'key': idempotency_key,
            'mentions': list(mentions) if mentions is not None else None,
        })
        return str(9000000000 + len(self.sends))


class GroupWelcomeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'console.sqlite3')
        self.service = Service(self.store)
        self.connections = Connections(self.store)
        self.adapter = FakeAdapter([
            {'id': 'wxid_bot', 'mention_name': 'Cheng'},
            {'id': 'wxid_old1', 'mention_name': '老成员一'},
            {'id': 'wxid_old2', 'mention_name': '老成员二'},
        ])
        self.wechat = NativeWeChatConnection(self.store, self.service, self.adapter)
        self.wechat.update(
            wxid='wxid_bot',
            nickname='Cheng',
            state='online',
            last_verified=time.time(),
            target='10001@chatroom',
            expected_group='测试交流群',
            receive_enabled=True,
            receive_since=int(time.time()),
            rooms=[{'id': '10001@chatroom', 'local_id': 'wechat:10001@chatroom', 'name': '测试交流群'}],
        )
        with self.store.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO groups VALUES('wechat:10001@chatroom', ?, '测试交流群', 0, 1, 1, 0)",
                (ACCOUNT,),
            )
        self.bridge = RealBotBridge(self.store, self.connections, self.wechat)
        self.welcome = self.bridge.welcome

    def tearDown(self):
        self.tmp.cleanup()

    def test_baseline_does_not_welcome_existing_members_and_welcomes_newcomers(self):
        self.assertEqual(len(DEFAULT_TEMPLATES), 6)
        self.assertTrue(self.welcome.snapshot()['config']['enabled'])
        # First tick records baseline only — zero sends.
        self.welcome.tick()
        self.assertEqual(self.adapter.sends, [])
        snap = self.welcome.snapshot()
        self.assertTrue(snap['baseline_ready'])
        self.assertEqual(snap['member_count'], 3)

        # New member joins; immediate check welcomes with real @mention.
        self.adapter.members.append({'id': 'wxid_new1', 'mention_name': '小明'})
        self.welcome.request_check(0.0)
        self.welcome.tick()
        self.assertEqual(len(self.adapter.sends), 1)
        sent1 = self.adapter.sends[0]
        self.assertEqual(sent1['target'], '10001@chatroom')
        self.assertEqual(sent1['mentions'], ['wxid_new1'])
        self.assertIn(sent1['text'], DEFAULT_TEMPLATES)

        # Repeated ticks never duplicate welcome for wxid_new1.
        self.welcome.request_check(0.0)
        self.welcome.tick()
        self.assertEqual(len(self.adapter.sends), 1)

        # Second newcomer gets a different randomized template (avoids consecutive repeat).
        self.adapter.members.append({'id': 'wxid_new2', 'mention_name': '小红'})
        self.welcome.request_check(0.0)
        self.welcome.tick()
        self.assertEqual(len(self.adapter.sends), 2)
        sent2 = self.adapter.sends[1]
        self.assertEqual(sent2['mentions'], ['wxid_new2'])
        self.assertIn(sent2['text'], DEFAULT_TEMPLATES)
        self.assertNotEqual(sent1['text'], sent2['text'])

    def test_restart_preserves_baseline_and_does_not_rewelcome(self):
        self.welcome.tick()
        self.adapter.members.append({'id': 'wxid_new1', 'mention_name': '小明'})
        self.welcome.request_check(0.0)
        self.welcome.tick()
        self.assertEqual(len(self.adapter.sends), 1)

        restarted = GroupWelcome(self.bridge)
        restarted.tick()
        self.assertEqual(len(self.adapter.sends), 1)

    def test_disable_and_reenable_skips_joins_while_disabled(self):
        self.welcome.tick()
        self.welcome.configure({
            'enabled': False,
            'templates': ['自定义欢迎语一', '自定义欢迎语二'],
            'group_id': '10001@chatroom',
            'confirmed': True,
        })
        self.adapter.members.append({'id': 'wxid_during_off', 'mention_name': '离线期间加入'})
        self.welcome.request_check(0.0)
        self.welcome.tick()
        self.assertEqual(self.adapter.sends, [])

        self.welcome.configure({
            'enabled': True,
            'templates': ['自定义欢迎语一', '自定义欢迎语二'],
            'group_id': '10001@chatroom',
            'confirmed': True,
        })
        # Re-enabling snapshots current members without backfilling wxid_during_off.
        self.welcome.tick()
        self.assertEqual(self.adapter.sends, [])

        self.adapter.members.append({'id': 'wxid_after_on', 'mention_name': '开启后加入'})
        self.welcome.request_check(0.0)
        self.welcome.tick()
        self.assertEqual(len(self.adapter.sends), 1)
        self.assertEqual(self.adapter.sends[0]['mentions'], ['wxid_after_on'])
        self.assertIn(self.adapter.sends[0]['text'], ['自定义欢迎语一', '自定义欢迎语二'])

    def test_retry_once_on_4xx_roster_lag_then_succeeds(self):
        self.welcome.tick()
        self.adapter.fail_once_400 = True
        self.adapter.members.append({'id': 'wxid_lag', 'mention_name': '新同学'})
        self.welcome.request_check(0.0)
        self.welcome.tick()
        self.assertEqual(len(self.adapter.sends), 0)
        self.assertEqual(self.adapter.refreshes, ['10001@chatroom'])

        self.welcome.request_check(0.0)
        self.welcome.tick()
        self.assertEqual(len(self.adapter.sends), 1)
        self.assertEqual(self.adapter.sends[0]['mentions'], ['wxid_lag'])

    def test_past_speaker_in_messages_is_never_welcomed_as_newcomer(self):
        with self.store.tx() as c:
            c.execute(
                '''INSERT INTO messages(external_id, account_id, group_id, sender_id, type, text,
                   mentioned, is_self, origin, direction, status, timestamp, received_at, correlation_id)
                   VALUES('999001', ?, 'wechat:10001@chatroom', 'wxid_cached_old', 'text', '大家好',
                   0, 0, 'user', 'in', 'received', '2026-11-30T10:00:00+00:00', '2026-11-30T10:00:00+00:00', 'c1')''',
                (ACCOUNT,),
            )
        self.welcome.tick()
        # Even if wxid_cached_old appears in group_members() later after cache sync, never welcome them.
        self.adapter.members.append({'id': 'wxid_cached_old', 'mention_name': '老朋友'})
        self.welcome.request_check(0.0)
        self.welcome.tick()
        self.assertEqual(self.adapter.sends, [])

    def test_direct_chat_never_welcomes_or_configures(self):
        self.wechat.update(target_kind='direct', target='wxid_friend', direct_enabled=True)
        self.welcome.tick()
        self.assertEqual(self.adapter.sends, [])
        self.assertFalse(self.welcome.snapshot()['supported'])
        with self.assertRaises(Invalid):
            self.welcome.configure({
                'enabled': True,
                'templates': ['欢迎'],
                'group_id': 'wxid_friend',
                'confirmed': True,
            })

    def test_adapter_mentions_validation_and_route_allowlist(self):
        AgentWeChatAdapter._route('GET', PREFIX + '/groups/100%40chatroom/members?limit=200', False)
        AgentWeChatAdapter._route('POST', PREFIX + '/groups/100%40chatroom/members/refresh', False)
        adapter = AgentWeChatAdapter(Path(self.tmp.name))
        with self.assertRaises(Invalid):
            adapter.send('text', 'wxid_bot', '100@chatroom', 'hi', 'welcome-key-1234', mentions=['notify@all'])
        with self.assertRaises(Invalid):
            adapter.send('text', 'wxid_bot', '100@chatroom', 'hi', 'welcome-key-1234', mentions=['wxid_bot'])
        with self.assertRaises(Invalid):
            adapter.send('text', 'wxid_bot', 'wxid_friend', 'hi', 'welcome-key-1234', mentions=['wxid_friend'])


if __name__ == '__main__':
    unittest.main()
