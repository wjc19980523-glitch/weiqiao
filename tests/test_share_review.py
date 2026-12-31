"""Tests for automatic Neo-Brutalist image summary & commentary on forwarded articles, Channels & MP4 videos."""
import hashlib
import io
import json
import time
import unittest
from unittest.mock import patch

from PIL import Image

from agent_wechat import normalize_native_message
from integrations import Invalid
from share_review import (
    _ArticleHTMLParser,
    fetch_article_text,
    fetch_public_image,
    slice_or_fit_article_image,
)
from share_review_image import build_share_card, render_share_image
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
        for mod in ('share_review', 'report_delivery'):
            clock = patch(mod + '.time.time', side_effect=lambda: self.clock)
            clock.start()
            self.addCleanup(clock.stop)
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

    def test_article_auto_renders_neobrutal_image_and_smart_skip(self):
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
        req = self.requests[0]
        self.assertEqual(req['kind'], 'chat')
        self.assertEqual(req['result_contract']['max_text_length'], 8000)

        card_reply = {
            'decision': 'reply',
            'reason': '高度相关AI Agent落地',
            'card': {
                'eyebrow': 'AI AGENT / ENTERPRISE',
                'title': '企业级 Agent 进入规模化实盘部署',
                'lead': '多智能体协作正从技术演示走向**生产级业务闭环**，推理成本下降十倍成为关键推手。',
                'sticker': '深度报告',
                'hero_color': 'yellow',
                'hero_chips': ['成本降 90%', '多智能体编排'],
                'blocks': [
                    {
                        'type': 'quote',
                        'accent': 'pink',
                        'text': '未来的壁垒不再是单次对话质量，而是确定性护栏与工具链编排。',
                        'author': '深度AI观察 · 年度调研',
                    },
                    {
                        'type': 'stats',
                        'items': [
                            {'value': '10x', 'label': '推理成本降幅', 'color': 'yellow'},
                            {'value': '68%', 'label': '受访企业已试点', 'color': 'green'},
                        ],
                    },
                    {
                        'type': 'points',
                        'section_title': '核心要点提炼',
                        'section_tag': 'KEY POINTS',
                        'style': 'cards',
                        'items': [
                            {'badge': '01', 'color': 'yellow', 'title': '工作流编排优先', 'text': '相比盲目堆参数，**可验证的步骤拆解**带来更高准确率。'},
                            {'badge': '02', 'color': 'blue', 'title': '权限与审计刚需', 'text': '涉及外部写操作时必须引入幂等回执与熔断机制（token=' + req['callback_token'] + '）。'},
                        ],
                    },
                    {
                        'type': 'callout',
                        'color': 'blue',
                        'label': 'CHENG 锐评',
                        'title': '护栏决定上限',
                        'text': '真正能进生产的 Agent 一定是**强约束架构**，这也是微桥坚持校验回执的原因。',
                    },
                ],
            },
        }
        self.callback(json.dumps(card_reply, ensure_ascii=False))
        self.tick()

        # Unified image delivery: no plain-text send, exactly 1 verified image upload & send
        self.assertEqual(self.fake.sent, [])
        self.assertEqual(len(self.report_uploads), 1)
        self.assertEqual(len(self.report_sends), 1)
        self.assertTrue(self.report_sends[0][3].startswith('share-'))
        img_bytes = self.bridge.images.content(req['correlation_id'])
        self.assertTrue(img_bytes.startswith(b'\xff\xd8'))
        im = Image.open(io.BytesIO(img_bytes))
        self.assertEqual(im.width, 1200)
        self.assertLessEqual(im.height, 8192)

        # Callback token inside nested card JSON must be redacted before persistence/rendering
        saved_meta = (self.directory / 'report-images' / f"{req['correlation_id']}.json").read_text(encoding='utf-8')
        self.assertNotIn(req['callback_token'], saved_meta)
        self.assertIn('[已隐藏密钥]', saved_meta)

        snap = self.bridge.shares.snapshot()
        self.assertEqual(snap['history'][0]['state'], 'sent')
        self.assertIsNotNone(snap['history'][0]['image'])
        self.assertEqual(snap['history'][0]['image']['state'], 'sent')
        out_msgs = self.db.rows("SELECT * FROM messages WHERE direction='out' AND correlation_id=?", (req['correlation_id'],))
        self.assertEqual(len(out_msgs), 1)
        self.assertEqual(out_msgs[0]['type'], 'image')
        self.assertEqual(out_msgs[0]['text'], '[解读长图]')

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
        self.callback(json.dumps({'decision': 'skip', 'reason': '属于美食生活分享，与AI无关'}, ensure_ascii=False))
        self.tick()
        self.assertEqual(len(self.report_sends), 1)
        snap2 = self.bridge.shares.snapshot()
        self.assertEqual(snap2['history'][0]['state'], 'skipped')
        self.assertIn('美食生活分享', snap2['history'][0]['detail'])

    def test_channel_draft_image_preview_and_manual_send_even_when_daily_report_disabled(self):
        self.enable_shares('draft')
        # Disable daily report flag on the group; share review image sending only requires allow_reply
        with self.db.tx() as c:
            c.execute("UPDATE groups SET daily=0 WHERE id='wechat:100@chatroom'")

        buf = io.BytesIO()
        Image.new('RGB', (320, 180), '#2563EB').save(buf, format='JPEG')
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
        data, mime = self.bridge.media.input_content(job_id, 0, auth)
        self.assertEqual(mime, 'image/jpeg')
        with self.assertRaises(PermissionError):
            self.bridge.media.receive_output(job_id, 0, jpg, 'image/jpeg', 'image', auth)

        # Also verifies legacy plain-text reply fallback renders cleanly into Neo-Brutalist image draft!
        self.callback(json.dumps({
            'decision': 'reply',
            'reason': '硬件创客与AI结合案例',
            'text': '📌 内容摘要\n• 零基础借助 **AI 生成结构与控制代码** 完成仿生蝴蝶\n• 低成本开源硬件即可复现\n\n🤖 AI 视角点评\nAI 正在显著降低创客硬件的跨学科门槛。',
        }, ensure_ascii=False))
        self.tick()

        self.assertEqual(self.report_sends, [])
        snap = self.bridge.shares.snapshot()
        self.assertEqual(snap['history'][0]['state'], 'image_draft')
        self.assertEqual(snap['history'][0]['image']['state'], 'image_draft')

        with self.assertRaises(Invalid):
            self.bridge.images.send({'id': job_id, 'confirmed': False})
        send_res = self.bridge.images.send({'id': job_id, 'confirmed': True})
        self.assertEqual(send_res['state'], 'sent')
        self.assertEqual(len(self.report_sends), 1)
        # Idempotent second click never sends twice
        dup = self.bridge.images.send({'id': job_id, 'confirmed': True})
        self.assertTrue(dup['duplicate'])
        self.assertEqual(len(self.report_sends), 1)

    def test_video_keyframes_and_all_dynamic_block_types_render(self):
        self.enable_shares('auto')
        frames = []
        for col in ('#1E293B', '#0F172A', '#312E81'):
            b = io.BytesIO()
            Image.new('RGB', (320, 180), col).save(b, format='JPEG')
            frames.append(b.getvalue())
        video_asset = {
            'id': 'asset-vid-1', 'kind': 'video', 'state': 'available', 'size': 4096,
            'sha256': 'a' * 64, 'mime': 'video/mp4', 'variant': 'original', 'job_id': '', 'retryable': False,
        }
        self.fake.media_assets = lambda mid, kind: [video_asset] if kind == 'video' else []
        self.fake.file_content = lambda a: b'fake-mp4-bytes'

        with patch('share_review.extract_video_media', return_value=(frames, b'', 165.0)):
            res = self.svc.incoming(
                {
                    'account_id': 'wechat-pending', 'group_id': 'wechat:100@chatroom',
                    'external_id': 'ext-vid-1', 'sender_id': 'wxid_user1', 'type': 'video',
                    'text': '[视频]', 'mentioned': False, 'is_self': False,
                    'origin': 'user', 'timestamp': '2026-11-15T12:10:00+08:00',
                },
                trusted_reference=True,
                native_details={'id': 'native-vid-1'},
            )
            self.bridge.shares._process_item(res['id'])
        self.tick()
        req = self.requests[-1]
        rich_card = {
            'decision': 'reply',
            'reason': '本地GUI Agent实测演示',
            'card': {
                'eyebrow': 'VIDEO BREAKDOWN',
                'title': '本地 GUI Agent 跨软件自动剪片导表实测',
                'lead': '仅靠一句指令驱动 **7B 本地视觉模型** 完成跨软件闭环。',
                'sticker': '视频拆解',
                'hero_color': 'blue',
                'blocks': [
                    {
                        'type': 'steps',
                        'section_title': '三步执行流程',
                        'section_tag': 'WORKFLOW',
                        'items': [
                            {'code': 'STEP 01', 'title': '屏幕感知', 'desc': '实时截取窗口定位坐标'},
                            {'code': 'STEP 02', 'title': '键鼠执行', 'desc': '原生派发点击与快捷键'},
                            {'code': 'STEP 03', 'title': '弹窗纠偏', 'desc': '遇到重名提示自主改名'},
                        ],
                    },
                    {
                        'type': 'table',
                        'section_title': '测试环境参数',
                        'section_tag': 'SPECS',
                        'rows': [['显卡显存', 'RTX 4060 · **6.4 GB**'], ['总耗时', '112 秒全自动完成']],
                    },
                    {
                        'type': 'dual_cards',
                        'section_title': '实测优缺点',
                        'section_tag': 'PROS & CONS',
                        'left': {'title': 'PROS · 亮点', 'items': ['**零 API 侵入**操控传统软件', '全本地隐私保护']},
                        'right': {'title': 'CONS · 短板', 'items': ['执行期间抢占鼠标焦点', '高分屏偶发偏移']},
                    },
                    {
                        'type': 'tags',
                        'section_title': '技术关键词',
                        'items': ['GUI Agent', '7B VLM', '本地部署', '桌面自动化'],
                    },
                    {
                        'type': 'callout',
                        'color': 'yellow',
                        'label': 'CHENG 观影结论',
                        'title': '无 API 软件的实用补位方案',
                        'text': '面对无开放接口的传统客户端，视觉 Agent 已具备实用价值。',
                    },
                ],
            },
        }
        self.callback(json.dumps(rich_card, ensure_ascii=False))
        self.tick()

        self.assertEqual(len(self.report_sends), 1)
        meta_path = self.directory / 'report-images' / f"{req['correlation_id']}.json"
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        self.assertEqual(meta['blocks'][0]['type'], 'media_frames')
        self.assertEqual(meta['blocks'][0]['frame_count'], 3)

    def test_image_only_and_long_infographic_article_slices_for_multimodal_review(self):
        # 1. HTML parser extracts WeChat data-src images, skips decorative small icons/QR codes, and supports swipe albums
        html = '''<html><head><title>2026 AI 行业全景长图</title></head><body>
        <div id="js_content">
          <img data-src="https://mmbiz.qpic.cn/mmbiz_png/tiny_icon/0?wx_fmt=png" data-w="48">
          <img class="qrcode_img" data-src="https://mmbiz.qpic.cn/mmbiz_png/qr/0?wx_fmt=png" data-w="400">
          <img data-src="https://mmbiz.qpic.cn/mmbiz_png/long_infographic/0?wx_fmt=png" data-w="1080">
          <img data-src="https://mmbiz.qpic.cn/mmbiz_jpg/chart_2/0?wx_fmt=jpeg" data-w="1080">
        </div></body></html>'''
        parser = _ArticleHTMLParser()
        parser.feed(html)
        _, _, body_text = parser.extract()
        self.assertEqual(body_text, '')
        urls = parser.extract_images(html, 'https://mp.weixin.qq.com/s/demo')
        self.assertEqual(urls, [
            'https://mmbiz.qpic.cn/mmbiz_png/long_infographic/0?wx_fmt=png',
            'https://mmbiz.qpic.cn/mmbiz_jpg/chart_2/0?wx_fmt=jpeg',
        ])

        swipe_html = '''<html><head><title>多图轮播公众号</title></head><body>
        <script>var picture_page_info_list = [{cdn_url: 'https://mmbiz.qpic.cn/mmbiz_jpg/slide1/0?wx_fmt=jpeg\\x26amp;tp=webp'}];</script>
        </body></html>'''
        p2 = _ArticleHTMLParser()
        p2.feed(swipe_html)
        self.assertEqual(
            p2.extract_images(swipe_html),
            ['https://mmbiz.qpic.cn/mmbiz_jpg/slide1/0?wx_fmt=jpeg&tp=webp'],
        )

        # SSRF guard on image fetcher refuses loopback/private hosts
        self.assertEqual(fetch_public_image('http://127.0.0.1/secret.png'), b'')

        # Decorative thin banner (e.g. 1080x60) is filtered out; tall 1080x5400 RGBA infographic is sliced into 3 readable JPEGs
        banner_buf = io.BytesIO()
        Image.new('RGB', (1080, 60), '#FF0000').save(banner_buf, format='PNG')
        self.assertEqual(slice_or_fit_article_image(banner_buf.getvalue(), avail_slots=4), [])

        tall_buf = io.BytesIO()
        tall_im = Image.new('RGBA', (1080, 5400), (255, 255, 255, 0))
        tall_im.save(tall_buf, format='PNG')
        slices = slice_or_fit_article_image(tall_buf.getvalue(), avail_slots=3)
        self.assertEqual(len(slices), 3)
        for sl_bytes, sl_label in slices:
            self.assertTrue(sl_bytes.startswith(b'\xff\xd8'))
            self.assertIn('长图分段', sl_label)

        # 2. End-to-end pure-image Official Account post -> attaches slices to Cheng -> renders clean Neo-Brutalist summary card
        self.enable_shares('auto')
        raw_img_post = {
            'id': 'native-img-art-1',
            'link': {
                'title': '一图看懂 2026 Agent 基础设施全景',
                'sourceName': 'AI研究院',
                'url': 'https://mp.weixin.qq.com/s/infographic-post',
                'description': '',
            },
        }
        with patch(
            'share_review.fetch_article_content',
            return_value=('网页标题：一图看懂 2026 Agent 基础设施全景', ['https://mmbiz.qpic.cn/mmbiz_png/long_infographic/0'], ''),
        ), patch('share_review.fetch_public_image', return_value=tall_buf.getvalue()):
            res = self.svc.incoming(
                {
                    'account_id': 'wechat-pending', 'group_id': 'wechat:100@chatroom',
                    'external_id': 'ext-img-art-1', 'sender_id': 'wxid_user1', 'type': 'article',
                    'text': '【公众号/链接】一图看懂 2026 Agent 基础设施全景', 'mentioned': False, 'is_self': False,
                    'origin': 'user', 'timestamp': '2026-11-15T12:30:00+08:00',
                },
                trusted_reference=True, native_details=raw_img_post,
            )
            self.bridge.shares._process_item(res['id'])

        self.tick()
        req = self.requests[-1]
        self.assertIn('attachments', req)
        self.assertEqual(len(req['attachments']), 3)
        self.assertIn('长图分段 1/3', req['attachments'][0]['notice'])
        payload = json.loads(req['text'])
        self.assertIn('主要以图片/长图形式呈现内容', payload['item']['note'])

        # Bot inspects attached slices and replies with dynamic blocks; output summary card stays clean (no nested long-image frames)
        self.callback(json.dumps({
            'decision': 'reply',
            'reason': 'AI基础设施长图总结',
            'card': {
                'eyebrow': 'INFOGRAPHIC DIGEST',
                'title': '2026 Agent 基础设施三层架构全景',
                'lead': '从长图拆解可见：**沙箱运行时、持久记忆与确定性工具鉴权**已成为三大标准底座。',
                'sticker': '长图精粹',
                'hero_color': 'yellow',
                'blocks': [
                    {
                        'type': 'points',
                        'section_title': '长图核心脉络',
                        'section_tag': '3 LAYERS',
                        'items': [
                            {'badge': '01', 'title': '沙箱执行层', 'text': '隔离代码与浏览器操作边界。'},
                            {'badge': '02', 'title': '工具协议层', 'text': '统一鉴权与幂等回执校验。'},
                        ],
                    },
                    {
                        'type': 'callout',
                        'color': 'green',
                        'label': 'CHENG 锐评',
                        'title': '基础设施正在快速收敛',
                        'text': '应用层团队无需重复造底层沙箱轮子。',
                    },
                ],
            },
        }, ensure_ascii=False))
        self.tick()

        self.assertEqual(len(self.report_sends), 1)
        meta_path = self.directory / 'report-images' / f"{req['correlation_id']}.json"
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        self.assertTrue(all(b['type'] != 'media_frames' for b in meta['blocks']))

    def test_oversize_original_video_does_not_block_normal_or_thumbnail_fallback(self):
        from agent_wechat import AgentWeChatAdapter, NATIVE_ACCOUNT, PREFIX
        ad = AgentWeChatAdapter(data_dir=self.directory)
        thumb_buf = io.BytesIO()
        Image.new('RGB', (320, 180), '#0EA5E9').save(thumb_buf, format='JPEG')
        thumb_jpg = thumb_buf.getvalue()
        raw_items = {
            'items': [
                {
                    'accountId': NATIVE_ACCOUNT, 'messageId': 'm-vid-big', 'id': 'asset-norm',
                    'kind': 'video', 'variant': 'normal', 'state': 'failed', 'retryable': False,
                    'advertisedByteLength': 23044895, 'jobId': 'j1',
                },
                {
                    'accountId': NATIVE_ACCOUNT, 'messageId': 'm-vid-big', 'id': 'asset-orig',
                    'kind': 'video', 'variant': 'original', 'state': 'pending', 'retryable': True,
                    'advertisedByteLength': 102538442,  # 97.8 MiB oversize raw variant
                },
                {
                    'accountId': NATIVE_ACCOUNT, 'messageId': 'm-vid-big', 'id': 'asset-thumb',
                    'kind': 'video', 'variant': 'thumbnail', 'state': 'available', 'retryable': False,
                    'byteLength': len(thumb_jpg), 'sha256': hashlib.sha256(thumb_jpg).hexdigest(),
                    'contentType': 'image/jpeg',
                },
            ],
        }
        with patch.object(ad, 'request', return_value=raw_items):
            filtered = ad.media_assets('m-vid-big', 'video')
        self.assertEqual([a['id'] for a in filtered], ['asset-norm', 'asset-thumb'])

        # When normal MP4 is rejected by WeChat CDN and original is >60MB, ShareReview gracefully falls back to thumbnail
        self.enable_shares('auto')
        self.fake.media_assets = lambda mid, kind: filtered if kind == 'video' else []
        self.fake.file_content = lambda a: thumb_jpg
        res = self.svc.incoming(
            {
                'account_id': 'wechat-pending', 'group_id': 'wechat:100@chatroom',
                'external_id': 'ext-vid-big', 'sender_id': 'wxid_user1', 'type': 'video',
                'text': '[视频]', 'mentioned': False, 'is_self': False,
                'origin': 'user', 'timestamp': '2026-11-15T12:50:00+08:00',
            },
            trusted_reference=True,
            native_details={'id': 'm-vid-big'},
        )
        self.bridge.shares._process_item(res['id'])
        self.tick()
        req = self.requests[-1]
        self.assertEqual(len(req['attachments']), 1)
        self.assertIn('首帧缩略图', req['attachments'][0]['notice'])


if __name__ == '__main__':
    unittest.main()
