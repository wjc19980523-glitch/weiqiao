"""Download only the pinned portable tunnel client; do not start a tunnel."""
import hashlib
import io
from pathlib import Path
import tarfile
import urllib.request
from callback_runtime import EXE, SHA256
from runtime_platform import MAC, CF_ARCHIVE_SHA256, require_supported


def prepare():
    require_supported()
    if EXE.exists():
        if hashlib.sha256(EXE.read_bytes()).hexdigest()!=SHA256:
            raise RuntimeError('Existing binary does not match; no overwrite performed')
    else:
        asset='cloudflared-darwin-arm64.tgz' if MAC else 'cloudflared-windows-amd64.exe'
        url='https://github.com/cloudflare/cloudflared/releases/download/2026.11.0/'+asset
        with urllib.request.urlopen(url,timeout=60) as response:
            data=response.read(65*1024*1024)
        if MAC:
            if hashlib.sha256(data).hexdigest()!=CF_ARCHIVE_SHA256:
                raise RuntimeError('Archive SHA-256 mismatch')
            # Read one fixed regular member; never extract archive paths or symlinks.
            with tarfile.open(fileobj=io.BytesIO(data),mode='r:gz') as archive:
                members=[m for m in archive if m.isfile() and m.name in ('cloudflared','./cloudflared') and m.size<65*1024*1024]
                if len(members)!=1:raise RuntimeError('Unexpected tunnel archive')
                data=archive.extractfile(members[0]).read()
        if hashlib.sha256(data).hexdigest()!=SHA256:
            raise RuntimeError('SHA-256 mismatch; no program saved or executed')
        EXE.parent.mkdir(parents=True,exist_ok=True)
        EXE.write_bytes(data)
        if MAC:EXE.chmod(0o755)

def main():
    prepare()
    print('Portable client verified. No tunnel started. Use Connection Settings to enable it.')


if __name__=='__main__':main()
