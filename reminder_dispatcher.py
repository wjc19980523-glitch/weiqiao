"""Bounded independent group dispatch: one slow network call cannot stall every group."""
from concurrent.futures import ThreadPoolExecutor
from db import log

class ReminderDispatcher:
    def __init__(self):
        self.pool=ThreadPoolExecutor(max_workers=4,thread_name_prefix='scheduled-group')
        self.pending={}

    @staticmethod
    def execute(view):
        try:
            root=getattr(view,'root',None)
            if root is not None and view.wechat.profile()['wxid']!=root.wechat.profile()['wxid']:return
            view.bridge.reminders.tick()
        except Exception:
            with view.store.tx() as c:log(c,'reminder.worker_error','本群任务调度异常；未记录内容或凭据','ERROR')

    def tick(self,views):
        for identity,view in views:
            previous=self.pending.get(identity)
            if previous is None or previous.done():self.pending[identity]=self.pool.submit(self.execute,view)

    def close(self):self.pool.shutdown(wait=True,cancel_futures=True)
