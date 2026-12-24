# 无畏契约国服每日商店服务

独立、多用户的 HTTP API，包含 QQ 扫码授权、凭证持久化和每日商店查询。内置操作页面与 OpenAPI 文档。

## 本地启动

需要 Python 3.13 或以上。Windows PowerShell 中执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe init_config.py
.\.venv\Scripts\python.exe -m uvicorn app.main:app_factory --factory --host 127.0.0.1 --port 8080 --workers 1
```

也可运行 `start.ps1`，首次运行会安装依赖并初始化配置。

- `http://127.0.0.1:8080/` 操作页面
- `http://127.0.0.1:8080/docs` API 文档
- `http://127.0.0.1:8080/health` 健康检查

首次使用，在操作页面展开「创建用户」，从根目录 `.env` 复制 `STORE_ADMIN_TOKEN`，填入管理员令牌及用户名称。服务会签发用户令牌，请自行保存。管理员令牌仅用于管理账号，请勿分发给普通用户。

连接用户后，点击 QQ 扫码登录。使用本人绑定无畏契约的手机 QQ 确认授权，服务保存凭证并查询商店。以后使用同一个用户令牌直接查询即可。

## 多用户与凭证

- 管理员创建独立服务用户，使用随机 ID 和访问令牌。用户令牌仅保存 SHA-256 摘要，可由管理员轮换。
- 每个用户独立生成 QQ 登录会话、二维码、QQ 凭证。二维码和查询接口都要求该用户的令牌。
- 仅保存查询所需 `userId` 与 `tid`，使用 Fernet 加密且绑定到服务用户 ID。QQ Cookie、扫码二维码和临时登录会话只保存在内存中。
- SQLite 数据库保存已绑定用户及凭证，服务重启后仍可直接查询。未完成的扫码会话需重新发起。
- QQ 凭证有效期由上游控制。目前非官方协议没有经过确认的刷新接口。上游明确报告凭证失效时，仅清除对应用户凭证并返回 `login_required`，客户端再扫码；临时网络错误保留原凭证。

## HTTP API

所有 `/api/v1/` 请求需要 `Authorization: Bearer <token>`。管理员接口使用 `.env` 中的管理员令牌，普通用户接口使用签发的用户令牌。

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| GET | `/health` | 公开 | 数据库连通性检查 |
| POST | `/api/v1/users` | 管理员 | 创建用户，JSON `{"label":"我的账号"}`，返回用户 ID 及令牌 |
| GET | `/api/v1/users` | 管理员 | 查看用户列表及绑定状态 |
| POST | `/api/v1/users/{user_id}/token` | 管理员 | 重新签发令牌，旧令牌失效、绑定保留 |
| GET | `/api/v1/me` | 用户 | 当前用户信息及 QQ 绑定状态 |
| POST | `/api/v1/qq/login` | 用户 | 发起或复用扫码会话；已有凭证时返回 `linked` |
| POST | `/api/v1/qq/login?rebind=true` | 用户 | 主动重新绑定，成功前保留原绑定 |
| GET | `/api/v1/qq/login` | 用户 | 轮询登录状态 |
| GET | `/api/v1/qq/login/{login_id}/qr` | 用户 | 获取该用户当前登录会话的 PNG 二维码 |
| GET | `/api/v1/shop/today` | 用户 | 查询本人今日商店 |
| DELETE | `/api/v1/qq/session` | 用户 | 解除 QQ 绑定并取消正在进行的扫码 |

扫码状态示例：

```json
{"login_id":"<会话 ID>","state":"waiting","message":"等待扫码","has_qr":true,"qq_linked":false}
```

每 1–2 秒轮询状态。`has_qr=true` 时携带令牌获取 PNG（浏览器可通过 fetch 读取 Blob）。`starting`、`waiting`、`scanned` 为进行中，`success` 为扫码完成，`linked` 为已有凭证，`expired` 和 `error` 可以重新发起。二维码约 150 秒有效，上游可能提前结束会话。默认同时最多 32 个登录流程，每个用户同时只允许一个。

商店返回结构示例（皮肤名为示例数据）：

```json
{"date":"2026-12-24","skins":[{"name":"示例皮肤"}]}
```

`date` 为查询时的中国标准时间日期。每次请求直接查询上游。

| HTTP 状态 | `detail.code` | 处理 |
| --- | --- | --- |
| 401 | `unauthorized` | 提供有效令牌 |
| 403 | `forbidden` | 使用管理员令牌 |
| 404 | `qr_unavailable` | 重新读取登录状态 |
| 409 | `login_required` | QQ 扫码 |
| 409 | `account_changed` | 重新查询 |
| 429 | `login_busy` / `login_cooldown` | 稍后重试 |
| 502 | `upstream_error` | 上游服务失败，稍后重试 |

`/docs` 提供交互式文档，`/openapi.json` 为机器可读接口规范。

## Docker 一键部署

GitHub Actions 在 `main` 推送后自动测试、构建并发布 Linux AMD64 / ARM64 镜像至 GHCR。默认镜像为 `ghcr.io/lantianz/lantz-vashop:latest`。

在安装 Docker 与 Docker Compose v2 的 Linux 服务器上执行：

```bash
git clone https://github.com/lantianz/lantz-vashop.git
cd lantz-vashop
bash deploy.sh
```

脚本自动拉取镜像、首次生成 `.env`、创建持久化数据库卷、启动容器并等待健康检查通过。无需在服务器安装 Python 或构建镜像。后续更新执行 `git pull` 和 `bash deploy.sh` 即可，现有 `.env` 和 `shop-data` 卷会保留。

也可以手动部署（需要先创建 `.env`）：

```bash
python3 init_config.py
docker compose pull
docker compose up -d --wait
```

如镜像仓库保持私有，先用具有 `read:packages` 权限的 GitHub 个人访问令牌执行 `docker login ghcr.io`。如需固定版本，将 `.env` 中 `VASHOP_IMAGE_TAG` 设置为发布版本标签（如 `v1.0.0`）或 GitHub Actions 生成的 `sha-` 标签，再运行部署脚本。

容器默认通过宿主机 `127.0.0.1:8080` 提供服务，数据库写入 `shop-data` 持久化卷。需公网使用时，配置 HTTPS 反向代理转发到此端口并按需限流。服务器需要能够访问 QQ 与掌上无畏契约的 HTTPS 接口。

- `VASHOP_IMAGE_TAG` 镜像标签，默认 `latest`。
- `VASHOP_PORT` 宿主机端口，默认 `8080`。
- `STORE_ENCRYPTION_KEY` Fernet 加密密钥，须与数据库一同安全备份。
- `STORE_ADMIN_TOKEN` 管理员令牌，随机生成且至少 32 个字符。
- `STORE_MAX_ACTIVE_LOGINS` 并发扫码上限，默认 32。
- `STORE_DB_PATH` SQLite 数据库路径，容器使用 `/app/data/store.db`。

如需自行构建，可运行 `docker build -t ghcr.io/lantianz/lantz-vashop:latest .`，再执行 `docker compose up -d --pull never`。

服务采用一个 Uvicorn worker 和多线程处理，扫码状态存在内存中，因此当前部署需保持单 worker、单容器副本。扩大规模时可将扫码会话和凭证数据库迁入共享存储。

请保管 `.env` 与数据库，勿将真实密钥、用户令牌或数据库上传仓库。更换或丢失密钥将使原凭证无法读取。

## 验证

```bash
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
```

测试使用模拟 QQ 会话检查用户隔离、凭证持久化、令牌轮换、凭证失效与取消登录的并发处理。实际 QQ 授权及皮肤查询需要本人扫码确认。

## 上游协议

QQ 扫码及商店接口源自 MIT 许可项目 [milinluo/valorant-shop-fetcher](https://github.com/milinluo/valorant-shop-fetcher) 的提交 `3b1c4b6`，保留其许可证。本项目调整为多用户持久化服务。上游属于非官方接口，腾讯接口变化、服务器出口 IP 和账号验证可能影响登录或查询。
