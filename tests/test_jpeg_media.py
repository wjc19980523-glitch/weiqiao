"""WeChat JPEG trailers: synthetic bytes only, no Bot or WeChat sends."""
import hashlib
import json
from pathlib import Path
import struct
import unittest
from unittest.mock import patch

from chat_media import ChatMedia
from integrations import Invalid
from media_bytes import MAX_MEDIA_BYTES,inspect_media,jpeg_extent,normalize_incoming_media
import test_grok_tools as fixtures

FIXTURES=Path(__file__).parent/'fixtures'


def jpeg(progressive=False):
    return (FIXTURES/('jpeg-progressive.jpg' if progressive else 'jpeg-baseline.jpg')).read_bytes()


def normalize(data):return normalize_incoming_media(data,'image/jpeg','image')


class JPEGContainerTests(unittest.TestCase):
    def test_plain_and_progressive_keep_exact_bytes(self):
        for data in (jpeg(),jpeg(True)):
            self.assertEqual(normalize(data),data)
            self.assertEqual(jpeg_extent(data),(len(data),16,12))
            self.assertEqual(inspect_media(data,'image/jpeg','image')['size'],len(data))

    def test_wechat_and_camera_trailers_do_not_change_image(self):
        for data in (jpeg(),jpeg(True)):
            for tail in (bytes(range(24)),b'camera metadata'*150+b'SEFT',b'additional\xff\xd9data'):
                self.assertEqual(normalize(data+tail),data)
                with self.assertRaises(Invalid):inspect_media(data+tail,'image/jpeg','image')

    def test_embedded_eoi_in_exif_is_not_the_end_of_main_image(self):
        embedded=b'Exif\x00\x00'+jpeg()+b'auxiliary'
        app=b'\xff\xe1'+struct.pack('>H',len(embedded)+2)+embedded
        data=jpeg()[:2]+app+jpeg()[2:]
        self.assertEqual(normalize(data+b'trailer'),data)
        with self.assertRaises(Invalid):normalize(data[:-2])

    def test_escaped_entropy_and_restart_markers_are_not_eoi(self):
        data=jpeg()[:-2]+b'\xff\x00\xd9\xff\xd0\x22\xff\x01\x44\xff\xd7\x33\xff\xd9'
        self.assertEqual(jpeg_extent(data+b'extra')[0],len(data))

    def test_incomplete_and_malformed_jpeg_still_rejected(self):
        for data in (jpeg()[:-1],jpeg()[:-10],b'\xff\xd8\xff\xd9',b'\xff\xd8\xff\xe1\x00\x01\xff\xd9',
                     b'\xff\xd8\xff\xe1\xff\xff\xff\xd9',b'not an image'+jpeg()):
            with self.assertRaises(Invalid):normalize(data)

    def test_dimensions_and_original_size_limits_still_apply(self):
        data=bytearray(jpeg());start=data.index(b'\xff\xc0');data[start+5:start+7]=struct.pack('>H',8193)
        with self.assertRaises(Invalid):normalize(bytes(data))
        with self.assertRaises(Invalid):normalize(jpeg()+b'x'*MAX_MEDIA_BYTES)
        with self.assertRaises(Invalid):normalize_incoming_media(jpeg(),'image/png','image')


class JPEGToolTests(unittest.TestCase):
    setUp=fixtures.GrokToolTests.setUp
    setUpNative=fixtures.GrokToolTests.setUpNative
    connect=fixtures.GrokToolTests.connect
    ready=fixtures.GrokToolTests.ready
    incoming=fixtures.GrokToolTests.incoming
    submit=fixtures.GrokToolTests.submit
    callback=fixtures.GrokToolTests.callback
    start=fixtures.GrokToolTests.start
    call=fixtures.GrokToolTests.call

    def asset(self):
        mid=self.incoming(type='image',text='图片',mentioned=False)['id']
        with self.db.tx() as c:self.bridge.media.remember(c,mid,{'type':'image','is_self':False,'origin':'user'},{'id':'native-image'})
        raw=jpeg()+bytes(range(24))
        asset={'id':'img','state':'available','size':len(raw),'sha256':hashlib.sha256(raw).hexdigest(),'mime':'image/jpeg','variant':'standard','job_id':'download','retryable':False}
        self.fake.media_assets=lambda *a:[asset];self.fake.file_content=lambda a:raw
        return mid

    def test_history_image_reaches_grok_as_complete_jpeg(self):
        mid=self.asset();self.start('请读一下刚才的参考资料')
        self.assertEqual(self.call('history.search',types=['image'])['result']['items'][0]['message_id'],mid)
        self.assertEqual(self.call('media.read',message_id=mid)['result']['state'],'pending')
        self.bridge.media.worker_tick()
        result=self.call('media.read',message_id=mid)['result'];self.assertEqual(result['state'],'ready')
        data,mime=self.bridge.media.input_content(self.req['correlation_id'],0,self.req['result_contract']['headers']['Authorization'])
        self.assertEqual(data,jpeg());self.assertEqual(mime,'image/jpeg')
        self.assertEqual(self.bridge.media.row(mid)['variant'],'standard')
        blob=json.loads(self.bridge.media.row(mid)['blob'])
        self.assertEqual(blob['size'],len(data));self.assertEqual(blob['sha256'],hashlib.sha256(data).hexdigest())
        self.assertEqual(self.fake.sent,[])
        with self.assertRaises(PermissionError):self.bridge.media.input_content(self.req['correlation_id'],0,'Bearer wrong')
        self.callback(self.req,'合成验收结果')
        with self.assertRaises(PermissionError):self.bridge.media.input_content(self.req['correlation_id'],0,self.req['result_contract']['headers']['Authorization'])

    def test_old_false_failure_is_recoverable_without_replaying_jobs(self):
        mid=self.asset();self.bridge.media.update(mid,state='failed',detail='JPEG 格式无效')
        with patch.object(self.fake,'media_assets') as remote:
            self.bridge.media=ChatMedia(self.bridge)
            remote.assert_not_called()
        self.assertEqual(self.bridge.media.row(mid)['state'],'registered')
        self.assertEqual(self.db.rows('SELECT id FROM real_bot_jobs'),[]);self.assertEqual(self.fake.sent,[])
        self.start('帮我检查参考资料');self.call('media.read',message_id=mid);self.bridge.media.worker_tick()
        self.assertEqual(self.call('media.read',message_id=mid)['result']['state'],'ready')

    def test_true_bad_copy_explains_limit_and_is_not_reset_each_restart(self):
        mid=self.asset();self.fake.file_content=lambda a:b'not a JPEG'
        self.start();self.call('media.read',message_id=mid);self.bridge.media.worker_tick()
        result=self.call('media.read',message_id=mid)
        self.assertFalse(result['ok']);self.assertIn('不能据此判定原图损坏',result['result']['error'])
        self.bridge.media=ChatMedia(self.bridge);self.assertEqual(self.bridge.media.row(mid)['state'],'failed')
        self.assertEqual(self.fake.sent,[])


if __name__=='__main__':unittest.main()
