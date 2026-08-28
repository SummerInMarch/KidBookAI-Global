# api/wechat.py
# 微信公众号消息处理器

import logging
import time
import hashlib
from flask import request, make_response
from config import WECHAT_TOKEN, WECHAT_APP_ID
from core.safe_xml import XmlParseError, parse_xml_to_dict

logger = logging.getLogger(__name__)


class WeChatHandler:
    """微信公众号消息处理器"""
    
    def __init__(self):
        self.token = WECHAT_TOKEN
        self.app_id = WECHAT_APP_ID
    
    def verify_server(self) -> str:
        """
        验证服务器地址（GET 请求）
        微信服务器会发送 GET 请求来验证你的服务器地址
        """
        # 获取微信服务器发送的参数
        signature = request.args.get('signature', '')
        timestamp = request.args.get('timestamp', '')
        nonce = request.args.get('nonce', '')
        echostr = request.args.get('echostr', '')
        
        # 如果 Token 为空，使用简化验证
        if not self.token:
            logger.warning("WECHAT_TOKEN 未配置，跳过签名校验（仅限本地调试）")
            return echostr if echostr else 'verify'
        
        # 验证签名
        if self._verify_signature(signature, timestamp, nonce):
            return echostr
        else:
            return 'signature verify failed'
    
    def _verify_signature(self, signature: str, timestamp: str, nonce: str) -> bool:
        """验证微信签名"""
        if not self.token:
            return True  # Token 未配置时跳过验证
        
        # 按字典序排序
        params = sorted([self.token, timestamp, nonce])
        
        # 拼接字符串
        string = ''.join(params)
        
        # SHA1 加密
        hash_obj = hashlib.sha1(string.encode('utf-8'))
        expected_signature = hash_obj.hexdigest()
        
        # 比较签名
        return signature == expected_signature
    
    def handle_message(self) -> str:
        """
        处理用户消息（POST 请求）
        """
        try:
            # 获取请求数据
            xml_data = request.data
            
            # 解析 XML
            if not xml_data:
                return 'success'
            
            # 安全解析：外部推送内容不可信，走 defusedxml 防实体扩展 DoS
            try:
                xml_dict = parse_xml_to_dict(xml_data)
            except XmlParseError as exc:
                # 只记录长度和异常，不把整包原文写进日志（可能含用户内容）
                logger.warning("微信回调 XML 解析失败(len=%d): %s", len(xml_data), exc)
                return 'success'
            
            # 提取关键信息
            msg_type = xml_dict.get('MsgType', 'text')
            user_id = xml_dict.get('FromUserName', '')
            content = xml_dict.get('Content', '')
            
            # 用户消息内容属隐私数据，只在 DEBUG 级别输出
            logger.info("收到微信消息 type=%s from=%s len=%d", msg_type, user_id, len(content))
            logger.debug("微信消息内容 from=%s: %s", user_id, content)

            # 处理消息
            if msg_type == 'text':
                reply = self._handle_text_message(user_id, content)
            elif msg_type == 'event':
                reply = self._handle_event_message(user_id, xml_dict)
            else:
                reply = self._handle_other_message(user_id)
            
            # 返回回复
            return reply
            
        except Exception:
            # 必须回 success，否则微信会重复推送同一条消息
            logger.exception("处理微信消息失败")
            return 'success'
    
    def _handle_text_message(self, user_id: str, content: str) -> str:
        """处理文本消息"""
        from config import TRIGGER_KEYWORDS
        
        # 检查是否包含触发关键词
        for keyword in TRIGGER_KEYWORDS:
            if keyword in content:
                return self._reply_start_instructions(user_id)
        
        # 默认回复
        return self._reply_welcome(user_id)
    
    def _handle_event_message(self, user_id: str, event_data: dict) -> str:
        """处理事件消息（关注、取消关注等）"""
        event = event_data.get('Event', '')
        
        if event == 'subscribe':
            return self._reply_welcome(user_id)
        elif event == 'unsubscribe':
            logger.info("用户取消关注 openid=%s", user_id)
        
        return 'success'
    
    def _handle_other_message(self, user_id: str) -> str:
        """处理其他类型的消息"""
        return self._reply_welcome(user_id)
    
    def _reply_welcome(self, user_id: str) -> str:
        """回复欢迎消息"""
        welcome_text = """👋 欢迎来到绘本小助手！

我是您的专属儿童绘本定制助手，可以为您的孩子创作独一无二的绘本故事！

📚 如何使用：
发送以下关键词开始：
- "生成绘本" - 开始创作
- "定制绘本" - 开始创作

📝 请告诉我：
- 孩子的姓名
- 孩子的年龄
- 喜欢的风格（可选）

让我为您的孩子创作一个精彩的故事吧！"""
        
        return self._make_text_reply(user_id, welcome_text)
    
    def _reply_start_instructions(self, user_id: str) -> str:
        """回复开始生成的说明"""
        from config import BOOK_STYLES
        
        # 生成风格选项文本
        styles_text = "\n".join([
            f"{key}. {info['name']}：{info['description']}"
            for key, info in BOOK_STYLES.items() if key != '5'
        ])
        
        instructions = f"""🎨 开始创作绘本！

请按以下格式告诉我信息：

【基本信息】
孩子姓名：[姓名]
孩子年龄：[年龄]
性别：[男孩/女孩，可选]

【风格选择】
{styles_text}
自定义：[描述你想要的风格，可选]

【示例】
孩子姓名：小明
孩子年龄：5岁
男孩
风格：1

请告诉我这些信息，我会为您创作专属绘本！"""

        return self._make_text_reply(user_id, instructions)
    
    def _make_text_reply(self, to_user: str, content: str) -> str:
        """生成文本回复 XML"""
        from_user = self.app_id
        create_time = int(time.time())
        
        # 换行符处理
        content = content.replace('\n', '&#10;')
        
        xml = f"""<xml>
<ToUserName><![CDATA[{to_user}]]></ToUserName>
<FromUserName><![CDATA[{from_user}]]></FromUserName>
<CreateTime>{create_time}</CreateTime>
<MsgType><![CDATA[text]]></MsgType>
<Content><![CDATA[{content}]]></Content>
</xml>"""
        
        return xml
    
    def _make_image_reply(self, to_user: str, media_id: str) -> str:
        """生成图片回复 XML"""
        from_user = self.app_id
        create_time = int(time.time())
        
        xml = f"""<xml>
<ToUserName><![CDATA[{to_user}]]></ToUserName>
<FromUserName><![CDATA[{from_user}]]></FromUserName>
<CreateTime>{create_time}</CreateTime>
<MsgType><![CDATA[image]]></MsgType>
<Image>
<MediaId><![CDATA[{media_id}]]></MediaId>
</Image>
</xml>"""
        
        return xml
