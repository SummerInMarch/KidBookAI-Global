# KidBookAI 部署与联调

## 本地无 Docker 联调

`code/.env` 中保留 `MOCK_WECHAT_PAY=true`、`MOCK_ALIPAY_PAY=true`、`MOCK_WECOM=true`、`QUEUE_MODE=thread`。
没有设置 `DATABASE_URL` 时会自动使用 `data/kidbookai.sqlite3`。

```powershell
cd D:\KidBookAI\KidBookAI-Global\code
python backend\app.py
```

内测网页：`http://localhost:5001/?token=<INTERNAL_WEB_TOKEN>`

模拟微信客服消息：

```powershell
Invoke-RestMethod -Method Post `
  -Uri "http://localhost:5001/api/wecom/mock/message" `
  -Headers @{"X-Internal-Token"="<INTERNAL_WEB_TOKEN>"} `
  -ContentType "application/json" `
  -Body '{"external_user_id":"test-user","content":"你好"}'
```

## Docker Compose

模板默认使用 5001 端口。GLOBAL_FREE_BETA=true 仅用于限时免费电子版活动：不会创建支付单，订单实收为 0；活动结束、恢复正常支付前必须改回 false。

1. 将 `code/.env.example` 复制为 `code/.env`，替换所有必要的 `*`。
2. 在项目根目录设置 `POSTGRES_PASSWORD`。
3. 执行 `docker compose up --build -d`。
4. 查看 `docker compose logs -f web worker`。

## 上线后的运行检查

- `GET /health` 会检查数据库，并在 `QUEUE_MODE=rq` 时检查 Redis；返回 503 表示实例不应接收流量。
- 使用 HTTP Basic Auth 访问 `GET /api/admin/operations` 可查看依赖健康、低基数请求指标、开放告警与最近隐私清理记录。
- 使用同一管理员认证 `POST /api/admin/privacy-cleanup` 可以在定时任务之外手动执行一次留存清理。
- 生产反向代理必须设置 `TRUSTED_PROXY_COUNT=1`（或实际代理层数），否则客户端 IP 不会从转发头读取。

## 切换真实接口前

- 域名完成备案并启用 HTTPS。
- 微信支付配置商户号、AppID、证书序列号、商户私钥、平台证书和32字节APIv3密钥。
- 支付宝配置 APPID、商户 PID、应用私钥、支付宝公钥，以及公网 HTTPS 异步通知和同步返回地址。Docker 内的密钥路径使用 `/app/secrets/...`。
- 企业微信配置微信客服的 CorpID、Secret、OpenKfID、Token 和 EncodingAESKey。
- 将 `MOCK_WECHAT_PAY`、`MOCK_ALIPAY_PAY`、`MOCK_WECOM` 改为 `false`；支付宝材料验证完成后再设置 `ALIPAY_ENABLED=true`。
- 将 `PHOTO_MODERATION_MODE` 改为 `strict` 并接入真实儿童照片内容审核服务。
- 修改 `ADMIN_PASSWORD`、`FLASK_SECRET_KEY`、`INTERNAL_WEB_TOKEN`，禁止使用示例值。

管理员入口：`/internal/admin`，使用 HTTP Basic Auth。
