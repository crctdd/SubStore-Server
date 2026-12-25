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
| 公网 TCP 和 UDP 24443–24542 | 默认中转端口池，按需绑定 |

控制器读取 Sub-Store 的分享记录，每次下载重新核对类型、名称、Token、到期时间及暂停状态。每个分享使用独立容器，每个去重后的节点占一个端口。控制器把独立随机凭据交给收件人，原始上游凭据仅用于服务器上的转发配置。格式转换只接收生成的中转节点。

新分享读取 Sub-Store 处理后的 sing-box 出站配置，支持本地订阅、远程订阅和组合。支持 Trojan、Hysteria2、Snell v4/v6、VMess、AnyTLS，以及符合字段校验的 Shadowsocks、VLESS、TUIC。只接受受支持的节点和传输选项。新分享会固定创建时的去重节点集合，不会自动加入以后新增的节点。原节点配置发生变化时需要重新创建分享。已有旧版绑定保留每个成员的首条 Trojan。中转入口为 Shadowsocks，TCP 和 UDP 共用同一个端口，支持按时间到期、暂停、恢复和删除。文件分享、次数限制、AGE 输出不在支持范围内。暂停和到期会停止容器，保留绑定供恢复或续期。手动永久删除或归档会释放端口，重新创建时使用新凭据。无 `mode` 的删除是编辑流程，保留绑定 45 秒供同 Token 重建。过期检查由后台轮询执行，实际断线耗时受 Docker 和后端响应影响。

UDP 转发需要上游节点支持 UDP。已导入的分享需刷新订阅以获取 UDP 标记。升级已有部署时，先备份并确认防火墙允许中转端口的 TCP 和 UDP，再更新控制器并重启服务。重启会中断现有连接，保留绑定记录可继续使用原端口和凭据。

使用整张证书 SHA-256 指纹的节点时，中转容器使用单独固定摘要的 sing-box 1.15.0-beta.6，并启用证书校验。其他节点继续使用 1.14.10。多个节点共享一个容器时，只要其中一个需要证书指纹，就使用兼容镜像。创建前检查端口池剩余容量。大型订阅启动时间较长，建议先在客户端建立小组合。

公网路径为 `/share/sub/<名称>?token=<Token>` 或 `/share/col/<名称>?token=<Token>`。分享链接属于凭据。若原始密钥曾外泄，需要向上游申请更换。管理员的 Tailnet 访问权限应只授予可信设备。

## 验证与来源

```sh
python3 -B -m unittest discover -s tests -v
docker compose config -q
```

仓库包含独立中转控制器和部署配置。Sub-Store、sing-box、Nginx 与 Certbot 使用固定摘要的上游镜像，许可证分别遵循各项目。运行数据、真实地址、私钥、证书和日志由部署环境本地保存。

[Sub-Store](https://github.com/sub-store-org/Sub-Store) · [sing-box](https://github.com/SagerNet/sing-box) · [Nginx](https://nginx.org/) · [Certbot IP 证书说明](https://letsencrypt.org/2026/03/11/shorter-certs-certbot/)

## 上游源码及独立构建

[原始源码](vendor/Sub-Store/) 是 [Sub-Store 2.45.0](https://github.com/sub-store-org/Sub-Store/releases/tag/2.45.0) 的完整 Git 快照，提交为 `db2bea4c84e7b14a73b8af9ab91f8500e4ac2d0b`，包含 [AGPL-3.0 许可证](vendor/Sub-Store/LICENSE)、后端、配置、脚本、测试和依赖锁文件。源码保留上游原样，未包含运行数据。网页前端单独收录在下方目录。HTTP-META 作为镜像中的独立组件提供。

默认部署沿用 compose.yaml 中的固定镜像。镜像内的 `sub-store.bundle.js` 与官方 2.45.0 发布文件的 SHA-256 相同，值为 `6f608ef99e2cd518a0b86efa41980f02a1ddca91befb4ac23c915898f734159a`。

如需单独从源码构建后端，请准备 Node.js 24、pnpm 11、Python 3.10+ 和 curl，在仓库根执行以下命令。输出目录必须尚不存在。

```sh
bash build-upstream.sh ./local-build
```

脚本在临时目录构建，核对 GitHub 发布的 shoutrrr-ts 0.2.0 压缩包摘要，并在临时锁文件内补齐完整性校验。产物为 `local-build/sub-store.bundle.js`。上游发布流程还会更新 Mihomo 版本字符串，因此独立构建的字节内容可能不同。该命令不替换部署镜像。

## 网页前端源码

[Sub-Store-Front-End](vendor/Sub-Store-Front-End/) 收录 [2.34.6](https://github.com/sub-store-org/Sub-Store-Front-End/releases/tag/2.34.6) 的完整源码，提交为 `fdea554e75813a3b7884b5916b2f8c4d933d04d8`，遵循 [GPL-3.0](vendor/Sub-Store-Front-End/LICENSE)。镜像内的 161 个网页文件与官方 `dist.zip` 逐一核对，路径和内容一致。仓库保留上游原始环境模板，开发地址仅供示例。实际部署使用自己的地址。

在单独的工作副本中使用 Node.js 24、pnpm 11 构建网页。与后端同源部署时使用空的 `VITE_API_URL`，并根据实际部署路径设置 `VITE_PUBLIC_PATH`。

```sh
cd vendor/Sub-Store-Front-End
pnpm install --frozen-lockfile --ignore-scripts
VITE_API_URL="" pnpm build
```

构建输出位于 `dist/`。默认 Docker 部署使用镜像内的网页资源。单独构建不会替换服务端文件。
