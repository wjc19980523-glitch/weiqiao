"""Interactive key entry only. Does not make requests, start jobs or change gates."""
import argparse
import getpass
import os
from pathlib import Path
import sys
from local_credentials import save_bot_token


def main():
    parser=argparse.ArgumentParser(description='在本机加密保存 Grok Bot Routine key')
    parser.add_argument('--data-dir',type=Path,default=Path(__file__).resolve().parent/'data')
    args=parser.parse_args()
    if not sys.stdin.isatty():
        raise SystemExit('请双击 configure-grok.cmd，或在交互式终端运行本程序。不要通过命令参数或管道传入 key。')
    if os.name!='nt':
        raise SystemExit('此工具仅支持 Windows。')
    print('请从 Grok Bot 的 Webhook 区域复制 key（不要复制 header）。')
    print('只保存到本机 Windows 用户加密文件；不会发送测试或启用自动聊天。')
    try:
        token=getpass.getpass('粘贴 key 后按 Enter（输入不回显；直接 Enter 取消）：')
        if not token:
            print('已取消，原有配置不变。')
            return
        save_bot_token(args.data_dir,token)
        token=None
        print('已加密保存。回到管理平台点击“刷新”，密钥状态应显示“已配置”。')
        print('无需重启服务。尚未验证 key 是否能成功调用 Grok Bot。')
    except ValueError as e:
        raise SystemExit(str(e)) from None


if __name__=='__main__':main()
