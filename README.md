# SubStore Server

在一台 Linux 主机上运行 Sub-Store、HTTPS 网关和按分享管理的 sing-box 中转。管理员通过 Tailscale 更新原订阅，收件人用带 Token 的 HTTPS 链接下载中转节点。

[AI 部署说明](AGENTS.md) · [中转源码](relay.py) · [网关规则](deploy/nginx.conf.in) · [离线测试](tests/test_relay.py)

## 快速安装

适用于全新、独立的 Ubuntu 主机。需要 Docker Engine 28+、Compose v2、systemd、Python 3.10+、已登录的 Tailscale 和直接绑定到网卡的公网 IPv4。安装器会申请短期 IP 证书，需要公网 TCP 80。确认已阅读 [部署前检查](AGENTS.md#部署前检查) 并同意证书服务条款后执行。

```sh
git clone https://github.com/crctdd/SubStore-Server.git
cd SubStore-Server
cp .env.example .env
chmod 600 .env
${EDITOR:-vi} .env
sudo bash deploy/install.sh .env
sudo bash /opt/substore-relay/deploy/check.sh
```

填入自己的公网 IPv4 和 Tailscale IPv4。示例地址只用于文档。每次安装从空数据目录开始。原生 App 的后端地址填 `http://<TAIL_IP>:3001`，公网分享地址填 `https://<PUBLIC_IP>:3001`。原订阅更新使用 Tailscale 地址。

## 运行逻辑

| 入口 | 用途 |
| --- | --- |
| 公网 TCP 80 | ACME 证书验证 |
| 公网 HTTPS 3001 | GET/HEAD 分享下载，必须通过 Token 验证 |
| Tailscale HTTP 3001 | 管理、直连订阅下载、分享管理 |
| 回环 13001 / 13004 | Sub-Store 后端 / Python 中转控制器 |
| 公网 TCP 24443–24542 | 默认中转端口池，按需绑定 |

控制器读取 Sub-Store 的分享记录，每次下载重新核对类型、名称、Token、到期时间及暂停状态。每个分享使用独立容器，组合里的每个成员占一个端口。控制器把独立随机凭据交给收件人，原始 Trojan 凭据仅用于服务器上的转发配置。格式转换只接收生成的中转节点。

当前支持本地订阅的首条 Surge 格式 Trojan，以及由这种订阅构成的组合。中转入口为 Shadowsocks TCP，支持按时间到期、暂停、恢复和删除。文件分享、次数限制、AGE 输出、UDP 转发和远程来源不在支持范围内。暂停和到期会停止容器，保留绑定供恢复或续期。手动永久删除或归档会释放端口，重新创建时使用新凭据。无 `mode` 的删除是编辑流程，保留绑定 45 秒供同 Token 重建。过期检查由后台轮询执行，实际断线耗时受 Docker 和后端响应影响。

公网路径为 `/share/sub/<名称>?token=<Token>` 或 `/share/col/<名称>?token=<Token>`。分享链接属于凭据。若原始密钥曾外泄，需要向上游申请更换。管理员的 Tailnet 访问权限应只授予可信设备。

## 验证与来源

```sh
python3 -B -m unittest discover -s tests -v
docker compose config -q
```

仓库包含独立中转控制器和部署配置。Sub-Store、sing-box、Nginx 与 Certbot 使用固定摘要的上游镜像，许可证分别遵循各项目。运行数据、真实地址、私钥、证书和日志由部署环境本地保存。

[Sub-Store](https://github.com/sub-store-org/Sub-Store) · [sing-box](https://github.com/SagerNet/sing-box) · [Nginx](https://nginx.org/) · [Certbot IP 证书说明](https://letsencrypt.org/2026/03/11/shorter-certs-certbot/)
