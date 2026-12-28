# ModelForge 发布中心

通过 JumpServer 登录腾讯云主机，在本目录部署。默认监听 TCP 290，先用安全组限制访问来源；管理密钥不要通过公网明文 HTTP 传输，建议配置 HTTPS 反向代理或使用受信隧道。

```sh
cp .env.example .env  # 首次部署，按实际访问地址修改 MODELFORGE_PUBLIC_URL
docker compose up -d --build
curl -fsS http://127.0.0.1:290/health
```

打开 `/admin`。若未设置 `MODELFORGE_ADMIN_KEY`，首次启动会把密钥写到 `./data/.admin_key`（0600），只在受信终端读取。管理 API 使用 `x-api-key` 或 `Authorization: Bearer <key>`。请保护并备份 `./data/modelforge.db` 和密钥；不要提交 `data/` 或 `.env`。

构建脚本登记镜像后默认进入 `unlisted`，单条测试命令可直接测试该镜像。审核后选择 `preview`（仅预览）、`release`（发布和预览）或 `ga`（全部通道）。撤回至 `unlisted` 立即从 Hub 目录隐藏，已缓存目录的客户端需刷新。

首次启动时用环境变量初始化上游和混合模式，此后在管理页修改。混合模式按组件叠加官方目录，关闭后仅展示自建镜像。上游目录和脚本缓存 300 秒；上游异常时优先用旧缓存。管理页公开地址优先于环境变量；两者均留空时根据请求推导。反向代理须覆盖客户端提交的 `X-Forwarded-Host` 和 `X-Forwarded-Proto`。

本地测试（Python 3.11，独立虚拟环境）：`python -m pip install -r requirements.txt pytest`，然后 `python -m pytest -q tests/test_hub.py`。测试使用临时数据库和模拟上游，不访问真实服务。
