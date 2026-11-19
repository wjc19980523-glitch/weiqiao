"""Pinned native assets for the two supported desktop architectures."""
import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MAC = sys.platform == 'darwin'
WX_ASSET = 'wx-v2.5.0-darwin-arm64' if MAC else 'wx-v2.5.0-win32-x64.exe'
WX_NAME = 'wx' if MAC else 'wx.exe'
WX_SHA256 = ('99348f9085a904f24c7edb28fc9c00f3d10d7f6ab017ab8caa36683f0665ea32' if MAC else
             'e621be28b835dd8c65b69ce88b3753d23a78a742b88831fedcae1ae841fcad3f')
CF_NAME = 'cloudflared' if MAC else 'cloudflared.exe'
CF_SHA256 = ('97e24268d9704a570fab276293028f3580ae2c7d5d2678621a4809e90f776a5e' if MAC else
             'd5c1d82031da6253dcdcff64c944cd0fe063016edeb2e4fd088075fc9bd52d0a')
CF_ARCHIVE_SHA256 = '8c2f90277ef06a6080bb40b964d33f09f1188102f8798f2e344174b6cf41accf'


class UnsupportedPlatform(ValueError):
    """A known platform limitation, safe to explain in the connection wizard."""


def require_supported():
    machine = platform.machine().lower()
    if not ((sys.platform == 'win32' and machine in ('amd64', 'x86_64')) or
            (sys.platform == 'darwin' and machine in ('arm64', 'aarch64'))):
        raise UnsupportedPlatform('此版本的自动组件准备仅支持 Windows x64 和 Apple 芯片 Mac；Ubuntu / Linux 服务器尚未适配')


def default_data_dir():
    return Path.home()/'Library/Application Support/微桥' if MAC else ROOT/'data'
