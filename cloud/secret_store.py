"""Encrypt Grok keys with the worker's separate, read-only Docker secret."""
import base64
import json
import os
from pathlib import Path


def cipher():
    from cryptography.fernet import Fernet
    config = json.loads(Path(os.environ['WQ_WORKER_CONFIG']).read_text())
    return Fernet(config['encryption_key'].encode('ascii'))


def save(directory, token):
    destination = Path(directory) / 'bot-webhook-token.enc'
    destination.parent.mkdir(parents=True, exist_ok=True)
    pending = destination.with_suffix('.pending')
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(cipher().encrypt(token.encode('utf-8')))
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(destination)


def read(directory):
    try:
        path = Path(directory) / 'bot-webhook-token.enc'
        if not path.exists():
            return ''
        if path.stat().st_size > 65536:
            return ''
        return cipher().decrypt(path.read_bytes()).decode('utf-8')
    except Exception:
        return ''  # No fallback to another tenant's environment or key.
