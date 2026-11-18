"""Offline-only browser QA server. It cannot call any external Bot."""
import sys
import time
import threading
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app import ConsoleServer

root=Path(__file__).resolve().parents[1]
data=root/'.test-artifacts'/('browser-wizard-'+time.strftime('%Y%m%d-%H%M%S'))
server=ConsoleServer(18766,data)


def fake_transport(request,settings,data_dir=None):
    # Local stub visibly labelled. No http.client / urllib / socket requests.
    return '【本地验收桩，未连接真实 Bot】连接测试已收到'


with patch('connections.call_bot',side_effect=fake_transport), patch('connections.validate_url',return_value=('qa.example.org','/test',['8.8.8.8'])):
    threading.Thread(target=server.worker,daemon=True).start()
    print('Offline wizard QA: http://127.0.0.1:18766/#settings',flush=True)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.halt.set();server.server_close()
