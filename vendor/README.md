# 项目内 PDF 依赖

此目录保留原始 PyPI wheel，通过 Python zipimport 使用；不安装系统级组件，不更改全局 Python 环境。

- pypdf **7.1.0**，纯 Python，BSD-3-Clause。
- 来源：https://pypi.org/project/pypdf/7.1.0/
- 文件：`pypdf-7.1.0-py3-none-any.whl`
- SHA-256：`47cca6b24bdcf4c4d65b5f7b8b972535c61710a061261e737688777cfd9a7bfb`
- 许可证原文保留于 wheel 内的 `pypdf-7.1.0.dist-info/licenses/LICENSE`。

下载及部署时已校验 SHA-256，PDF 子进程在导入前再次核验。恢复命令：

```powershell
python -m pip download --no-deps --only-binary=:all: --dest vendor pypdf==7.1.0
```

PDF 仅在独立子进程中解析。单次 20 秒、进程内存 512 MiB、源文件 10 MiB、最多50页/16000字符；不执行 JavaScript、不提取嵌入附件、不跟随链接，不含 OCR。加密 PDF 明确拒绝。
