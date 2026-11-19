# 微桥 Weiqiao

连接微信与 Grok Bot 的管理平台。通过中文网页完成微信扫码、Grok 连接验证、群聊/私聊选择和定时任务管理；日常使用不需要 Codex。

**当前为 `cloud-pilot` 云端试用分支：Ubuntu 22.04 + Docker，管理员统一开户，最多 3 个独立使用账号。没有公开注册入口。云端安装与更新请看 [cloud/README.md](cloud/README.md)，不要在服务器上直接运行本地版 `app.py`。**

本地版继续保留在 `main` 分支。下面的 Windows/Mac 说明用于本地版，不用于公网部署。

## 已实现

- 群聊 @ 与选定联系人的私聊；所有回复、任务确认与到点内容均由 Grok 处理。
- 图片、语音与文件接入，按授权查询上下文、文档和聊天记录。
- 单次、固定间隔及每天/每周的持久化任务；复杂循环使用明确的首次时间和间隔。
- 群日报/周报，以及由用户选择来源群、接收联系人和时间的个人日报。
- 微信原生引用回复，长回复分段仍对应同一条原消息。
- 会话隔离、发送回执、去重、重启恢复和运行诊断。

性格在 Grok Bot 内设置。平台负责连接、资料准备、调度与消息投递。记录中的状态与发送回执决定是否真正完成，不以 Bot 的口头承诺代替任务保存结果。

## Windows 使用

需要 Windows x64、Python 3.12 或更新版本。进入项目目录后运行：

```powershell
python -X utf8 launch.py
```

也可双击 `start.cmd`。浏览器打开 `http://127.0.0.1:18765`，首次创建平台账号，然后在“连接”页面完成微信扫码和 Grok 配置。

微信与回传程序不放进 Git 仓库。页面连接向导会准备固定版本组件；也可以仅下载并校验，随后自行在平台连接：

```powershell
python native_runtime.py prepare
python prepare_callback.py
```

这两个准备命令不会代替用户登录微信或触发 Grok。Grok 连接需填写 Bot 提供的连接地址和 key，并验证结果回传。无需安装官方桌面微信来维持该接入组件。

### Grok 配置入口与网站部署

“连接 → Grok Bot”中的“填写 Grok 地址和 key”始终可见。POST to 地址和 key 来自 Grok 的 Routine → Webhook；第 1 步的 HTTPS 结果接收地址是平台自己的回传入口。回传准备失败时可先填写，但需要第 1 步成功后再保存并验证，填写本身不会触发 Bot 或保存密钥。

临时隧道日志出现 `Unauthorized: Tunnel not found` 时，即使程序进程仍在，也会显示地址失效；点击“准备或恢复连接”可重建。Windows 回传程序沿用电脑已有的系统代理，新域名生成后会等待 DNS 解析。重建后需要更新 Grok Routine 中的旧回传地址、恢复已暂停的 Routine，再验证连接。页面刷新不会自行重建通道或发送 Bot 验证请求，历史失败消息也不会自动重发。

有固定域名时，回传地址形如 `https://你的域名/api/connection/result`。反向代理需要将回传接口交给平台的 18769 端口；只代理管理页面的 18765 端口不能代替回传通道。完整任务能力还依赖同一回传服务承接任务结果、工具和媒体接口。

当前源码不是完整的 Ubuntu / Linux 服务器版。直接运行可能打开网页，但自动下载/启动微信与临时回传组件、页面中的系统密钥保存尚未完成 Linux 适配。Linux 现有密钥读取仅支持由部署环境提供 `BOT_WEBHOOK_TOKEN`；不能把输入框出现或本机接收器启动当作服务器版已可用。修改固定回传地址也不会完成微信运行环境的适配。

## Apple 芯片 Mac

支持目标为 Apple M 系列、macOS 15 或更新版本。Mac 便携包自带 Python 和必要组件，通过以下命令构建：

```powershell
python packaging/macos/build.py
```

生成文件位于 `dist/`，当前版本为 **1.0.3（循环任务修复版）**，包含图片读取和引用回复修复。构建器根据固定依赖清单下载并校验，支持在 Windows 准备 Mac ZIP。

`dist/` 不上传源代码仓库；当前仓库未发布安装包附件。Mac 真机验收、Developer ID 签名和公证尚未完成。使用说明见 [Mac 打包说明](packaging/macos/使用说明.txt)。

## 数据与运行

Windows 数据位于本地 `data/`，Mac 数据位于 `~/Library/Application Support/微桥/`。微信登录资料、Grok 密钥、聊天内容、附件、任务数据库与备份均不上传 GitHub。安装新副本需要重新连接账号，代码仓库不能恢复私人聊天或登录。

当前管理页面只监听本机。使用临时回传通道时只公开带鉴权的任务接口，不开放管理后台。电脑或平台停止运行期间不能执行任务；第三方接口的响应耗时、登录状态与媒体能力仍影响最终完成时间。

## 开发与同步

- [架构与功能边界](docs/README.md)
- [开发、验证和 GitHub 同步](docs/DEVELOPMENT.md)
- [项目维护约定](AGENTS.md)

```powershell
python -X utf8 -m unittest discover -s tests -v
```

首次导入所对应的运行源码已通过 **386 项 Python 回归测试**。测试使用隔离数据库和模拟传输，不代表所有功能均已在 Mac 或真实账号上验收。Windows 还可运行 `test.cmd` 进行进程验收和可用时的 JavaScript 语法检查。

后续功能优化完成、通过相应验证后同步本仓库。历史实机截图和验收记录保留本地；仓库文档只包含脱敏使用与开发说明。

## 第三方组件

微信接入基于 Agent WeChat 2.5.0，临时回传使用 cloudflared；PDF 使用项目内的 pypdf wheel。下载版本和摘要在代码及 `packaging/macos/dependencies.json` 中固定。第三方许可证和声明保留在 `tools/`、`vendor/` 及依赖包内；各组件遵循各自许可证。
