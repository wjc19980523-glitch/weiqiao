"""Task-scoped callback credentials; never substitute the Bot's Webhook key."""
import re
import os
import secrets


def new_callback_token():
    """A routing prefix is not authorization: each worker verifies the full token."""
    tenant = os.environ.get('WQ_TENANT_ID', '') if os.environ.get('WQ_CLOUD') == '1' else ''
    if tenant and not re.fullmatch(r'[0-9a-f]{32}', tenant):
        raise ValueError('Invalid cloud tenant identity')
    return (tenant + '_' if tenant else '') + secrets.token_urlsafe(32)


def bearer_token(value):
    # RFC 9110 section 11.1: the scheme is case insensitive; credentials are not.
    # Our generated credentials are unpadded base64url, with a bounded length.
    if not isinstance(value,str):return ''
    match=re.fullmatch(r'(?i:Bearer) +([A-Za-z0-9_-]{32,128})',value)
    return match[1] if match else ''


def result_contract(token,maximum=None):
    contract={'method':'POST','authorization':'Bearer '+token,
              'headers':{'Authorization':'Bearer '+token,'Content-Type':'application/json'},
              'json_fields':['correlation_id','text'],
              'instructions':'Use headers.Authorization exactly as supplied for this task. It already includes Bearer and the actual callback_token. Do not send the literal words callback_token, a Webhook key, or a credential from another task. Do not print or store credentials in replies or logs.'}
    if maximum is not None:contract['max_text_length']=maximum
    return contract
