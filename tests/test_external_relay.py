"""Tests for authenticated external Bot relay straight to WeChat groups."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from connections import Connections
from db import Store
from integrations import Invalid
from native_connection import NativeWeChatConnection
from real_bridge import RealBotBridge
from service import Service
from cloud import portal as cloud_portal


class FakeAdapter:
    capabilities = {'text': True, 'image': True, 'voice': True}

    def __init__(self):
        self.sent = []

    def send(self, kind, wxid, target, text, key, **kwargs):
        self.sent.append((kind, wxid, target, text, key))
        return f'srv-{len(self.sent)}'


class ExternalRelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Store(Path(self.tmp.name) / 'console.sqlite3')
        self.svc = Service(self.db)
        self.conn = Connections(self.db)
        self.fake = FakeAdapter()
        self.wx = NativeWeChatConnection(self.db, self.svc, adapter=self.fake)
        self.bridge = RealBotBridge(self.db, self.conn, self.wx)
        self.wx.update(
            wxid='wxid_bot1',
            target='100@chatroom',
            expected_group='湖州深度AI群',
            state='online',
            receive_enabled=True,
            last_verified=9999999999.0,
        )
        with self.db.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO groups VALUES('wechat:100@chatroom', 'wechat-pending', '湖州深度AI群', 0, 1, 1, 1)"
            )

    def tearDown(self):
        self.tmp.cleanup()

    def test_configure_publish_idempotency_and_rotate(self):
        snap = self.bridge.relay.configure({'enabled': True, 'group_id': '100@chatroom', 'confirmed': True})
        self.assertTrue(snap['config']['enabled'])
        token = snap['config']['token']
        self.assertGreaterEqual(len(token), 32)

        res = self.bridge.relay.publish(
            {
                'source': 'AI技术调研专家',
                'title': 'AI 每日速览｜12月1日',
                'text': '1. 新模型发布\n2. 开源工具更新',
                'feishu_url': 'https://example.feishu.cn/docx/abc123',
            },
            'Bearer ' + token,
        )
        self.assertTrue(res['ok'])
        self.assertFalse(res['duplicate'])
        self.assertEqual(len(self.fake.sent), 1)
        sent_text = self.fake.sent[0][3]
        self.assertIn('AI 每日速览｜12月1日', sent_text)
        self.assertIn('1. 新模型发布', sent_text)
        self.assertIn('https://example.feishu.cn/docx/abc123', sent_text)

        # Identical message within 10 minutes deduplicates instead of double-sending.
        dup = self.bridge.relay.publish(
            {
                'source': 'AI技术调研专家',
                'title': 'AI 每日速览｜12月1日',
                'text': '1. 新模型发布\n2. 开源工具更新',
                'feishu_url': 'https://example.feishu.cn/docx/abc123',
            },
            'Bearer ' + token,
        )
        self.assertTrue(dup['duplicate'])
        self.assertEqual(len(self.fake.sent), 1)

        # Rotating token immediately invalidates the old credential.
        rotated = self.bridge.relay.configure({'enabled': True, 'group_id': '100@chatroom', 'rotate': True, 'confirmed': True})
        new_token = rotated['config']['token']
        self.assertNotEqual(token, new_token)
        with self.assertRaises(PermissionError):
            self.bridge.relay.publish({'text': '旧密钥测试'}, 'Bearer ' + token)

        res2 = self.bridge.relay.publish({'text': '新密钥投递成功', 'idempotency_key': 'run-20261201-01'}, 'Bearer ' + new_token)
        self.assertTrue(res2['ok'])
        self.assertEqual(len(self.fake.sent), 2)

        # Verify sent messages recorded in messages table.
        rows = self.db.rows("SELECT text, origin, direction, status FROM messages WHERE direction='out' ORDER BY id")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['origin'], 'bot')

    def test_cloud_portal_callback_route_and_token_format(self):
        with patch.dict(os.environ, {'WQ_CLOUD': '1', 'WQ_TENANT_ID': 'a' * 32}):
            snap = self.bridge.relay.configure({'enabled': True, 'group_id': '100@chatroom', 'confirmed': True})
        token = snap['config']['token']
        self.assertIsNotNone(cloud_portal.CALLBACK.fullmatch('/api/relay/publish'))
        match = cloud_portal.TOKEN.fullmatch('Bearer ' + token)
        self.assertIsNotNone(match)
        self.assertEqual(match[1], 'a' * 32)

    def test_rejects_bad_url_disabled_and_direct_chat(self):
        snap = self.bridge.relay.configure({'enabled': True, 'group_id': '100@chatroom', 'confirmed': True})
        token = snap['config']['token']
        with self.assertRaises(Invalid):
            self.bridge.relay.publish({'text': 'hello', 'feishu_url': 'javascript:alert(1)'}, 'Bearer ' + token)
        with self.assertRaises(Invalid):
            self.bridge.relay.publish({'text': '   '}, 'Bearer ' + token)

        self.bridge.relay.configure({'enabled': False, 'group_id': '100@chatroom', 'confirmed': True})
        with self.assertRaises(Invalid):
            self.bridge.relay.publish({'text': '已关闭测试'}, 'Bearer ' + token)

        self.wx.update(target_kind='direct', target='wxid_friend1')
        with self.assertRaises(Invalid):
            self.bridge.relay.configure({'enabled': True, 'group_id': 'wxid_friend1', 'confirmed': True})

    def test_same_content_across_two_groups_uses_distinct_send_keys(self):
        snap1 = self.bridge.relay.configure({'enabled': True, 'group_id': '100@chatroom', 'confirmed': True})
        token1 = snap1['config']['token']

        with tempfile.TemporaryDirectory() as tmp2:
            db2 = Store(Path(tmp2) / 'group2.sqlite3')
            svc2 = Service(db2)
            conn2 = Connections(db2)
            wx2 = NativeWeChatConnection(db2, svc2, adapter=self.fake)
            bridge2 = RealBotBridge(db2, conn2, wx2)
            wx2.update(
                wxid='wxid_bot1',
                target='200@chatroom',
                expected_group='第二测试群',
                state='online',
                receive_enabled=True,
                last_verified=9999999999.0,
            )
            with db2.tx() as c:
                c.execute(
                    "INSERT OR REPLACE INTO groups VALUES('wechat:200@chatroom', 'wechat-pending', '第二测试群', 0, 1, 1, 1)"
                )
            snap2 = bridge2.relay.configure({'enabled': True, 'group_id': '200@chatroom', 'confirmed': True})
            token2 = snap2['config']['token']

            payload = {'source': 'AI技术调研专家', 'text': 'AI 每日动态｜同一篇内容', 'idempotency_key': 'daily-20261221'}
            res1 = self.bridge.relay.publish(payload, 'Bearer ' + token1)
            res2 = bridge2.relay.publish(payload, 'Bearer ' + token2)
            self.assertTrue(res1['ok'])
            self.assertTrue(res2['ok'])
            self.assertFalse(res1['duplicate'])
            self.assertFalse(res2['duplicate'])
            self.assertEqual(len(self.fake.sent), 2)
            self.assertEqual(self.fake.sent[0][2], '100@chatroom')
            self.assertEqual(self.fake.sent[1][2], '200@chatroom')
            self.assertNotEqual(self.fake.sent[0][4], self.fake.sent[1][4])

            dup1 = self.bridge.relay.publish(payload, 'Bearer ' + token1)
            self.assertTrue(dup1['duplicate'])
            self.assertEqual(len(self.fake.sent), 2)


if __name__ == '__main__':
    unittest.main()
