# config.py
# ============================================
# 配置文件 - 密钥从环境变量或 .env 文件读取
# ============================================

import os
import sys

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    from dotenv import load_dotenv
    _code_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    load_dotenv(os.path.join(_code_dir, ".env"))
    # 支付私钥与生产支付配置独立放在被 Git 忽略、Docker 只读挂载的 secrets 目录。
    # 本地目录结构是 <repo>/secrets，容器内则是 /app/secrets。
    for _secret_env in (
        os.path.join(_code_dir, "secrets", "alipay.env"),
        os.path.join(os.path.dirname(_code_dir), "secrets", "alipay.env"),
    ):
        if os.path.isfile(_secret_env):
            load_dotenv(_secret_env)
except ImportError:
    pass

# ================================
# 微信公众号配置
# ================================
WECHAT_APP_ID = os.environ.get("WECHAT_APP_ID", "")
WECHAT_APP_SECRET = os.environ.get("WECHAT_APP_SECRET", "")
WECHAT_TOKEN = os.environ.get("WECHAT_TOKEN", "")
WECHAT_AES_KEY = os.environ.get("WECHAT_AES_KEY", "")

# 网页端公众号 OAuth / JSAPI 配置。与小程序的 AppID、AppSecret 分开，避免混用。
WECHAT_WEB_APP_ID = os.environ.get("WECHAT_WEB_APP_ID", "").strip()
WECHAT_WEB_APP_SECRET = os.environ.get("WECHAT_WEB_APP_SECRET", "").strip()
WECHAT_WEB_JSAPI_ENABLED = os.environ.get("WECHAT_WEB_JSAPI_ENABLED", "false").lower() in {
    "1", "true", "yes", "on"
}
WECHAT_WEB_OAUTH_DOMAINS = tuple(
    domain.strip().lower().rstrip(".")
    for domain in os.environ.get("WECHAT_WEB_OAUTH_DOMAINS", "").split(",")
    if domain.strip()
)
WECHAT_WEB_OAUTH_CALLBACK_DOMAIN = os.environ.get(
    "WECHAT_WEB_OAUTH_CALLBACK_DOMAIN", "samoyeai.com"
).strip().lower().rstrip(".")
SESSION_COOKIE_DOMAIN = os.environ.get("SESSION_COOKIE_DOMAIN", "").strip().lower()

# ================================
# DeepSeek API 配置（剧本生成 + 分镜拆解）
# ================================
DEEPSEEK_API_KEY_0 = os.environ.get("DEEPSEEK_API_KEY_0", "")
DEEPSEEK_API_KEY_1 = os.environ.get("DEEPSEEK_API_KEY_1", "")
DEEPSEEK_API_KEY_2 = os.environ.get("DEEPSEEK_API_KEY_2", "")
DEEPSEEK_API_KEY_3 = os.environ.get("DEEPSEEK_API_KEY_3", "")
DEEPSEEK_API_KEY_4 = os.environ.get("DEEPSEEK_API_KEY_4", "")

DEEPSEEK_API_KEYS = [
    DEEPSEEK_API_KEY_0,
    DEEPSEEK_API_KEY_1,
    DEEPSEEK_API_KEY_2,
    DEEPSEEK_API_KEY_3,
    DEEPSEEK_API_KEY_4,
]

DEEPSEEK_API_KEY = DEEPSEEK_API_KEY_0
DEEPSEEK_API_BASE = os.environ.get("DEEPSEEK_API_BASE", "https://api.deepseek.com/v1")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-v4-flash")

# ================================
# 火山方舟 Doubao-Seedream API 配置（图像生成）
# ================================
ARK_API_KEY_0 = os.environ.get("ARK_API_KEY_0", "")
ARK_API_KEY_1 = os.environ.get("ARK_API_KEY_1", "")
ARK_API_KEY_2 = os.environ.get("ARK_API_KEY_2", "")
ARK_API_KEY_3 = os.environ.get("ARK_API_KEY_3", "")
ARK_API_KEY_4 = os.environ.get("ARK_API_KEY_4", "")
ARK_API_KEY_5 = os.environ.get("ARK_API_KEY_5", "")
ARK_API_KEY_6 = os.environ.get("ARK_API_KEY_6", "")
ARK_API_KEY_7 = os.environ.get("ARK_API_KEY_7", "")
ARK_API_KEY_8 = os.environ.get("ARK_API_KEY_8", "")
ARK_API_KEY_9 = os.environ.get("ARK_API_KEY_9", "")
ARK_API_KEY_10 = os.environ.get("ARK_API_KEY_10", "")
ARK_API_KEY_11 = os.environ.get("ARK_API_KEY_11", "")

ARK_API_KEYS = [
    ARK_API_KEY_0, ARK_API_KEY_1, ARK_API_KEY_2, ARK_API_KEY_3, ARK_API_KEY_4,
    ARK_API_KEY_5, ARK_API_KEY_6, ARK_API_KEY_7, ARK_API_KEY_8, ARK_API_KEY_9,
    ARK_API_KEY_10, ARK_API_KEY_11
]

ARK_API_BASE = os.environ.get("ARK_API_BASE", "https://ark.cn-beijing.volces.com/api/v3/images/generations")
ARK_MODEL = os.environ.get("ARK_MODEL", "doubao-seedream-5-0-pro-260628")

# ARK 普通账号最多允许 10 个并发请求；保留环境变量用于降低并发，禁止超过上限。
MAX_PARALLEL = min(10, max(1, int(os.environ.get("MAX_PARALLEL", 10))))

# ================================
# 项目路径配置
# ================================
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(BACKEND_DIR)
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
CODE_DIR = BACKEND_DIR
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
ERROR_LOG_FILE = os.path.join(DATA_DIR, "error_log.txt")
OUTPUT_DIR = os.path.join(DATA_DIR, "output", "books")
TEMP_DIR = os.path.join(DATA_DIR, "temp", "images")
FONT_PATH = os.path.join(FRONTEND_DIR, "fonts", "simhei.ttf")
SERVER_HOST = "0.0.0.0"
# The global edition uses its own port so it can run alongside the China site.
SERVER_PORT = int(os.environ.get("SERVER_PORT", "5001"))

# ================================
# Flask 配置
# ================================
SECRET_KEY = os.environ.get("FLASK_SECRET_KEY", "kidbookai-secret-key-2025")
DATABASE_PATH = os.environ.get("DATABASE_PATH", os.path.join(DATA_DIR, "kidbookai_v2.sqlite3"))
# Database deployment modes:
# - local: PostgreSQL service in this Docker Compose stack (for example, the
#   temporary Volcengine deployment).
# - remote: an externally managed PostgreSQL instance (the original private
#   network deployment).
# - legacy: preserve DATABASE_URL-only deployments during the transition.
DATABASE_MODE = os.environ.get("DATABASE_MODE", "legacy").strip().lower()
LOCAL_DATABASE_URL = os.environ.get(
    "DATABASE_URL_LOCAL",
    "postgresql+psycopg://kidbook:change-me@postgres:5432/kidbook",
)
REMOTE_DATABASE_URL = os.environ.get("DATABASE_URL_REMOTE", "").strip()
LEGACY_DATABASE_URL = os.environ.get(
    "DATABASE_URL", f"sqlite:///{DATABASE_PATH.replace(os.sep, '/')}"
)

if DATABASE_MODE == "local":
    DATABASE_URL = LOCAL_DATABASE_URL
elif DATABASE_MODE == "remote":
    if not REMOTE_DATABASE_URL:
        raise RuntimeError("DATABASE_MODE=remote 时必须配置 DATABASE_URL_REMOTE")
    DATABASE_URL = REMOTE_DATABASE_URL
elif DATABASE_MODE == "legacy":
    DATABASE_URL = LEGACY_DATABASE_URL
else:
    raise RuntimeError("DATABASE_MODE 仅支持 local、remote 或 legacy")
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
INTERNAL_WEB_TOKEN = os.environ.get("INTERNAL_WEB_TOKEN", "kidbookai-internal")
# Comma-separated login accounts reserved for internal testing. Their records
# stay available for troubleshooting, but are excluded from real operations
# and revenue metrics.
INTERNAL_TEST_ACCOUNTS = tuple(
    item.strip() for item in os.environ.get("INTERNAL_TEST_ACCOUNTS", "520").split(",") if item.strip()
)
ENABLE_TEST_GENERATION = os.environ.get("ENABLE_TEST_GENERATION", "true").lower() in {"1", "true", "yes", "on"}
# 海外内测期间，电子绘本免费生成；PayPal 上线后应关闭。
GLOBAL_FREE_BETA = os.environ.get('GLOBAL_FREE_BETA', 'false').lower() in {'1', 'true', 'yes', 'on'}
MOCK_WECHAT_PAY = os.environ.get("MOCK_WECHAT_PAY", "true").lower() in {"1", "true", "yes", "on"}
# 支付渠道开关与 MOCK_* 独立：关闭后不展示入口，也拒绝创建新订单。
WECHAT_PAY_ENABLED = os.environ.get("WECHAT_PAY_ENABLED", "true").lower() in {"1", "true", "yes", "on"}
MOCK_ALIPAY_PAY = os.environ.get("MOCK_ALIPAY_PAY", "true").lower() in {"1", "true", "yes", "on"}
MOCK_WECOM = os.environ.get("MOCK_WECOM", "true").lower() in {"1", "true", "yes", "on"}
MINIAPP_MOCK_LOGIN = os.environ.get("MINIAPP_MOCK_LOGIN", "true").lower() in {"1", "true", "yes", "on"}
MOCK_SMS = os.environ.get("MOCK_SMS", "true").lower() in {"1", "true", "yes", "on"}
MOCK_IMAGE_GENERATION = os.environ.get("MOCK_IMAGE_GENERATION", "true").lower() in {"1", "true", "yes", "on"}
WORKER_CONCURRENCY = max(1, int(os.environ.get("WORKER_CONCURRENCY", "2")))
AVERAGE_BOOK_SECONDS = max(60, int(os.environ.get("AVERAGE_BOOK_SECONDS", "300")))
STATUS_REMINDER_SECONDS = max(60, int(os.environ.get("STATUS_REMINDER_SECONDS", "180")))
TASK_RECOVERY_INTERVAL_SECONDS = max(60, int(os.environ.get("TASK_RECOVERY_INTERVAL_SECONDS", "1200")))
TASK_RECOVERY_STALE_SECONDS = max(60, int(os.environ.get("TASK_RECOVERY_STALE_SECONDS", "1200")))
TASK_LEASE_HEARTBEAT_SECONDS = max(10, int(os.environ.get("TASK_LEASE_HEARTBEAT_SECONDS", "60")))
ENABLE_TASK_RECOVERY = os.environ.get("ENABLE_TASK_RECOVERY", "true").lower() in {"1", "true", "yes", "on"}
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:5001").rstrip("/")
# 绘本阅读器媒体流量上限。活跃会员按 SVIP/VIP/普通 6/3/1 动态分配；
# 某等级无人使用时，其余等级按自身权重重新分配。
READER_MEDIA_BANDWIDTH_BYTES_PER_SECOND = max(
    1024 * 1024,
    int(os.environ.get("READER_MEDIA_BANDWIDTH_BYTES_PER_SECOND", str(100 * 1024 * 1024))),
)
DOWNLOAD_TOKEN_TTL_SECONDS = max(300, int(os.environ.get("DOWNLOAD_TOKEN_TTL_SECONDS", "604800")))

# 对外法律文档。运营主体与隐私联系渠道应与网站实际公示信息保持一致。
LEGAL_ENTITY_NAME = os.environ.get("LEGAL_ENTITY_NAME", "杭州萨摩智能科技有限公司")
LEGAL_ENTITY_ADDRESS = os.environ.get(
    "LEGAL_ENTITY_ADDRESS", "浙江省杭州市西湖区古荡街道西溪路525号C楼5731室"
)
BRAND_NAME = os.environ.get("BRAND_NAME", "TrueMiwa").strip() or "TrueMiwa"
PRIVACY_CONTACT_EMAIL = os.environ.get("PRIVACY_CONTACT_EMAIL", "rui@truemiwa.xyz")
LEGAL_POLICY_VERSION = os.environ.get("LEGAL_POLICY_VERSION", "2026-09-07")

# 腾讯云短信：未配置时手机号绑定与短信登录保持关闭，避免未验证手机号进入账号体系。
TENCENT_SMS_SECRET_ID = os.environ.get("TENCENT_SMS_SECRET_ID", "")
TENCENT_SMS_SECRET_KEY = os.environ.get("TENCENT_SMS_SECRET_KEY", "")
TENCENT_SMS_SDK_APP_ID = os.environ.get("TENCENT_SMS_SDK_APP_ID", "")
TENCENT_SMS_SIGN_NAME = os.environ.get("TENCENT_SMS_SIGN_NAME", "")
TENCENT_SMS_TEMPLATE_ID = os.environ.get("TENCENT_SMS_TEMPLATE_ID", "")
TENCENT_SMS_REGION = os.environ.get("TENCENT_SMS_REGION", "ap-guangzhou")
SMS_CODE_TTL_SECONDS = max(60, int(os.environ.get("SMS_CODE_TTL_SECONDS", "1800")))
SMS_RESEND_INTERVAL_SECONDS = max(1, int(os.environ.get("SMS_RESEND_INTERVAL_SECONDS", "30")))
SMS_DAILY_SEND_LIMIT = max(1, int(os.environ.get("SMS_DAILY_SEND_LIMIT", "3")))

# 内部管理端
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "change-me")
ADMIN_ALERT_WEBHOOK_URL = os.environ.get("ADMIN_ALERT_WEBHOOK_URL", "")
WECOM_ORDER_WEBHOOK_URL = os.environ.get("WECOM_ORDER_WEBHOOK_URL", "")
# 订单/生成异常与用户意见分别使用独立机器人，避免运营消息混在一起。
WECOM_FAILURE_WEBHOOK_URL = os.environ.get("WECOM_FAILURE_WEBHOOK_URL", "")
WECOM_FEEDBACK_WEBHOOK_URL = os.environ.get("WECOM_FEEDBACK_WEBHOOK_URL", "")
# 槽位采购、库存与履约待办使用独立运营机器人，避免打扰客服和故障群。
WECOM_OPERATIONS_WEBHOOK_URL = os.environ.get("WECOM_OPERATIONS_WEBHOOK_URL", "")
# 数据库、Redis、队列等后台依赖的健康告警使用独立机器人。
WECOM_SERVICE_HEALTH_WEBHOOK_URL = os.environ.get("WECOM_SERVICE_HEALTH_WEBHOOK_URL", "")

# 微信支付商户直连模式。未申请到的参数先保留为 *，真实模式启动时会严格校验。
WECHAT_PAY_MCH_ID = os.environ.get("WECHAT_PAY_MCH_ID", "*")
WECHAT_PAY_APP_ID = os.environ.get("WECHAT_PAY_APP_ID", "*")
WECHAT_PAY_SERIAL_NO = os.environ.get("WECHAT_PAY_SERIAL_NO", "*")
WECHAT_PAY_PRIVATE_KEY_PATH = os.environ.get("WECHAT_PAY_PRIVATE_KEY_PATH", "*")
WECHAT_PAY_PLATFORM_CERT_PATH = os.environ.get("WECHAT_PAY_PLATFORM_CERT_PATH", "*")
# 新商户默认使用微信支付公钥验签；路径应使用容器内路径（例如 /app/secrets/...）。
WECHAT_PAY_PUBLIC_KEY_PATH = os.environ.get("WECHAT_PAY_PUBLIC_KEY_PATH", "*")
WECHAT_PAY_PUBLIC_KEY_ID = os.environ.get("WECHAT_PAY_PUBLIC_KEY_ID", "*")
WECHAT_PAY_API_V3_KEY = os.environ.get("WECHAT_PAY_API_V3_KEY", "*")
WECHAT_PAY_NOTIFY_URL = os.environ.get(
    "WECHAT_PAY_NOTIFY_URL",
    f"{PUBLIC_BASE_URL}/api/payments/wechat/notify",
)

# 小程序 JSAPI 支付的 appid 必须与下单时 openid 所属的应用一致。
# 未单独配置时回落到 WECHAT_PAY_APP_ID（同主体已绑定的场景）。
WECHAT_PAY_MINIAPP_APP_ID = (
    os.environ.get("WECHAT_PAY_MINIAPP_APP_ID", "").strip() or WECHAT_PAY_APP_ID
)

# 网页端支付方式：native = 扫码支付（返回二维码链接，PC/移动浏览器通用）
#                h5     = H5 支付（仅限微信外的移动端浏览器，需在商户平台开通并配置授权域名）
WECHAT_PAY_WEB_METHOD = os.environ.get("WECHAT_PAY_WEB_METHOD", "native").strip().lower()

# 支付回调时间戳容差（秒）。微信要求拒绝超过 5 分钟的回调以防重放。
WECHAT_PAY_CALLBACK_TOLERANCE_SECONDS = max(
    30, int(os.environ.get("WECHAT_PAY_CALLBACK_TOLERANCE_SECONDS", "300"))
)

# 支付完成后的跳转落地页（H5 支付 redirect_url 用）。留空则回落到站点首页。
WECHAT_PAY_RETURN_URL = os.environ.get(
    "WECHAT_PAY_RETURN_URL", f"{PUBLIC_BASE_URL}/?pay=done"
)

# 支付宝电脑网站支付（开放平台公钥模式 / RSA2）。
# 应用私钥只允许通过仓库外或已被 gitignore 忽略的文件加载，禁止直接写入环境变量。
ALIPAY_ENABLED = os.environ.get("ALIPAY_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
ALIPAY_APP_ID = os.environ.get("ALIPAY_APP_ID", "").strip()
ALIPAY_SELLER_ID = os.environ.get("ALIPAY_SELLER_ID", "").strip()
ALIPAY_APP_PRIVATE_KEY_PATH = os.environ.get("ALIPAY_APP_PRIVATE_KEY_PATH", "").strip()
ALIPAY_PUBLIC_KEY_PATH = os.environ.get("ALIPAY_PUBLIC_KEY_PATH", "").strip()
# 支付宝公钥不是秘密；既支持文件，也支持在环境变量中配置纯 Base64 公钥正文。
ALIPAY_PUBLIC_KEY = os.environ.get("ALIPAY_PUBLIC_KEY", "").strip()
ALIPAY_GATEWAY_URL = os.environ.get(
    "ALIPAY_GATEWAY_URL", "https://openapi.alipay.com/gateway.do"
).strip()
ALIPAY_NOTIFY_URL = os.environ.get(
    "ALIPAY_NOTIFY_URL", f"{PUBLIC_BASE_URL}/api/payments/alipay/notify"
).strip()
ALIPAY_RETURN_URL = os.environ.get(
    "ALIPAY_RETURN_URL", f"{PUBLIC_BASE_URL}/api/payments/alipay/return"
).strip()
# PayPal Checkout（海外网页仅以 USD 收款）。所有凭据均从环境变量读取，禁止提交。
PAYPAL_ENABLED = os.environ.get("PAYPAL_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
PAYPAL_MODE = os.environ.get("PAYPAL_MODE", "sandbox").strip().lower()
PAYPAL_CLIENT_ID = os.environ.get("PAYPAL_CLIENT_ID", "").strip()
PAYPAL_CLIENT_SECRET = os.environ.get("PAYPAL_CLIENT_SECRET", "").strip()
PAYPAL_WEBHOOK_ID = os.environ.get("PAYPAL_WEBHOOK_ID", "").strip()
PAYPAL_API_BASE = os.environ.get(
    "PAYPAL_API_BASE",
    "https://api-m.paypal.com" if PAYPAL_MODE == "live" else "https://api-m.sandbox.paypal.com",
).rstrip("/")
PAYPAL_RETURN_URL = os.environ.get(
    "PAYPAL_RETURN_URL", f"{PUBLIC_BASE_URL}/api/payments/paypal/return"
).strip()
PAYPAL_CANCEL_URL = os.environ.get(
    "PAYPAL_CANCEL_URL", f"{PUBLIC_BASE_URL}/api/payments/paypal/cancel"
).strip()

# 企业微信「微信客服」配置
WECOM_CORP_ID = os.environ.get("WECOM_CORP_ID", "*")
WECOM_SECRET = os.environ.get("WECOM_SECRET", "*")
WECOM_KF_ID = os.environ.get("WECOM_KF_ID", "*")
WECOM_TOKEN = os.environ.get("WECOM_TOKEN", "*")
WECOM_ENCODING_AES_KEY = os.environ.get("WECOM_ENCODING_AES_KEY", "*")
WECOM_CALLBACK_URL = os.environ.get("WECOM_CALLBACK_URL", f"{PUBLIC_BASE_URL}/api/wecom/callback")

# 网页端「联系客服」按钮的跳转地址（企业微信客服链接 / 公众号二维码页等）。
# 留空时前端不渲染该按钮，避免出现点了没反应的死链。
CUSTOMER_SERVICE_URL = os.environ.get("CUSTOMER_SERVICE_URL", "").strip()
QUEUE_MODE = os.environ.get("QUEUE_MODE", "thread" if MOCK_WECOM else "rq").lower()

# 照片审核：生产默认严格拒绝审核服务不可用的上传；内测可显式旁路。
PHOTO_MODERATION_MODE = os.environ.get("PHOTO_MODERATION_MODE", "mock" if MOCK_WECOM else "strict")
PHOTO_MODERATION_ENDPOINT = os.environ.get("PHOTO_MODERATION_ENDPOINT", "")
PHOTO_MODERATION_API_KEY = os.environ.get("PHOTO_MODERATION_API_KEY", "")

# 腾讯云图片内容安全（IMS）。SecretKey 只放在 code/.env，不要提交到 Git。
TENCENT_IMS_SECRET_ID = os.environ.get("TENCENT_IMS_SECRET_ID", "").strip()
TENCENT_IMS_SECRET_KEY = os.environ.get("TENCENT_IMS_SECRET_KEY", "").strip()
TENCENT_IMS_REGION = os.environ.get("TENCENT_IMS_REGION", "ap-guangzhou").strip()
TENCENT_IMS_BIZ_TYPE = os.environ.get("TENCENT_IMS_BIZ_TYPE", "huiya_tupianshenhe").strip()

# ================================
# TTS 语音合成 / 声音复刻（豆包语音合成 2.0，seed-tts）
# ================================
# 2.0 走 WebSocket 二进制流式协议，鉴权只需一个 API Key（放在 X-Api-Key 请求头），
# 不再有老版的 appid + access_token + cluster 三件套。
# MOCK_TTS=true 时仅供内部生成占位音频；网页端会提示“语音功能即将开放”。
MOCK_TTS = os.environ.get("MOCK_TTS", "true").lower() in {"1", "true", "yes", "on"}
TTS_PROVIDER = os.environ.get("TTS_PROVIDER", "volcano").strip().lower()

# 语音控制台 → API Key 管理 里创建的密钥
VOLCANO_TTS_API_KEY = os.environ.get("VOLCANO_TTS_API_KEY", "")
VOLCANO_TTS_WS_URL = os.environ.get(
    "VOLCANO_TTS_WS_URL", "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
)
# X-Api-Resource-Id：通用音色与复刻音色走同一接口，只是模型不同。
# 是否复刻音色按「是否在官方音色目录内」判定（见 explain/voices.py），
# 不用前缀匹配——后付费自定义音色的 ID 由我们自己命名，没有统一前缀。
VOLCANO_TTS_RESOURCE_ID = os.environ.get("VOLCANO_TTS_RESOURCE_ID", "seed-tts-2.0")
VOLCANO_TTS_CLONE_RESOURCE_ID = os.environ.get("VOLCANO_TTS_CLONE_RESOURCE_ID", "seed-icl-2.0")

# 默认音色。控制台「音色库」里挑，绘本讲解建议选温柔/童声类音色
VOLCANO_TTS_SPEAKER = os.environ.get("VOLCANO_TTS_SPEAKER", "")
VOLCANO_TTS_AUDIO_FORMAT = os.environ.get("VOLCANO_TTS_AUDIO_FORMAT", "mp3")
VOLCANO_TTS_SAMPLE_RATE = int(os.environ.get("VOLCANO_TTS_SAMPLE_RATE", "24000"))
# 语速，[-50,100]，0 为原速。给低龄儿童讲故事可适当放慢
VOLCANO_TTS_SPEECH_RATE = int(os.environ.get("VOLCANO_TTS_SPEECH_RATE", "-10"))
# 显式指定语种，zh-cn 为中文为主并支持中英混读
VOLCANO_TTS_EXPLICIT_LANGUAGE = os.environ.get("VOLCANO_TTS_EXPLICIT_LANGUAGE", "zh-cn")
# AIGC 生成标识。国内生成式AI内容标识要求，面向儿童的产品建议保持开启
VOLCANO_TTS_AIGC_WATERMARK = os.environ.get("VOLCANO_TTS_AIGC_WATERMARK", "true").lower() in {
    "1", "true", "yes", "on"
}
# 语音指令（仅通用音色支持，复刻音色会被忽略）。用于统一讲解语气
VOLCANO_TTS_CONTEXT_PROMPT = os.environ.get(
    "VOLCANO_TTS_CONTEXT_PROMPT", "请用温柔亲切的语气，像妈妈给小朋友讲睡前故事一样朗读。"
)
# 讲解文字和语音的共同字数上限，用于控制模型和语音合成成本。
EXPLAIN_MAX_CHARS = max(20, min(500, int(os.environ.get("EXPLAIN_MAX_CHARS", "150"))))
TTS_REQUEST_TIMEOUT_SECONDS = max(5, int(os.environ.get("TTS_REQUEST_TIMEOUT_SECONDS", "30")))

# ---- 声音复刻 ----
VOLCANO_CLONE_API_URL = os.environ.get(
    "VOLCANO_CLONE_API_URL", "https://openspeech.bytedance.com/api/v3/tts/voice_clone"
)
# prepaid  = 预先购买的音色槽位（默认）。含 15 次训练机会，可反复重录打磨；
#            配合批量采购能吃到阶梯价。
# postpaid = 后付费自定义音色。首次合成才扣费，但**一旦合成就无法再训练**，
#            家长录得不满意也没法重来，不适合本产品。
VOLCANO_CLONE_MODE = os.environ.get("VOLCANO_CLONE_MODE", "prepaid").strip().lower()
# prepaid 模式下可用的音色槽位，逗号分隔
VOLCANO_CLONE_SPEAKER_IDS = [
    s.strip() for s in os.environ.get("VOLCANO_CLONE_SPEAKER_IDS", "").split(",") if s.strip()
]
# 自定义音色 ID 前缀。必须以英文字母开头，且不能命中官方保留前缀
VOLCANO_CLONE_ID_PREFIX = os.environ.get("VOLCANO_CLONE_ID_PREFIX", "KidBookAI")
# 录音文本会与用户上传的语音比对，宜使用约 20~30 秒的自然朗读内容。
VOICE_CLONE_RECORDING_TEXT = os.environ.get(
    "VOICE_CLONE_RECORDING_TEXT",
    "宝贝，今天我们一起读一个温暖的小故事。窗外的风轻轻吹过树叶，小兔子抱着最喜欢的书，慢慢走到妈妈身边。它说，妈妈，晚安，明天我们还要一起发现新的快乐。",
)
# 试听文本，4~300 字；保持简短，便于用户快速确认复刻效果。
VOLCANO_CLONE_DEMO_TEXT = os.environ.get(
    "VOLCANO_CLONE_DEMO_TEXT", "宝贝，今天我们一起来读一个新故事，好不好呀？"
)
# 家长在家录音噪声通常偏大，默认开降噪
VOLCANO_CLONE_DENOISE = os.environ.get("VOLCANO_CLONE_DENOISE", "true").lower() in {
    "1", "true", "yes", "on"
}
CLONE_MAX_AUDIO_BYTES = max(
    100 * 1024, int(os.environ.get("CLONE_MAX_AUDIO_BYTES", str(10 * 1024 * 1024)))
)

# ---- 复刻排队与批量采购 ----
# 音色槽位按单次下单量阶梯计价，攒批采购能显著降本，所以复刻不即时执行。
# 但排队有硬上限。CLONE_MAX_WAIT_HOURS 优先，旧的按天配置仅作兼容。
CLONE_MAX_WAIT_DAYS = max(1, int(os.environ.get("CLONE_MAX_WAIT_DAYS", "3")))
CLONE_MAX_WAIT_HOURS = max(
    1, int(os.environ.get("CLONE_MAX_WAIT_HOURS", str(CLONE_MAX_WAIT_DAYS * 24)))
)
# 最早一条申请距到期还剩多少小时就必须强制下单（采购+训练本身也要时间）
CLONE_BATCH_DEADLINE_HOURS = max(1, int(os.environ.get("CLONE_BATCH_DEADLINE_HOURS", "12")))
# 攒够多少人就提前触发采购，不必等到临期
CLONE_BATCH_MIN_QUANTITY = max(1, int(os.environ.get("CLONE_BATCH_MIN_QUANTITY", "51")))
VOICE_CLONE_MONITOR_ENABLED = os.environ.get("VOICE_CLONE_MONITOR_ENABLED", "true").lower() in {"1", "true", "yes", "on"}
VOICE_CLONE_MONITOR_INTERVAL_SECONDS = max(300, int(os.environ.get("VOICE_CLONE_MONITOR_INTERVAL_SECONDS", "3600")))
# 复刻功能总开关。前期不开放，等用户量起来再打开
ENABLE_VOICE_CLONE = os.environ.get("ENABLE_VOICE_CLONE", "false").lower() in {
    "1", "true", "yes", "on"
}

# ================================
# ASR 语音识别（按住说话提问）
# ================================
# 需在火山语音控制台额外开通「流式语音识别」，与 TTS 共用同一个 API Key。
# 未开通前保持 MOCK_ASR=true，网页端会提示“语音功能即将开放”，不会返回伪造的识别文本。
MOCK_ASR = os.environ.get("MOCK_ASR", "true").lower() in {"1", "true", "yes", "on"}
VOLCANO_ASR_RESOURCE_ID = os.environ.get("VOLCANO_ASR_RESOURCE_ID", "")
VOLCANO_ASR_WS_URL = os.environ.get("VOLCANO_ASR_WS_URL", "")
# 单次录音上限，防止超长音频烧额度
ASR_MAX_AUDIO_SECONDS = max(3, int(os.environ.get("ASR_MAX_AUDIO_SECONDS", "30")))
ASR_MAX_AUDIO_BYTES = max(64 * 1024, int(os.environ.get("ASR_MAX_AUDIO_BYTES", str(4 * 1024 * 1024))))

# 允许的上传文件类型和大小
# HEIC 是 iPhone 相册中常见的儿童照片格式。上传端仍会执行真实图片
# 校验和内容审核，后缀本身不被视为可信。
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "bmp", "webp", "heic", "heif"}

# 小程序订阅消息。留空时小程序会静默降级：订单状态仍可在订单中心查看，
# 下单/支付/生成不会因此失败。模板字段由微信公众平台实际模板配置后填写。
MINIAPP_SUBSCRIBE_PAYMENT_TEMPLATE_ID = os.environ.get("MINIAPP_SUBSCRIBE_PAYMENT_TEMPLATE_ID", "").strip()
MINIAPP_SUBSCRIBE_BOOK_READY_TEMPLATE_ID = os.environ.get("MINIAPP_SUBSCRIBE_BOOK_READY_TEMPLATE_ID", "").strip()
MINIAPP_SUBSCRIBE_LOGISTICS_TEMPLATE_ID = os.environ.get("MINIAPP_SUBSCRIBE_LOGISTICS_TEMPLATE_ID", "").strip()
MAX_CONTENT_LENGTH = 20 * 1024 * 1024  # 20MB

# 上传图片保存目录
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

# ================================
# 绘本配置
# ================================
PAGE_COUNT = 10  # 每本绘本页数

# 图像尺寸配置（根据网格布局自动选择合适的比例）
# 2×2布局：卡片宽高比约为 842/2 : 595/2 ≈ 421:298 ≈ 1.41:1
# 4×3布局：卡片宽高比约为 842/4 : 595/3 ≈ 210:198 ≈ 1.06:1
# 5×4布局：卡片宽高比约为 842/5 : 595/4 ≈ 168:149 ≈ 1.13:1
IMAGE_SIZES = {
    # 约 232 万像素：保持竖版绘本比例，同时低于图像 API 的 261 万像素计费阈值。
    "1x1": "1344x1728",    # 竖版长方形，适合1×1布局（每页1张）
    "2x2": "1920x1216",    # 宽大于高的长方形，适合2×2布局
    "4x3": "1600x1472",    # 接近正方形的长方形，适合4×3布局
}
IMAGE_SIZE_DEFAULT = "1344x1728"

# ================================
# 绘本风格选项
# ================================
BOOK_STYLES = {
    "1": {
        "name": "温暖可爱",
        "description": "柔和色调，圆润角色",
        "prompt_suffix": "儿童绘本风格，柔和温暖的色调，圆润可爱的卡通角色，温馨治愈的氛围，高清插画"
    },
    "2": {
        "name": "水彩手绘",
        "description": "清新水彩，文艺风格",
        "prompt_suffix": "儿童绘本风格，清新水彩手绘风格，文艺淡雅的色彩，柔和的笔触，高清插画"
    },
    "3": {
        "name": "卡通动漫",
        "description": "日系卡通风格",
        "prompt_suffix": "儿童绘本风格，日系卡通动漫风格，明亮活泼的色彩，大眼睛的可爱角色，高清插画"
    },
    "4": {
        "name": "写实插画",
        "description": "偏真实感的插画风格",
        "prompt_suffix": "儿童绘本风格，写实插画风格，细腻的光影和纹理，真实感的角色刻画，高清插画"
    },
    "5": {
        "name": "自定义",
        "description": "用户自定义风格",
        "prompt_suffix": ""  # 用户输入
    }
}

# ================================
# 触发关键词
# ================================
TRIGGER_KEYWORDS = ["生成绘本", "定制绘本", "开始生成", "生成", "开始"]

# ================================
# 其他配置
# ================================
LOG_LEVEL = "INFO"  # 日志级别：DEBUG, INFO, WARNING, ERROR

# ================================
# 运行环境与启动安全校验
# ================================
# APP_ENV=production 时，检测到弱默认密钥或仍开启 Mock 支付/客服会直接拒绝启动。
# 本地开发默认 APP_ENV=dev，只记录告警不阻断。
APP_ENV = os.environ.get("APP_ENV", "dev").strip().lower()
IS_PRODUCTION = APP_ENV in {"prod", "production", "release"}

# Request protection.  Redis is used when it is available so limits are
# shared by every Gunicorn worker; a bounded in-memory fallback keeps local
# development and degraded environments safe as well.
RATE_LIMIT_ENABLED = os.environ.get("RATE_LIMIT_ENABLED", "true").lower() in {
    "1", "true", "yes", "on"
}
RATE_LIMIT_DEFAULT_PER_MINUTE = max(30, int(os.environ.get("RATE_LIMIT_DEFAULT_PER_MINUTE", "240")))
RATE_LIMIT_AUTH_PER_15_MINUTES = max(3, int(os.environ.get("RATE_LIMIT_AUTH_PER_15_MINUTES", "12")))
RATE_LIMIT_SMS_PER_HOUR = max(1, int(os.environ.get("RATE_LIMIT_SMS_PER_HOUR", "5")))
RATE_LIMIT_CHAT_PER_HOUR = max(1, int(os.environ.get("RATE_LIMIT_CHAT_PER_HOUR", "60")))
# 朗读请求按分钟控制。页面朗读会在翻页时触发，按小时限额会误伤正常阅读。
# 保留旧变量作为兼容回退，方便现有部署平滑升级。
RATE_LIMIT_VOICE_PER_MINUTE = max(
    1,
    int(os.environ.get("RATE_LIMIT_VOICE_PER_MINUTE", os.environ.get("RATE_LIMIT_VOICE_PER_HOUR", "30"))),
)
RATE_LIMIT_READER_MEDIA_PER_MINUTE = max(
    60, int(os.environ.get("RATE_LIMIT_READER_MEDIA_PER_MINUTE", "600"))
)
RATE_LIMIT_UPLOAD_PER_HOUR = max(1, int(os.environ.get("RATE_LIMIT_UPLOAD_PER_HOUR", "30")))
TRUSTED_PROXY_COUNT = max(0, int(os.environ.get("TRUSTED_PROXY_COUNT", "0")))

# Operations monitoring.  Health checks include the database and, when RQ
# is enabled, Redis.  State changes are persisted as admin alerts.
OPS_MONITOR_ENABLED = os.environ.get("OPS_MONITOR_ENABLED", "true").lower() in {
    "1", "true", "yes", "on"
}
OPS_MONITOR_INTERVAL_SECONDS = max(30, int(os.environ.get("OPS_MONITOR_INTERVAL_SECONDS", "60")))
LOG_FORMAT = os.environ.get("LOG_FORMAT", "json" if IS_PRODUCTION else "text").strip().lower()

# Privacy retention.  These defaults deliberately minimise retention of raw
# child media while preserving paid order accounting fields required for
# fulfilment and finance.  Set to 0 only when a category must be retained.
PRIVACY_CLEANUP_ENABLED = os.environ.get("PRIVACY_CLEANUP_ENABLED", "true").lower() in {
    "1", "true", "yes", "on"
}
PRIVACY_CLEANUP_INTERVAL_SECONDS = max(300, int(os.environ.get("PRIVACY_CLEANUP_INTERVAL_SECONDS", "21600")))
# Historical configuration retained for compatibility with older deployments.
# Book availability is now governed by the per-level book-count quota below,
# rather than automatic expiry after a fixed number of days.
PRIVACY_BOOK_RETENTION_DAYS_NORMAL = max(1, int(os.environ.get("PRIVACY_BOOK_RETENTION_DAYS_NORMAL", "7")))
PRIVACY_BOOK_RETENTION_DAYS_VIP = max(1, int(os.environ.get("PRIVACY_BOOK_RETENTION_DAYS_VIP", "30")))
PRIVACY_BOOK_RETENTION_DAYS_SVIP = max(1, int(os.environ.get("PRIVACY_BOOK_RETENTION_DAYS_SVIP", "90")))
BOOK_RETENTION_SELECTION_DAYS = max(1, int(os.environ.get("BOOK_RETENTION_SELECTION_DAYS", "3")))
BOOK_MEMBERSHIP_GRACE_DAYS = max(0, int(os.environ.get("BOOK_MEMBERSHIP_GRACE_DAYS", "7")))
PRIVACY_VOICE_PLAYBACK_RETENTION_DAYS = max(
    30, int(os.environ.get("PRIVACY_VOICE_PLAYBACK_RETENTION_DAYS", "90"))
)
PREFERRED_VOICE_WINDOW_DAYS = max(7, int(os.environ.get("PREFERRED_VOICE_WINDOW_DAYS", "60")))
PREFERRED_VOICE_MIN_SECONDS = max(30, int(os.environ.get("PREFERRED_VOICE_MIN_SECONDS", "180")))
PREFERRED_VOICE_MIN_SHARE = min(
    1.0, max(0.1, float(os.environ.get("PREFERRED_VOICE_MIN_SHARE", "0.6")))
)
PDF_DOWNLOAD_RETENTION_HOURS = max(1, int(os.environ.get("PDF_DOWNLOAD_RETENTION_HOURS", "24")))
# Backwards-compatible name consumed by older code paths.
PRIVACY_DEFAULT_BOOK_RETENTION_DAYS = max(
    1, int(os.environ.get("PRIVACY_DEFAULT_BOOK_RETENTION_DAYS", str(PRIVACY_BOOK_RETENTION_DAYS_NORMAL)))
)
PRIVACY_PHYSICAL_ORDER_DATA_RETENTION_DAYS = max(30, int(os.environ.get("PRIVACY_PHYSICAL_ORDER_DATA_RETENTION_DAYS", "90")))
PRIVACY_CHAT_RETENTION_DAYS = max(1, int(os.environ.get("PRIVACY_CHAT_RETENTION_DAYS", "30")))
PRIVACY_CLONE_AUDIO_RETENTION_DAYS = max(1, int(os.environ.get("PRIVACY_CLONE_AUDIO_RETENTION_DAYS", "7")))
PRIVACY_TTS_AUDIO_RETENTION_DAYS = max(1, int(os.environ.get("PRIVACY_TTS_AUDIO_RETENTION_DAYS", "7")))
PRIVACY_TASK_WORKSPACE_RETENTION_DAYS = max(1, int(os.environ.get("PRIVACY_TASK_WORKSPACE_RETENTION_DAYS", "7")))
PRIVACY_UPLOAD_RETENTION_DAYS = max(1, int(os.environ.get("PRIVACY_UPLOAD_RETENTION_DAYS", "1")))
PRIVACY_AVATAR_RETENTION_DAYS = max(1, int(os.environ.get("PRIVACY_AVATAR_RETENTION_DAYS", "30")))
PRIVACY_FEEDBACK_RETENTION_DAYS = max(1, int(os.environ.get("PRIVACY_FEEDBACK_RETENTION_DAYS", "90")))
PRIVACY_ABANDONED_ORDER_RETENTION_DAYS = max(1, int(os.environ.get("PRIVACY_ABANDONED_ORDER_RETENTION_DAYS", "7")))
PRIVACY_AUDIT_RETENTION_DAYS = max(1, int(os.environ.get("PRIVACY_AUDIT_RETENTION_DAYS", "90")))
PRIVACY_LOG_RETENTION_DAYS = max(1, int(os.environ.get("PRIVACY_LOG_RETENTION_DAYS", "30")))

# 已知的公开弱默认值 / 占位符，生产环境禁止直接使用。
_PLACEHOLDER_VALUES = {"", "*", "change-me", "changeme", "your-secret", "todo"}
_INSECURE_DEFAULTS = {
    "FLASK_SECRET_KEY": (SECRET_KEY, "kidbookai-secret-key-2025"),
    "INTERNAL_WEB_TOKEN": (INTERNAL_WEB_TOKEN, "kidbookai-internal"),
    "ADMIN_PASSWORD": (ADMIN_PASSWORD, "change-me"),
}


def collect_security_problems():
    """返回当前配置的安全问题列表（不抛异常）。"""
    problems = []
    for name, (value, insecure_default) in _INSECURE_DEFAULTS.items():
        v = (value or "").strip()
        if v in _PLACEHOLDER_VALUES or v == insecure_default:
            problems.append(f"{name} 仍为默认/占位值，必须设置为强随机值")
    if IS_PRODUCTION:
        if WECHAT_PAY_ENABLED and MOCK_WECHAT_PAY:
            problems.append("生产环境必须关闭 MOCK_WECHAT_PAY（改用真实微信支付回调）")
        if ALIPAY_ENABLED:
            if MOCK_ALIPAY_PAY:
                problems.append("启用支付宝时必须关闭 MOCK_ALIPAY_PAY（改用真实支付宝异步通知）")
            required_alipay = {
                "ALIPAY_APP_ID": ALIPAY_APP_ID,
                "ALIPAY_SELLER_ID": ALIPAY_SELLER_ID,
                "ALIPAY_APP_PRIVATE_KEY_PATH": ALIPAY_APP_PRIVATE_KEY_PATH,
            }
            for name, value in required_alipay.items():
                if not value or value in _PLACEHOLDER_VALUES:
                    problems.append(f"启用支付宝时必须配置 {name}")
            if not ALIPAY_PUBLIC_KEY and (
                not ALIPAY_PUBLIC_KEY_PATH or ALIPAY_PUBLIC_KEY_PATH in _PLACEHOLDER_VALUES
            ):
                problems.append("启用支付宝时必须配置 ALIPAY_PUBLIC_KEY_PATH 或 ALIPAY_PUBLIC_KEY")
            if not ALIPAY_NOTIFY_URL.lower().startswith("https://"):
                problems.append("生产环境的 ALIPAY_NOTIFY_URL 必须使用公网 HTTPS 地址")
            if not ALIPAY_RETURN_URL.lower().startswith("https://"):
                problems.append("生产环境的 ALIPAY_RETURN_URL 必须使用公网 HTTPS 地址")
        if PAYPAL_ENABLED:
            if GLOBAL_FREE_BETA:
                problems.append("启用 PayPal 时必须关闭 GLOBAL_FREE_BETA")
            for name, value in {
                "PAYPAL_CLIENT_ID": PAYPAL_CLIENT_ID,
                "PAYPAL_CLIENT_SECRET": PAYPAL_CLIENT_SECRET,
                "PAYPAL_WEBHOOK_ID": PAYPAL_WEBHOOK_ID,
            }.items():
                if not value or value in _PLACEHOLDER_VALUES:
                    problems.append(f"启用 PayPal 时必须配置 {name}")
            if PAYPAL_MODE != "live":
                problems.append("生产环境启用 PayPal 时 PAYPAL_MODE 必须为 live")
            if not PAYPAL_RETURN_URL.lower().startswith("https://"):
                problems.append("生产环境的 PAYPAL_RETURN_URL 必须使用公网 HTTPS 地址")
            if not PAYPAL_CANCEL_URL.lower().startswith("https://"):
                problems.append("生产环境的 PAYPAL_CANCEL_URL 必须使用公网 HTTPS 地址")
        if MOCK_WECOM:
            problems.append("生产环境必须关闭 MOCK_WECOM（改用真实企业微信客服回调）")
        if MINIAPP_MOCK_LOGIN:
            problems.append("生产环境必须关闭 MINIAPP_MOCK_LOGIN（改用微信 code 换取 openid）")
        if MOCK_SMS:
            problems.append("生产环境必须关闭 MOCK_SMS（改用已配置的短信服务）")
        if MOCK_IMAGE_GENERATION:
            problems.append("生产环境必须关闭 MOCK_IMAGE_GENERATION（改用已配置的图片生成服务）")
        if ENABLE_TEST_GENERATION:
            problems.append("生产环境必须关闭 ENABLE_TEST_GENERATION（仅本地内部联调可用）")
    return problems


def collect_capability_problems():
    """返回会导致核心功能不可用的配置缺失（区别于安全问题）。

    这些 key 缺失时服务仍能启动，但绘本生成会在运行时才失败，
    提前在启动日志里暴露出来，避免线上下单后才发现生成不了。
    """
    problems = []
    if not [k for k in DEEPSEEK_API_KEYS if k.strip()]:
        problems.append("未配置任何 DEEPSEEK_API_KEY_*，剧本与分镜生成将不可用")
    if not [k for k in ARK_API_KEYS if k.strip()]:
        problems.append("未配置任何 ARK_API_KEY_*，插画生成将不可用")
    if IS_PRODUCTION and PHOTO_MODERATION_MODE not in {"mock", "tencent"} and not PHOTO_MODERATION_ENDPOINT:
        problems.append("生产环境启用了真实照片审核但未配置 PHOTO_MODERATION_ENDPOINT")
    return problems


def validate_security(strict=None):
    """启动时调用。strict 缺省取 IS_PRODUCTION：生产环境有问题则抛错，开发环境仅返回问题列表。"""
    if strict is None:
        strict = IS_PRODUCTION
    problems = collect_security_problems()
    if problems and strict:
        raise RuntimeError(
            "启动安全校验未通过（APP_ENV={}）：\n  - {}".format(
                APP_ENV, "\n  - ".join(problems)
            )
        )
    return problems


# 导入即校验：生产环境检测到不安全配置直接拒绝启动。
_SECURITY_PROBLEMS = validate_security()
if _SECURITY_PROBLEMS and not IS_PRODUCTION:
    try:
        sys.stderr.write(
            "[配置告警] 检测到不安全的默认配置（开发环境已放行，生产环境将拒绝启动）：\n  - "
            + "\n  - ".join(_SECURITY_PROBLEMS)
            + "\n"
        )
    except Exception:
        pass

# 能力校验只告警不阻断：缺 key 时服务仍可启动（便于先跑通页面），但必须显眼提示。
_CAPABILITY_PROBLEMS = collect_capability_problems()
if _CAPABILITY_PROBLEMS:
    try:
        sys.stderr.write(
            "[能力告警] 以下配置缺失会导致核心功能在运行时失败：\n  - "
            + "\n  - ".join(_CAPABILITY_PROBLEMS)
            + "\n"
        )
    except Exception:
        pass
