# 微桥云端小规模试用版

本分支 `cloud-pilot` 独立于本地版 `main`。支持 Ubuntu 22.04 x64、Docker Engine + Compose，按 2 核 4GB、最多 3 个使用账号准备。管理员只负责开户；每个使用账号有自己的微信进程、Grok key、数据库、附件和任务。管理员若也使用微信，需要为自己再开一个使用账号。

不提供公开注册、账号删除、跨用户聊天查看或自动扩容。停用保留数据及名额，避免把旧数据分配给另一个人。CPU/内存有容器限额；建议先用 1–2 个账号、少量活跃群观察负载。3 个名额是配置上限，不代表所有消息量都能在 2 核 4GB 上稳定处理。

## 部署前

- 确认服务器可以访问 Grok、GitHub 和微信服务，域名已指向服务器。微信可能要求手机确认或再次扫码；平台不能绕过这些限制。
- 使用有效 HTTPS 证书。浏览器登录依赖 Secure Cookie，不支持裸 IP / HTTP 使用。
- 安装 Docker Engine 和 Compose，使用 [Docker 官方 Ubuntu 安装说明](https://docs.docker.com/engine/install/ubuntu/)。不要把主机 Python 改成容器运行环境；Debian 12 容器已包含[微信组件要求](https://thisnick.github.io/agent-wechat/setup/requirements/)的 glibc、FFmpeg、中文字体与图片依赖。
- 保留旧网站目录和配置。先在新目录部署，不复制 Windows 的 `data/` 或微信登录资料，也不要让本地版和云端版同时登录同一微信账号进行测试。

```bash
git clone --branch cloud-pilot --single-branch https://github.com/wjc19980523-glitch/weiqiao.git weiqiao-cloud
cd weiqiao-cloud
```

私有仓库需要使用你已有的 GitHub 登录方式。不要把 GitHub token、Grok key 或服务器密码写进仓库。

## 选择网站入口（只选一种）

已有宝塔、Nginx 或其他网站服务占用 80/443 时，使用现有反向代理模式：

```bash
sudo python3 -m cloud.manage configure --domain wq.hzshujian.com --slots 3 --proxy existing
```

此模式仅把平台发布到服务器本机 `127.0.0.1:18800`。在已有 HTTPS 站点中把该域名的所有路径转发到这个地址，配置示例见 `cloud/nginx-location.example.conf`。保留已有证书配置，先检查代理配置再重载。`Host` 必须是配置的域名，`X-Real-IP` 必须由代理覆盖，Grok 的 `/api/...` 回传也转发到同一个入口。

如果服务器上没有其他网站占用 80/443，可让随包的 Caddy 自动管理 HTTPS：

```bash
sudo python3 -m cloud.manage configure --domain wq.hzshujian.com --slots 3 --proxy caddy
```

此模式需开放 80/443，并保证域名能解析到服务器。两种模式都不对公网开放 18765、18768、18769 或各账号容器的 8080 端口。

`configure` 只运行一次，非空目录会拒绝覆盖。它生成 `cloud/runtime/` 内的随机凭据和独立数据目录；该目录已被 Git 和 Docker 构建上下文排除。Linux 上使用 `sudo` 是为了给容器 UID 10001 设置正确文件权限。

## 构建、开户和连接

```bash
sudo docker compose -f cloud/runtime/compose.json build
sudo docker compose -f cloud/runtime/compose.json up -d
sudo docker compose -f cloud/runtime/compose.json exec portal python -m cloud.manage bootstrap
```

最后一条命令在终端交互设置管理员用户名和密码，密码不回显，不存在默认管理员密码。初始化后不会覆盖已有管理员。

1. 打开 HTTPS 网站，以管理员身份登录。
2. 在“账号管理”创建使用账号，将用户名、初始密码和网址交给对方。
3. 对方首次登录必须改密码，然后进入平台，点击“连接微信”，用自己的手机扫码确认。
4. 打开 Grok 连接页，把配置说明交给自己的 Grok Bot。将 Grok Routine → Webhook 的 **POST to 地址**和 **key** 填回平台，点击“保存并验证”。
5. 页面显示“Grok Bot 连接已验证”表示收到有效回传。仅能打开网页、微信已扫码，或 Grok 接受请求，都不等于双向验证成功。

固定回传地址已由域名自动设置，不需要临时隧道，也不需要用户填写服务器端口。日常连接、群/私聊、任务和日报设置均在平台完成。所有回复与任务内容仍经过 Grok，平台不生成固定自动回复。

## 管理和故障恢复

- 管理员可以停用/启用账号、重置密码；重置后该账号的原会话失效，需要用户重新改密码。
- 停用后立即拒绝新请求，并停止该账号后台。若管理入口与账号容器之间失联，后台最迟在 30 秒租约到期后停止。已经发送到外部的请求无法撤回。
- 容器和服务重启会保留账号、密钥和任务；微信组件自动启动并恢复自己的资料。如果微信要求重新认证，用户仍需手机确认。过期任务不会集中补发，状态不确定的发送也不会盲目重试。
- 管理入口故障时按租约停止后台是有意设计，防止账号已被停用而后台继续执行。恢复入口后，仅重新启动仍启用且已修改初始密码的账号。
- 查看容器状态和资源：

```bash
sudo docker compose -f cloud/runtime/compose.json ps
sudo docker compose -f cloud/runtime/compose.json logs --tail 80 portal worker-1
sudo docker stats --no-stream
df -h
```

日志不记录请求正文、Cookie 或 key。聊天记录和附件会占用磁盘，目前没有自动删历史记录；管理员需定期检查剩余空间、备份并按实际负载扩容。容器健康表示进程可用，不代表微信账号或 Grok 已完成连接验证。

忘记管理员密码时，通过服务器终端交互恢复，不存在公开重置入口：

```bash
sudo docker compose -f cloud/runtime/compose.json exec portal python -m cloud.manage recover-admin
```

## 更新、备份和回退

先记下 `git rev-parse HEAD` 的旧提交号。在低峰时停止服务并备份：

```bash
sudo docker compose -f cloud/runtime/compose.json stop
sudo install -d -m 700 backups
sudo sh -c 'umask 077; tar -czf "backups/weiqiao-$(date +%Y%m%d-%H%M%S).tgz" cloud/runtime'
```

备份含登录资料、聊天记录、账号密码哈希和解密密钥，必须作为私密资料保存，不上传 GitHub。停止期间不收发消息。Caddy 的证书在 Docker 命名卷内，不包含在此备份中；保留卷即可继续使用，换服务器会重新申请证书。

```bash
git pull --ff-only origin cloud-pilot
sudo docker compose -f cloud/runtime/compose.json build
sudo docker compose -f cloud/runtime/compose.json up -d
```

更新不要重新运行 `configure`，不要执行 `down -v`。如需要回退，停止云端容器，切回记录的旧提交再构建；若新版已修改数据结构，先将当前 `cloud/runtime` 改名保留，再从对应备份恢复到原路径并检查 UID 10001 权限。不要覆盖唯一一份数据。原本地版目录、运行进程和 GitHub `main` 不受云端更新影响。

## 验收范围

开发验收使用合成账号和消息：账号权限、CSRF、登录限流、两账号独立容器、回传鉴权与去重、密钥加密、中文图片、Linux 微信组件启动、容器重启、停用与租约失效。自动化不会向真实微信或 Grok 发送消息。

```bash
python -m unittest discover -s tests -p test_cloud.py -v
docker build -f cloud/Dockerfile -t weiqiao-cloud:pilot .
python -m cloud.acceptance
```

最后一条只使用独立 `weiqiao-acceptance` 项目和 `cloud/test-runtime/`，仅在本机开放随机回环端口；测试完可执行 `docker compose -f cloud/test-runtime/compose.json -p weiqiao-acceptance down` 停止测试容器。不能把验收配置当生产配置使用。

实际阿里云服务器的 DNS、HTTPS、网络出口及真实微信/Grok 的完整收发，仍需部署后使用自己的账号验证。云端固定域名可以避免临时回传网址失效，但不能保证外部服务或网络永不故障。
