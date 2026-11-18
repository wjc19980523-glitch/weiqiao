"""Task-scoped callback credentials; never substitute the Bot's Webhook key."""
import re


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
