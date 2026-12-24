"""Tests for automatic summary & AI commentary on forwarded articles, Channels videos & MP4 videos."""
import hashlib
import io
import json
import time
import unittest
from unittest.mock import patch

from PIL import Image

from agent_wechat import normalize_native_message
from share_review import _ArticleHTMLParser, fetch_article_text, ShareReview
from test_connections import test_dns
import test_reporting as fixture


class ShareReviewTests(unittest.TestCase):
    setUp = fixture.RealReportTests.setUp
    setUpNative = fixture.RealReportTests.setUpNative
    ready = fixture.RealReportTests.ready
    connect = fixture.RealReportTests.connect
    at = fixture.RealReportTests.at
    tick = fixture.RealReportTests.tick
    callback = fixture.RealReportTests.callback

    def enable_shares(self, mode='auto', **overrides):
        clock = patch('share_review.time.time', side_effect=lambda: self.clock)
        clock.start(); self.addCleanup(clock.stop)
        cfg = {
            'mode': mode,
            'articles': True,
            'channels': True,
            'videos': True,
            'ai_only': True,
            'cooldown_seconds': 10,
            'max_per_hour': 8,
            'requirements': '给出核心摘要与AI趋势点评',
            'group_id': '100@chatroom',
            'confirmed': True,
        }
        cfg.update(overrides)
        with patch('integrations.socket.getaddrinfo', side_effect=test_dns):
            self.bridge.configure({'mode': 'auto', 'group_id': '100@chatroom', 'confirmed': True})
            return self.bridge.shares.configure(cfg)

    def test_html_parser_and_ssrf_guard(self):
        html = '''<html><head><title>AI 深度观察</title><meta name="description" content="简介"></head>
        <body><script>var secret=1;</script><div id="js_content"><p>大模型推理成本今年下降了十倍。</p>
        <p>企业级 Agent 正从演示走向真实生产环境，带来全新的工作流重构与生产力跃迁。</p></div></body></html>'''
        parser = _ArticleHTMLParser()
        parser.feed(html)
        title, desc, text = parser.extract()
        self.assertEqual(title, 'AI 深度观察')
        self.assertEqual(desc, '简介')
        self.assertIn('大模型推理成本', text)
        self.assertNotIn('secret', text)

        text_local, note_local = fetch_article_text('http://127.0.0.1/admin')
        self.assertEqual(text_local, '')
        self.assertIn('非公网', note_local)

    def test_normalize_article_channel_and_video(self):
        from datetime import datetime, timezone
        now_iso = datetime.fromtimestamp(time.time(), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        art = normalize_native_message(
            {
                'id': 'm1', 'accountId': 'console-test', 'threadId': '100@chatroom',
                'senderId': 'wxid_user1', 'direction': 'incoming', 'serverId': '10001',
                'type': 49, 'appMessageType': 5, 'createdAt': now_iso, 'mentions': {},
                'link': {'title': 'Agent 架构演进', 'sourceName': 'AI前线', 'url': 'https://mp.weixin.qq.com/s/test1'},
            },
            'wxid_fixture', '100@chatroom', 0,
        )
        self.assertEqual(art['type'], 'article')
        self.assertIn('Agent 架构演进', art['text'])

        chan = normalize_native_message(
            {
                'id': 'm2', 'accountId': 'console-test', 'threadId': '100@chatroom',
                'senderId': 'wxid_user1', 'direction': 'incoming', 'serverId': '10002',
                'type': 49, 'appMessageType': 51, 'createdAt': now_iso, 'mentions': {},
                'link': {'sourceName': 'AI造物笔记', 'description': '12岁女生用AI做出仿生蝴蝶'},
            },
            'wxid_fixture', '100@chatroom', 0,
        )
        self.assertEqual(chan['type'], 'channel')
        self.assertIn('AI造物笔记', chan['text'])

        vid = normalize_native_message(
            {
                'id': 'm3', 'accountId': 'console-test', 'threadId': '100@chatroom',
                'senderId': 'wxid_user1', 'direction': 'incoming', 'serverId': '10003',
                'type': 43, 'appMessageType': None, 'createdAt': now_iso, 'mentions': {},
            },
            'wxid_fixture', '100@chatroom', 0,
        )
        self.assertEqual(vid['type'], 'video')

    def test_article_auto_review_and_smart_skip(self):
        self.enable_shares('auto', cooldown_seconds=10)
        raw_article = {
            'id': 'native-art-1',
            'link': {
                'title': '2026 大模型 Agent 落地报告',
                'sourceName': '深度AI观察',
                'url': 'https://mp.weixin.qq.com/s/demo-ai-report',
                'description': '解读企业级 Agent 的最新进展',
            },
        }
        with patch('share_review.fetch_article_text', return_value=('正文：企业正在广泛部署多智能体协作流程。', '')):
            res = self.svc.incoming(
                {
                    'account_id': 'wechat-pending', 'group_id': 'wechat:100@chatroom',
                    'external_id': 'ext-art-1', 'sender_id': 'wxid_user1', 'type': 'article',
                    'text': '【公众号/链接】2026 大模型 Agent 落地报告', 'mentioned': False, 'is_self': False,
                    'origin': 'user', 'timestamp': '2026-11-15T12:00:00+08:00',
                },
                trusted_reference=True, native_details=raw_article,
            )
            self.assertFalse(res['duplicate'])
            self.bridge.shares._process_item(res['id'])
        self.tick()
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0]['kind'], 'chat')
        self.callback(json.dumps({
            'decision': 'reply',
            'reason': '高度相关AI Agent落地',
            'text': '📌 内容摘要\n• 企业级 Agent 进入规模化部署阶段\n\n🤖 AI 视角点评\n这意味着工作流编排比单模型参数更关键。',
        }, ensure_ascii=False))
        self.tick()
        self.assertEqual(len(self.fake.sent), 1)
        self.assertIn('内容摘要', self.fake.sent[0][3])
        snap = self.bridge.shares.snapshot()
        self.assertEqual(snap['history'][0]['state'], 'sent')

        # Advance past cooldown and test smart skip on non-AI lifestyle article
        self.clock += 20
        self.wx.update(last_verified=self.clock)
        raw_food = {
            'id': 'native-art-2',
            'link': {'title': '周末红烧肉做法', 'sourceName': '美食小馆', 'url': 'https://mp.weixin.qq.com/s/food'},
        }
        with patch('share_review.fetch_article_text', return_value=('红烧肉需要五花肉和冰糖。', '')):
            res2 = self.svc.incoming(
                {
                    'account_id': 'wechat-pending', 'group_id': 'wechat:100@chatroom',
                    'external_id': 'ext-art-2', 'sender_id': 'wxid_user1', 'type': 'article',
                    'text': '【公众号/链接】周末红烧肉做法', 'mentioned': False, 'is_self': False,
                    'origin': 'user', 'timestamp': '2026-11-15T12:05:00+08:00',
                },
                trusted_reference=True, native_details=raw_food,
            )
            self.bridge.shares._process_item(res2['id'])
        self.tick()
        self.assertEqual(len(self.requests), 2)
        self.callback(json.dumps({'decision': 'skip', 'reason': '属于美食生活分享，与AI无关', 'text': ''}, ensure_ascii=False))
        self.tick()
        # Still only 1 message sent to WeChat (the second was silently skipped)
        self.assertEqual(len(self.fake.sent), 1)
        snap2 = self.bridge.shares.snapshot()
        self.assertEqual(snap2['history'][0]['state'], 'skipped')
        self.assertIn('美食生活分享', snap2['history'][0]['detail'])

    def test_channel_attaches_cover_image_and_authorizes_read_only(self):
        self.enable_shares('draft')
        buf = io.BytesIO()
        Image.new('RGB', (120, 120), '#2563EB').save(buf, format='JPEG')
        jpg = buf.getvalue()
        asset = {'id': 'asset-cover', 'kind': 'image', 'state': 'available', 'size': len(jpg),
                 'sha256': hashlib.sha256(jpg).hexdigest(), 'mime': 'image/jpeg', 'variant': 'thumbnail', 'job_id': '', 'retryable': False}
        self.fake.media_assets = lambda mid, kind: [asset] if kind == 'image' else []
        self.fake.file_content = lambda a: jpg

        res = self.svc.incoming(
            {
                'account_id': 'wechat-pending', 'group_id': 'wechat:100@chatroom',
                'external_id': 'ext-chan-1', 'sender_id': 'wxid_user1', 'type': 'channel',
                'text': '【视频号】AI造物笔记：仿生机械蝴蝶', 'mentioned': False, 'is_self': False,
                'origin': 'user', 'timestamp': '2026-11-15T12:00:00+08:00',
            },
            trusted_reference=True,
            native_details={'id': 'native-chan-1', 'link': {'sourceName': 'AI造物笔记', 'description': '12岁女生用AI做机械蝴蝶'}},
        )
        self.bridge.shares._process_item(res['id'])
        self.tick()
        self.assertEqual(len(self.requests), 1)
        req = self.requests[0]
        job_id = req['correlation_id']
        auth = 'Bearer ' + req['callback_token']
        # Reading attached cover image succeeds, but output upload is denied for share_review
        data, mime = self.bridge.media.input_content(job_id, 0, auth)
        self.assertEqual(mime, 'image/jpeg')
        self.assertTrue(data.startswith(b'\xff\xd8'))
        with self.assertRaises(PermissionError):
            self.bridge.media.receive_output(job_id, 0, jpg, 'image/jpeg', 'image', auth)


if __name__ == '__main__':
    unittest.main()
