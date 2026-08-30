# KidBookAI Global

English-first edition of KidBookAI. The interface defaults to English, with a Chinese switch in the top navigation. New storybooks follow the selected interface language and default to English. This edition runs on port `5001` and uses a separate, initially empty `code/data` directory.

## 本地质量检查（Mock）

后端无需真实支付、短信、微信、企业微信、语音或图片服务：

```powershell
cd D:\KidBookAI\KidBookAI-Global\code
.\scripts\check.ps1 test
.\scripts\check.ps1 lint
.\scripts\check.ps1 format
```

首次使用静态/格式检查时，用同一个 Python 安装开发依赖：`python -m pip install -r requirements-dev.txt`。
小程序目录执行 `npm.cmd run typecheck`；默认 `127.0.0.1:5001`，也可通过 Storage 的 `kidbook_api_base` 设置局域网联调地址。

儿童定制绘本生成服务。当前版本包含面向用户的网页端、微信小程序接口、企业微信「微信客服」适配、微信支付商户直连和支付宝电脑网站支付适配、用户/孩子/订单/VIP数据模型、异步生成队列、失败恢复和内部订单处理。

## 渠道与流程

服务有三个下单渠道，共用同一套订单、队列和生成流水线。

**网页端（`/`，公开访问）**

1. 用户注册/登录，填写孩子与故事信息，选择电子版或实物版及页数。
2. 提交后创建订单：微信支付返回二维码（Native）或跳转链接（H5），支付宝电脑网站支付返回签名跳转链接。
3. 微信支付回调 `/api/payments/wechat/notify` 或支付宝回调 `/api/payments/alipay/notify` 验签确认收款后自动入队生成。
4. 前端轮询 `/api/web/orders/<order_no>/payment-status` 感知支付结果并展示进度。

`MOCK_WECHAT_PAY=true` 或 `MOCK_ALIPAY_PAY=true` 时，对应渠道跳过真实支付直接生成，仅用于本地联调。

**微信小程序（`/api/miniapp/*`）**

下单后调用 `/api/miniapp/pay` 获取 JSAPI 调起参数，`wx.requestPayment` 完成支付，回调后自动入队。

**企业微信客服**

1. 微信客服通过智能问询收集孩子与故事信息。
2. 用户确认信息并选择页数。
3. 系统创建订单并发送微信支付链接。
4. 支付成功后，用户可修改文字信息，上传0至2张照片或跳过。
5. 后台任务进入队列，复用检查点完成剧本、分镜、图片和PDF。
6. 完成后优先通过微信客服发送PDF，失败时发送直接下载链接。

`INTERNAL_WEB_TOKEN` 用于保护内部联调和管理接口（如 mock 回调、管理端），首页与普通用户接口不需要它。

## 价格

实物版商品价格不含运费，购买实物版同时获得电子版。商品定价见 `backend/payment/pricing.py`；运费实时报价见 `backend/core/shipping.py`。

| 页数 | 电子版 | 实物版 |
|---|---:|---:|
| 12页 | ¥19.90 | ¥109.90 |
| 20页 | ¥29.90 | ¥159.90 |
| 30页 | ¥39.90 | ¥199.90 |
| 31至50页 | ¥39.90 + 每增1页 ¥1.00 | ¥199.90 + 每增1页 ¥4.00 |

支付后页数锁定。

实物订单会根据客户地址，在启用、配送范围覆盖的合作打印店中优先选择同城、同省或省份估算距离更近的店铺。原始运费统一为 ¥15，会员/SVIP 抽签优惠在此基础上计算，不依赖地图 API。订单会锁定商品金额、原始运费、会员优惠、实付运费和打印店快照。

上线前需要：

1. 访问 `/internal/admin`，至少添加并启用一家合作打印店。
2. 为每家打印店填写省份、城市、详细地址，以及同城、省内、跨省和偏远地区附加费规则；系统使用静态省级中心点估算省份距离。没有可用打印店或省份信息不完整时，系统会拒绝创建实物订单，避免错误收费。

## 本地启动

```powershell
cd D:\KidBookAI\KidBookAI-Global\code
Copy-Item .env.example .env
..\envs\KidBookAI\python.exe backend\app.py
```

本地联调使用：

Global 免费 Beta 仅用于限时免费电子版活动：设置 GLOBAL_FREE_BETA=true 后，订单仍锁定商品原价但实收为 0，且不会创建支付单。活动结束、恢复正常支付前必须设回 false。

```dotenv
MOCK_WECHAT_PAY=true
MOCK_WECOM=true
QUEUE_MODE=thread
PHOTO_MODERATION_MODE=mock
```

网页端直接访问 `http://localhost:5001/` 即可。内部管理与 mock 回调接口需要带 `INTERNAL_WEB_TOKEN`：

```text
http://localhost:5001/admin?token=<INTERNAL_WEB_TOKEN>
```

自动化测试：

```powershell
..\envs\KidBookAI\python.exe -m unittest tests.test_platform_flow -v
```

## 生产部署

生产环境采用 PostgreSQL、Redis 和独立 RQ Worker。配置和命令见项目根目录的 [DEPLOYMENT.md](../DEPLOYMENT.md)。

真实上线前必须完成：

- 域名备案、HTTPS和反向代理。
- 微信支付商户证书、平台证书、APIv3密钥和回调地址。
- 支付宝 APPID、商户 PID、应用私钥、支付宝公钥和 HTTPS 回调地址。
- 企业微信微信客服的 CorpID、Secret、OpenKfID、Token 和 EncodingAESKey。
- 真实儿童照片内容审核服务。
- 修改管理员密码、Flask密钥和内测访问令牌。

## 重要目录

```text
code/
  backend/
    app.py                       Flask入口与内测兼容接口
    worker.py                    Redis/RQ后台Worker入口
    config.py                    环境变量配置
    book/                        绘本生成主流程、Agent、PDF排版和业务服务
    chat/                        智能填表对话
    api/                         小程序、生产订单和微信回调接口
    core/                        数据库、队列、通知和内容审核
    payment/                     支付适配与定价
    explain/                     绘本讲解与TTS
    feedback/                    企业微信客服
    user/                        用户权益与会员
  frontend/
    templates/                   内测、支付确认和内部管理页面
    static/                      网页样式
    fonts/                       PDF和图片文字字体
  tests/                         自动化测试
```

运行数据默认保存在 `data/`，本地新版数据库为 `data/kidbookai_v2.sqlite3`。
