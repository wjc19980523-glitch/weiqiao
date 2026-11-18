"""Default essentials, using synthetic native/Bot fixtures and isolated stores."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core_features import CoreFeatures
from group_workspaces import GroupWorkspaces
from integrations import Invalid
from test_connections import test_dns
import test_real_bridge as fixtures


class CoreFeatureTests(unittest.TestCase):
    setUp = fixtures.RealBridgeTests.setUp
    connect = fixtures.RealBridgeTests.connect
    ready = fixtures.RealBridgeTests.ready
    incoming = fixtures.RealBridgeTests.incoming
    submit = fixtures.RealBridgeTests.submit
    callback = fixtures.RealBridgeTests.callback

    def policy(self, verified=True):
        self.ready('off', verified)
        self.runtime = SimpleNamespace(snapshot=lambda: {'running':False,'callback_url':''})
        self.core = CoreFeatures(self.bridge,self.runtime)
        self.reconcile()

    def reconcile(self):
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            self.core.reconcile(force=True)

    def test_defaults_activate_and_optional_features_stay_off(self):
        self.policy()
        self.assertEqual(self.bridge.profile()['mode'],'auto')
        self.assertTrue(self.bridge.context.profile()['enabled'])
        self.assertTrue(self.bridge.context.profile()['documents'])
        self.assertTrue(self.bridge.media.profile()['enabled'])
        self.assertFalse(self.bridge.reminders.profile()['enabled'])
        self.assertEqual(self.bridge.reports.profile()['mode'],'off')
        self.assertEqual(self.bridge.feedback.profile()['mode'],'off')
        self.assertEqual(self.fake.sent,[])

    def test_waiting_for_bot_keeps_basic_receive_and_media_available(self):
        self.policy(False)
        self.assertFalse(self.core.bot_ready)
        self.assertTrue(self.wx.profile()['receive_enabled'])
        self.assertTrue(self.bridge.context.profile()['documents'])
        self.assertTrue(self.bridge.media.profile()['enabled'])
        self.assertEqual(self.incoming()['decision'],'bot_connection_pending')
        self.assertEqual(self.db.rows('SELECT * FROM real_bot_jobs'),[])

    def test_reconciliation_preserves_jobs_revisions_and_optional_settings(self):
        self.policy()
        self.bridge.reminders.configure(dict(enabled=True,group_id='100@chatroom',confirmed=True))
        self.incoming()
        profiles=[self.bridge.profile(),self.bridge.context.profile(),self.bridge.media.profile()]
        jobs=self.db.rows('SELECT * FROM real_bot_jobs')
        self.reconcile();self.reconcile()
        self.assertEqual(profiles,[self.bridge.profile(),self.bridge.context.profile(),self.bridge.media.profile()])
        self.assertEqual(jobs,self.db.rows('SELECT * FROM real_bot_jobs'))
        self.assertTrue(self.bridge.reminders.profile()['enabled'])

    def test_default_mentions_ignore_legacy_switches_but_not_scope_or_echo(self):
        self.policy()
        with self.db.tx() as c:c.execute("UPDATE rules SET enabled=0,keyword='obsolete',cooldown=3600")
        self.assertEqual(self.incoming()['decision'],'queued_real_bot')
        self.assertEqual(self.incoming()['decision'],'queued_real_bot')
        self.assertEqual(self.incoming(mentioned=False)['decision'],'mention_required')
        self.assertEqual(self.incoming(is_self=True)['decision'],'self_or_loop')
        self.assertEqual(self.incoming(group_id='wechat:200@chatroom')['decision'],'self_or_loop')

    def test_no_automatic_enrollment_of_discovered_rooms(self):
        self.policy()
        self.wx.update(target='',receive_enabled=False)
        self.reconcile()
        self.assertFalse(self.core.bot_ready)
        self.assertFalse(self.wx.profile()['receive_enabled'])
        self.assertEqual(self.wx.profile()['target'],'')
        other=self.db.rows("SELECT enabled,allow_reply FROM groups WHERE id='wechat:200@chatroom'")[0]
        self.assertEqual(other,dict(enabled=0,allow_reply=0))

    def test_stale_quick_tunnel_cannot_reenable_bot(self):
        self.policy()
        # Preserve a verified fingerprint to model an expired temporary receiver.
        callback='https://fixture.trycloudflare.com/api/connection/result'
        with patch.object(self.conn,'snapshot',return_value={'return_verified':True,'callback_url':callback}):
            self.reconcile()
            self.assertFalse(self.core.bot_ready)
            self.runtime.snapshot=lambda: {'running':True,'callback_url':callback}
            self.reconcile()
            self.assertTrue(self.core.bot_ready)

    def test_enrolled_group_legacy_receive_flags_migrate_without_other_groups(self):
        self.policy()
        self.wx.update(receive_enabled=False)
        with self.db.tx() as c:c.execute("UPDATE groups SET enabled=0,allow_reply=0 WHERE id='wechat:100@chatroom'")
        self.reconcile()
        self.assertTrue(self.wx.profile()['receive_enabled'])
        self.assertEqual(self.db.rows("SELECT enabled,allow_reply FROM groups WHERE id='wechat:100@chatroom'")[0],dict(enabled=1,allow_reply=1))
        self.assertEqual(self.fake.sent,[])

    def test_new_group_can_be_added_while_bot_pending_and_has_defaults(self):
        self.policy(False)
        root=SimpleNamespace(store=self.db,service=self.svc,wechat=self.wx,bridge=self.bridge,
                             connections=self.conn,callback_runtime=self.runtime)
        manager=GroupWorkspaces(root,receiver_restored=True)
        self.addCleanup(manager.close)
        result=manager.add(dict(group_id='200@chatroom',name='其他群',features='chat',confirmed=True))
        view=manager.selected(result['id'])
        self.assertTrue(view.wechat.profile()['receive_enabled'])
        self.assertTrue(view.bridge.context.profile()['enabled'])
        self.assertTrue(view.bridge.media.profile()['enabled'])
        self.assertFalse(view.bridge.core_features.bot_ready)
        self.assertFalse(view.bridge.reminders.profile()['enabled'])

    def test_legacy_api_cannot_disable_core_or_change_real_rules(self):
        self.policy()
        for path,data in [('/api/bridge/config',{'mode':'off'}),('/api/context/config',{'enabled':False}),
                          ('/api/media/config',{'enabled':False}),('/api/wechat/pause',{}),
                          ('/api/groups',{'id':'wechat:100@chatroom','enabled':False,'allow_reply':True}),
                          ('/api/rules',{'group_id':'wechat:100@chatroom'})]:
            with self.assertRaises(Invalid):self.core.check_request(path,data)
        self.core.check_request('/api/rules',{'group_id':'sim-group'})
        self.core.check_request('/api/reminders/config',{'enabled':False})

    def test_default_reply_roundtrip_and_restart_does_not_repeat(self):
        self.policy()
        self.incoming()
        request=self.submit()
        self.callback(request)
        self.bridge.tick()
        self.assertEqual(len(self.fake.sent),1)
        from real_bridge import RealBotBridge
        self.bridge=RealBotBridge(self.db,self.conn,self.wx)
        self.svc.real_bridge=self.bridge
        self.core=CoreFeatures(self.bridge,self.runtime)
        self.reconcile()
        self.bridge.tick()
        self.assertEqual(len(self.fake.sent),1)
        self.assertTrue(self.core.bot_ready)


if __name__=='__main__':unittest.main()
