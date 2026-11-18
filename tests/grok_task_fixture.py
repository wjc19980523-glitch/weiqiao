"""Drive the authenticated Grok callback protocol without any network or real send."""
import json
from unittest.mock import patch
import test_real_bridge as native

class GrokTaskFixture:
    callback=native.RealBridgeTests.callback

    def ask_grok(self):
        self.requests=[]
        return native.RealBridgeTests.submit(self)

    def action(self,text,action,reply=None,**kw):
        self.assertEqual(self.incoming(text,**kw)['decision'],'queued_real_bot')
        request=self.ask_grok()
        self.callback(request,json.dumps({'schedule_action':action},ensure_ascii=False))
        self.bridge.tick()
        result=json.loads(self.db.rows('SELECT result FROM grok_schedule_requests WHERE id=?',(request['correlation_id'],))[0]['result'])
        if action['action']=='clarify':
            self.bridge.tick()
        else:
            confirmation=self.ask_grok()
            payload=json.loads(confirmation['text'])
            self.assertEqual(payload['task_result']['success'],result['success'])
            self.assertIn('不要再次执行或安排 user_request',payload['question'])
            self.assertIn(json.dumps(result['success']),payload['question'])
            self.callback(confirmation,reply or ('Grok 的任务确认 '+result.get('code','') if result['success'] else 'Grok：这次没有成功创建，请重新指定。'))
            self.bridge.tick()
        return result

    def create_task(self,text='30分钟后提醒我睡觉'):
        self.enable()
        result=self.action(text,{'action':'create','command':text})
        self.assertTrue(result['success'],result)
        return self.db.rows('SELECT * FROM reminders WHERE id=?',(result['id'],))[0]

    def due_reply(self,text='Grok：到点了，休息一下。'):
        self.rem.tick();request=self.ask_grok()
        self.assertIn('scheduled_execution',request)
        self.callback(request,text);self.bridge.tick();self.rem.tick()
        return request
