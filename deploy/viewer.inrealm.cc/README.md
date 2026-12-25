# InRealm2 单域名生产部署指南（`https://viewer.inrealm.cc`）

将私有后端（`inrealm2-cloud`）与前端（`inrealm2-frontend`）统一托管在 `https://viewer.inrealm.cc`：

- `https://viewer.inrealm.cc/api/*` → 反向代理至本机 `127.0.0.1:8000`（FastAPI / Docker）
- `https://viewer.inrealm.cc/preview/*` → 静态重写至 `/viewer/index.html`
- `https://viewer.inrealm.cc/` → 静态托管 `/opt/inrealm/inrealm2-frontend/web/`（含 `/viewer/`、`/owner/`、`/config.js`）

> **生产硬性校验提示（来自 `backend/app/config.py`）**  
> 在 `INREALM_ENV=production` 下，后端启动时**强制要求**：
> - `INREALM_DATABASE_URL` 使用 `postgresql+psycopg://` 且带 `sslmode=require`（或 `verify-ca` / `verify-full`）
> - `INREALM_REDIS_URL` 使用 **`rediss://`**（TLS）
> - `INREALM_STORAGE_BACKEND=s3` 且配置 `INREALM_S3_BUCKET`（支持 AWS S3、Cloudflare R2、MinIO HTTPS）
> - `INREALM_PUBLIC_BASE_URL`、`INREALM_VIEWER_BASE_URL`、`INREALM_CORS_ORIGINS` 均为裸 `https://` 源
> - `INREALM_PROVISIONING_KEY` 长度 ≥ 32 字符
>
> 因此 `deploy/viewer.inrealm.cc/docker-compose.production.yml` 默认连接托管 TLS 的 PostgreSQL / Redis 与私有 S3 兼容存储，不再使用开发环境的明文 `postgres` / `redis` 容器。

---

## 1. DNS 解析

在 Cloudflare / DNS 控制台为 **`viewer.inrealm.cc`** 添加记录指向你的 Linux 服务器公网 IP：

- `A` `viewer.inrealm.cc` → `<SERVER_PUBLIC_IP>`（如开启 Cloudflare 橙云，SSL/TLS 模式必须为 `Full (strict)`；首次签发 Let's Encrypt 证书建议先用灰云或确保 80/443 端口可达）

---

## 2. 服务器目录布局

在服务器上准备以下目录并分别克隆两个独立仓库：

```bash
sudo mkdir -p /opt/inrealm
sudo chown "$USER":"$USER" /opt/inrealm

cd /opt/inrealm
git clone https://github.com/danggiatri6-spec/inrealm2back.git inrealm2-cloud
git clone https://github.com/danggiatri6-spec/inrealm2front.git inrealm2-frontend
```

确认两个目录结构：

- `/opt/inrealm/inrealm2-cloud/deploy/viewer.inrealm.cc/`（后端与部署脚本）
- `/opt/inrealm/inrealm2-frontend/web/`（静态前端根目录）

确保服务器已安装 `docker` + `docker compose` 插件、`caddy`、`curl`。

---

## 3. 生成强密钥并填写 `.env`

```bash
cd /opt/inrealm/inrealm2-cloud/deploy/viewer.inrealm.cc
cp .env.production.example .env
chmod 600 .env

# 分别生成强随机密钥填入 INREALM_OWNER_API_KEY 与 INREALM_PROVISIONING_KEY
openssl rand -hex 32
openssl rand -hex 32
```

编辑 `.env`，替换所有 `CHANGE_ME_*` 占位符：

- `INREALM_ENV=production`
- `INREALM_PUBLIC_BASE_URL=https://viewer.inrealm.cc`
- `INREALM_VIEWER_BASE_URL=https://viewer.inrealm.cc`
- `INREALM_CORS_ORIGINS=https://viewer.inrealm.cc`
- `INREALM_DATABASE_URL`（托管 PostgreSQL，`sslmode=require`）
- `INREALM_REDIS_URL`（托管 Redis，`rediss://`）
- `INREALM_STORAGE_BACKEND=s3` + `INREALM_S3_BUCKET` + `INREALM_S3_REGION` + `INREALM_S3_ENDPOINT_URL`（Cloudflare R2 示例：`https://<ACCOUNT_ID>.r2.cloudflarestorage.com`）+ `AWS_ACCESS_KEY_ID` + `AWS_SECRET_ACCESS_KEY`
- `INREALM_OWNER_API_KEY` 与 `INREALM_PROVISIONING_KEY`
- `INREALM_STREAM_ICE_SERVERS`：必须至少配置一个可公网访问的 TURN/TURNS URL。仅配置 STUN 不足以支持运营商级 NAT 下的手机连接。JSON 示例见同目录 `.env.production.example`。
- `INREALM_STREAM_TURN_SHARED_SECRET`：至少 32 字符，必须与 Coturn 的 `static-auth-secret` 完全一致。后端会为每张观看凭证生成独立、随观看凭证过期的 TURN REST username/password，不会把长期共享密钥发送给手机。

**TURN 上线要求：**

- TURN 主机必须有公网可达的 UDP relay 端口范围，并按服务商/防火墙规则开放；建议同时配置 TCP/TLS 监听以覆盖受限网络。
- TURN URI 中的主机名必须与证书匹配（使用 `turns:` 时），证书链必须受手机系统信任。
- 使用 Coturn REST API（`use-auth-secret` + `static-auth-secret`）启用短期凭据；`.env` 中的共享密钥只保存在后端，不要复用 Cloud、Redis、数据库或服务器管理密码。建议设置合理的 TURN 用户配额、带宽限制和凭据有效期。
- 后端启动时会拒绝 STUN-only、缺少 TURN 共享密钥或密钥长度不足的生产配置。此项只验证配置结构，不代表公网 TURN 已连通；上线验收仍须从手机蜂窝网络完成 ICE relay 测试。

---

## 4. 接入 Caddy 并启动部署

在服务器主配置 `/etc/caddy/Caddyfile` 中引入站点配置：

```caddyfile
import /opt/inrealm/inrealm2-cloud/deploy/viewer.inrealm.cc/Caddyfile
```

> 可选：如需给 `/owner/` 控制台加一层 Basic Auth，先执行 `caddy hash-password` 生成哈希，再取消 `deploy/viewer.inrealm.cc/Caddyfile` 中 `handle /owner/*` 下的 `basic_auth` 注释并填入哈希。

执行部署脚本（会校验 `.env` 未保留默认密钥与占位符、校验 `Caddyfile`、构建镜像、自动执行 `alembic upgrade head`、启动 API 容器、等待 `http://127.0.0.1:8000/api/health` 返回 `200` 并重载 Caddy）：

```bash
cd /opt/inrealm/inrealm2-cloud/deploy/viewer.inrealm.cc
chmod +x deploy.sh
./deploy.sh
```

后续更新版本：

```bash
cd /opt/inrealm/inrealm2-cloud && git pull
cd /opt/inrealm/inrealm2-frontend && git pull
cd /opt/inrealm/inrealm2-cloud/deploy/viewer.inrealm.cc && ./deploy.sh
```

---

## 5. 上线后 4 项验收命令

```bash
# 1. API 健康检查与就绪检查
curl -fsS https://viewer.inrealm.cc/api/health
curl -fsS https://viewer.inrealm.cc/api/health/ready

# 2. Owner 控制台页面与运行期配置（应均为 200，且 /config.js 含 Cache-Control: no-cache）
curl -fsSI https://viewer.inrealm.cc/owner/
curl -fsSI https://viewer.inrealm.cc/config.js

# 3. Preview 路由重写验证（任意 ticket 路径应返回 /viewer/index.html，状态 200）
curl -fsS https://viewer.inrealm.cc/preview/tkt_smoke_test | grep -q '<script src="/config.js"></script>' && echo "OK: preview rewrite"

# 4. 确认公网未直接暴露 8000 端口（仅本机 127.0.0.1:8000 可达）
ss -tlnp | grep ':8000'
```

**SL Viewer 接入配置：**

- 将 SL Viewer 中的 `InRealmCloudApiBase` 设为 `https://viewer.inrealm.cc`（裸源，不要带末尾 `/` 或 `/api`）。
- 若需反向代理向后端透传客户端真实 IP，在 `.env` 中按 Docker 网桥网段设置 `FORWARDED_ALLOW_IPS`（默认 `127.0.0.1`）。
