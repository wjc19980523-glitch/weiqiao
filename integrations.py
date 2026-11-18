"""Replaceable adapter contracts and an independent, non-official Bot bridge."""
import http.client
import ipaddress
import json
import os
import socket
import ssl
from urllib.parse import urlsplit
from local_credentials import allowed_hosts, bot_token


class Invalid(ValueError):
    pass


class Unsupported(Invalid):
    pass


class BotHTTPError(Invalid):
    def __init__(self,status):
        self.status=status
        super().__init__('Bot 返回 HTTP '+str(status))


class WeChatAdapter:
    capabilities = {'text': False, 'image': False, 'voice': False}

    def send(self, kind, text, *, idempotency_key):
        raise Unsupported('微信适配器未连接，不能发送')


class Simulator(WeChatAdapter):
    capabilities = {'text': True, 'image': False, 'voice': False}

    def send(self, kind, text, *, idempotency_key):
        if not self.capabilities.get(kind, False):
            raise Unsupported('模拟适配器不支持该发送类型：' + str(kind))
        return {'external_id': 'sim-out-' + idempotency_key, 'status': 'simulated', 'text': text}


def validate_url(url, resolve=True, data_dir=None, approved_hosts=()):
    try:
        p = urlsplit(url)
        if p.scheme != 'https' or not p.hostname or p.username or p.password or p.fragment or p.query or p.port not in (None, 443):
            raise Invalid('Webhook 仅允许无凭据、无查询参数的 HTTPS 443 地址')
        host = p.hostname.encode('idna').decode('ascii').lower()
        allowed = allowed_hosts(data_dir) | set(approved_hosts)
        if host not in allowed:
            raise Invalid('Webhook 域名未列入本地 BOT_ALLOWED_WEBHOOK_HOSTS 白名单')
        addresses = list(dict.fromkeys(x[4][0] for x in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))) if resolve else []
        if resolve and (not addresses or any(not ipaddress.ip_address(a).is_global for a in addresses)):
            raise Invalid('Webhook 必须解析到公网地址，拒绝本机、内网和保留地址')
        return host, p.path or '/', addresses
    except (ValueError, UnicodeError, OSError) as e:
        if isinstance(e, Invalid):
            raise
        raise Invalid('Webhook 地址或 DNS 无效') from None


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, ip, timeout):
        super().__init__(host, timeout=timeout, context=ssl.create_default_context())
        self.ip = ip

    def connect(self):
        # Connect to the already checked address; TLS still validates the original hostname.
        sock = socket.create_connection((self.ip, 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def mock_bot(request):
    return {'correlation_id': request['correlation_id'], 'text': '【模拟 Grok Bot，非真实 AI】已收到：' + request['text'][:500]}


def request_body(request,settings):
    """Serialize identity before text; never append identity after unbounded context."""
    routine=settings['bot_mode']=='grok_routine'
    source=request.get('_routine_trigger',request) if routine else request
    payload={settings['correlation_field']:source['correlation_id']}
    # Keep legacy custom field mappings, including a text field named correlation_id.
    for key in ('schema_version','kind','callback_url','result_contract','callback_token'):
        if key in source and key not in (settings['text_field'],settings['correlation_field']):payload[key]=source[key]
    payload[settings['text_field']]=source['text']
    for key,value in source.items():
        if key not in ('text','correlation_id','_routine_trigger',settings['text_field'],settings['correlation_field']):payload[key]=value
    raw=json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode('utf-8')
    if routine and '_routine_trigger' in request and len(raw)>4096:raise Invalid('Grok 触发请求超过4 KiB；已阻止发送不完整任务')
    return raw


def call_bot(request, settings, data_dir=None, token_override=None):
    host, path, ips = validate_url(settings['webhook_url'], data_dir=data_dir)
    token = bot_token(data_dir) if token_override is None else token_override
    routine = settings['bot_mode'] == 'grok_routine'
    if not token or '\r' in token or '\n' in token or len(token) > 8192:
        raise Invalid('BOT_WEBHOOK_TOKEN 未配置或格式无效')
    if not routine and len(token) < 24:
        raise Invalid('未配置有效 BOT_WEBHOOK_TOKEN（至少 24 字符）')
    payload=request_body(request,settings)
    conn = PinnedHTTPS(host, ips[0], settings['timeout'])
    try:
        conn.request('POST', path, body=payload, headers={
            'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token,
            'Idempotency-Key': request['correlation_id']})
        response = conn.getresponse()
        # No redirects, proxies or remote media downloads.
        body = response.read(65537)
        if len(body) > 65536:
            raise Invalid('Bot 响应超过 64 KiB')
        if routine:
            # Official Grok Bot Routine: 200 acknowledges a run, not a chat result.
            # Do not parse this body as text or assume the provider deduplicates deliveries.
            if response.status != 200:
                raise BotHTTPError(response.status)
            return None
        if response.status == 202:
            return None
        if response.status != 200:
            raise BotHTTPError(response.status)
        data = json.loads(body)
        if data.get(settings['correlation_field']) != request['correlation_id']:
            raise Invalid('Bot 响应关联 ID 不匹配')
        result = data.get(settings['response_field'])
        if not isinstance(result, str) or not result.strip() or len(result) > 8000:
            raise Invalid('Bot 响应文本无效')
        return result
    finally:
        conn.close()
