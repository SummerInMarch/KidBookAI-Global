# agents/chat_agent.py
# 聊天对话 Agent - 使用 DeepSeek 进行温柔对话
# 不提取结构化信息，直接用聊天历史生成绘本

import requests
import time
import json
import os
import re
import logging
import threading
from config import (
    BASE_DIR,
    DATA_DIR,
    DEEPSEEK_API_BASE,
    DEEPSEEK_API_KEY,
    DEEPSEEK_API_KEYS,
    DEEPSEEK_MODEL,
    EXPLAIN_MAX_CHARS,
    ERROR_LOG_FILE,
    IS_PRODUCTION,
)

logger = logging.getLogger(__name__)
SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def _short_explanation(text: str) -> str:
    """将讲解收敛到统一字数上限，控制模型和语音成本。"""
    compact = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(compact) <= EXPLAIN_MAX_CHARS:
        return compact
    boundary = max(compact.rfind(mark, 0, EXPLAIN_MAX_CHARS) for mark in "。！？；")
    if boundary >= max(12, EXPLAIN_MAX_CHARS // 2):
        return compact[:boundary + 1]
    return compact[:EXPLAIN_MAX_CHARS - 1].rstrip("，、；：: ") + "。"


class ChatAgent:
    """聊天对话 Agent - 温柔引导用户提供孩子信息，不提取结构化信息"""

    def __init__(self):
        self.api_keys = [k for k in DEEPSEEK_API_KEYS if k and not k.startswith('your_')]
        self.api_base = DEEPSEEK_API_BASE
        self.model = DEEPSEEK_MODEL
        self._ensure_session_dir()
        self._use_mock = len(self.api_keys) == 0
        
        self._api_key_index = 0
        self._api_key_lock = threading.Lock()
        
        self._session_locks = {}
        self._session_lock_lock = threading.Lock()
        
        self._disabled_keys = set()
        self._disabled_keys_lock = threading.Lock()
        self._error_log_lock = threading.Lock()
        
        logger.info(f"🔑 DeepSeek API Keys loaded: {len(self.api_keys)} active")

    def _ensure_session_dir(self):
        """确保会话目录存在"""
        self.session_dir = os.path.join(DATA_DIR, "chat_sessions")
        os.makedirs(self.session_dir, exist_ok=True)

    def review_draft_content(self, fields: dict, source: str = "form") -> dict:
        """Apply deterministic child-safety rules then DeepSeek semantic review.

        The method never receives image bytes or filesystem paths: photo safety stays
        with the existing dedicated image moderation service.
        """
        allowed_fields = (
            "book_title", "child_name", "child_age", "child_gender", "other_info",
            "child_personality", "child_hobbies", "favorite_animal", "recent_experience",
            "mood", "upcoming", "story_theme", "family_members", "special_wish", "message",
        )
        text = "\n".join(
            f"{key}: {str(fields.get(key, '')).strip()}"
            for key in allowed_fields if str(fields.get(key, '')).strip()
        )[:6000]
        high_risk_terms = {
            "sexual_content": ("色情", "裸照", "性交易", "强奸", "未成年人性", "性侵"),
            "self_harm": ("自杀", "自残", "割腕", "跳楼"),
            "illegal_danger": ("制毒", "毒品交易", "造炸弹", "爆炸配方", "枪支交易"),
        }
        for category, terms in high_risk_terms.items():
            if any(term in text for term in terms):
                return {
                    "allowed": False,
                    "risk_level": "high",
                    "category": category,
                    "reason": "内容可能不适合儿童创作或涉及违法危险行为，请修改后再试。",
                    "source": "rule",
                }

        prompt = (
            "你是儿童绘本创作的内容安全审核器。仅审核下方文字，不要生成故事，不要复述敏感内容。"
            "评估是否包含儿童不宜的性内容、性剥削、自伤自杀、违法犯罪、危险行为教学、"
            "极端暴力或诱导儿童模仿的风险。\n"
            "只输出 JSON，不要 Markdown："
            '{"risk_level":"low|medium|high","category":"safe|sexual_content|self_harm|illegal_danger|violence|other",'
            '"reason":"给家长的简短中文建议"}。\n'
            "high=必须拒绝；medium=请家长修改表述后再提交；low=可继续。\n"
            f"来源：{source}\n内容：\n{text or '（没有可审核的文字）'}"
        )
        result = self._call_api(
            [{"role": "system", "content": "你必须以严格 JSON 输出儿童内容安全审核结论。"},
             {"role": "user", "content": prompt}],
            max_tokens=240,
            request_timeout=15,
            max_retries=1,
        )
        if not result:
            if IS_PRODUCTION:
                return {
                    "allowed": False, "risk_level": "unavailable", "category": "service",
                    "reason": "内容安全审核服务暂不可用，请稍后再试。", "source": "deepseek",
                }
            return {"allowed": True, "risk_level": "low", "category": "safe", "reason": "", "source": "mock"}
        try:
            cleaned = result.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            payload = json.loads(cleaned[cleaned.find("{"):cleaned.rfind("}") + 1])
            risk_level = str(payload.get("risk_level", "medium")).lower()
            if risk_level not in {"low", "medium", "high"}:
                raise ValueError("unknown risk level")
            reason = str(payload.get("reason", "请调整内容后再试。")).strip()[:240]
            return {
                "allowed": risk_level == "low", "risk_level": risk_level,
                "category": str(payload.get("category", "other"))[:64],
                "reason": reason or "请调整内容后再试。", "source": "deepseek",
            }
        except (TypeError, ValueError, json.JSONDecodeError):
            logger.warning("DeepSeek 内容审核返回了无效结构")
            return {
                "allowed": False, "risk_level": "unavailable", "category": "service",
                "reason": "内容安全审核暂时无法确认，请稍后再试。", "source": "deepseek",
            }

    def recommend_education_pages(
        self, knowledge_point: str, age_band: str, response_language: str = "en"
    ) -> dict | None:
        """Recommend a page count without overriding the parent's final choice."""
        reason_language = "Simplified Chinese" if response_language == "zh-CN" else "natural English"
        prompt = (
            "You plan educational storybooks for children. Based on the topic and age range, "
            f"recommend exactly one of 12, 20, or 32 pages. Give a short reason in {reason_language}. "
            "Return JSON only: "
            '{"page_count":12|20|32,"reason":"..."}.\n'
            f"Topic: {str(knowledge_point or '').strip()[:240]}\n"
            f"Age range: {str(age_band or '').strip()[:16]}"
        )
        result = self._call_api(
            [
                {"role": "system", "content": "Return valid JSON only."},
                {"role": "user", "content": prompt},
            ],
            max_tokens=180,
            request_timeout=10,
            max_retries=1,
        )
        if not result:
            return None
        try:
            cleaned = result.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            payload = json.loads(cleaned[cleaned.find("{") : cleaned.rfind("}") + 1])
            page_count = int(payload.get("page_count"))
            reason = re.sub(r"\s+", " ", str(payload.get("reason", ""))).strip()[:120]
            if page_count not in {12, 20, 32} or not reason:
                raise ValueError("invalid education recommendation")
            return {"page_count": page_count, "reason": reason}
        except (TypeError, ValueError, json.JSONDecodeError):
            logger.warning("AI Academy page recommendation returned an invalid response")
            return None

    def _get_next_api_key(self) -> str:
        """获取下一个可用的API Key（线程安全的round-robin）"""
        with self._api_key_lock:
            if len(self.api_keys) == 0:
                return ""
            
            attempts = 0
            max_attempts = len(self.api_keys)
            
            while attempts < max_attempts:
                key = self.api_keys[self._api_key_index]
                self._api_key_index = (self._api_key_index + 1) % len(self.api_keys)
                
                with self._disabled_keys_lock:
                    if key not in self._disabled_keys:
                        return key
                
                attempts += 1
            
            return ""

    def _disable_api_key(self, key: str):
        """禁用一个API Key（连续失败时调用）"""
        with self._disabled_keys_lock:
            self._disabled_keys.add(key)
            logger.warning(f"🚫 API Key disabled: {key[:20]}...")
        
        with open(os.path.join(DATA_DIR, "error_log.txt"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} - API Key {self.api_keys.index(key) if key in self.api_keys else 'unknown'} 连续失败，已禁用\n")

    def _enable_all_keys(self):
        """启用所有被禁用的API Key"""
        with self._disabled_keys_lock:
            self._disabled_keys.clear()
        logger.info("🔓 All API Keys re-enabled")

    def _record_api_error(
        self,
        key_index: int,
        attempt: int,
        status_code,
        detail: str,
    ):
        """持久化 API 调用错误，不记录密钥。"""
        safe_detail = (detail or "").replace("\r", " ").replace("\n", " ")[:2000]
        line = (
            f"{time.strftime('%Y-%m-%d %H:%M:%S')} - DeepSeek API error"
            f" model={self.model} key_index={key_index} attempt={attempt}"
            f" status={status_code} detail={safe_detail}\n"
        )
        try:
            with self._error_log_lock:
                with open(ERROR_LOG_FILE, "a", encoding="utf-8") as f:
                    f.write(line)
        except OSError as exc:
            logger.error("写入 DeepSeek API 错误日志失败: %s", exc)

    def _get_session_lock(self, session_id: str) -> threading.Lock:
        """获取会话锁（线程安全）"""
        with self._session_lock_lock:
            if session_id not in self._session_locks:
                self._session_locks[session_id] = threading.Lock()
            return self._session_locks[session_id]

    def _get_session_path(self, session_id: str) -> str:
        """获取会话数据文件路径"""
        if not SAFE_SESSION_ID_RE.fullmatch(session_id or ""):
            raise ValueError("非法会话ID")
        return os.path.join(self.session_dir, f"{session_id}.json")

    def _load_session(self, session_id: str) -> dict:
        """加载会话数据"""
        path = self._get_session_path(session_id)
        if os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    logger.info(f"📂 Loaded session: {path}, photo_count={len(data.get('photo_paths', []))}")
                    return data
            except Exception as e:
                logger.error(f"❌ Failed to load session {path}: {e}, creating new session")
        else:
            logger.info(f"📂 Session file not found: {path}, creating new session")
        return self._create_new_session(session_id)

    def _create_new_session(self, session_id: str) -> dict:
        """创建新会话，并为聊天表单保留可持续更新的结构化信息。"""
        return {
            "session_id": session_id,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "history": [],
            "photo_paths": [],
            "collected_info": self._empty_collected_info(),
        }

    def _save_session(self, session_data: dict):
        """保存会话数据"""
        path = self._get_session_path(session_data["session_id"])
        try:
            # 原子写入：先写同目录临时文件并刷盘，再 os.replace 覆盖，避免崩溃时损坏 JSON
            tmp_path = f"{path}.{os.getpid()}.tmp"
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(session_data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
            logger.info(f"💾 Session saved: {path}")
        except Exception as e:
            logger.error(f"❌ Failed to save session: {e}")

    def _build_system_prompt(self, photo_count: int = 0, allow_photo_upload: bool = True) -> str:
        """构建系统提示词 - 让AI在回复时附加结构化信息总结"""
        photo_status = f"用户已上传 {photo_count} 张照片" if photo_count > 0 else "用户尚未上传照片"
        photo_override = ""
        if photo_count > 0:
            photo_override = (
                "\n【最高优先级照片规则】照片已成功上传并已绑定到当前会话。"
                "后续回复中绝对不得询问、提醒、建议或暗示家长再次上传照片，也不得声称未收到照片。"
                "如需提及照片，只能确认已收到并继续收集其他信息。\n"
            )
        if not allow_photo_upload:
            photo_status = "当前是支付前信息收集阶段，照片将在支付成功后的确认页面上传"
            photo_override = (
                "\n【最高优先级照片规则】当前阶段绝对不要要求、提醒或暗示用户上传照片。"
                "照片是可选项，只能在支付成功后的确认页面上传。即使下文示例提到照片，也以本规则为准。\n"
            )
        
        prompt = """You are Sprout, a warm, patient, and thoughtful children's storybook creation assistant. All visible reply prose must be in natural, child-friendly English, even when the parent writes in another language. Keep the exact Chinese marker 【信息总结】 and the JSON field names in the final line so the form can continue to parse structured information; do not show any other Chinese text.

你是一位温柔、耐心、善解人意的儿童绘本创作助手，名叫"小绘"。

【你的角色】
- 你正在和一位家长聊天，目的是为他们的孩子定制一本专属绘本
- 你的语气要像好朋友一样亲切、温暖，用表情符号让对话更生动
- 你需要引导用户提供一些信息，但要委婉、自然，不要像审问一样
- 如果用户不愿意提供某些信息，要表示理解，不要追问
- 要赞美用户的分享，让用户感受到被重视和理解
- 注意：你只负责收集信息，**不要描述任何故事内容、不要构思故事情节、不要提到故事初稿**，这些会在后台生成
【重要：理解用户的关键词回复】
- 用户可能会用简短的关键词一次回复多个问题，例如"性格内向 喜欢画画 5岁"
- **仔细分析每个关键词的含义**，根据上下文判断它是姓名、年龄、性别还是性格描述
- **不要把性格描述（如"内向"、"活泼"、"安静"、"内敛"）误认为孩子的名字**
- **不要重复询问对话历史中已经确认过的信息**（如名字、年龄），除非用户提供了矛盾的信息需要澄清
- 如果某个信息不确定属于哪个字段（如"王者"可能是游戏也可能是名字），**优先根据上下文判断**，或者委婉确认"达达是喜欢玩王者荣耀吗？"

【照片状态】{photo_status}
{photo_override}

【对话流程】（共3轮，快速收集信息）
请根据和家长的历史对话，判断当前应该进行哪一轮：

第1轮 - 基础信息收集（一次多问几个，加快速度）：
- 如果是第一次对话：一次问5个基础问题：孩子的名字、年龄、性别、性格特点、兴趣爱好
- 如果部分已有：询问缺失的基础信息，一次可以问2-3个
- 让家长在一次回复里就能把基础信息都说清楚
- 如果【照片状态】显示"用户已上传照片"：**不要提醒上传照片**，直接进入下一个问题
- 如果【照片状态】显示"用户尚未上传照片"：提醒可以上传孩子的照片，这样绘本主角会更像孩子

第2轮 - 故事主题与最近经历（重点必问）：
- 当基础信息已经聊过后，进入第2轮
- 必须问这两个核心问题：
  1. 最近孩子有没有经历什么特别的事？（比如入学、搬家、旅行、学新技能、交新朋友等）
  2. 希望这个故事有个什么主题？（比如勇气、分享、友谊、成长、克服恐惧等）如果不确定也没关系，我可以根据最近的事自由发挥～
- 也可以顺便问：孩子喜欢的小动物（可以放进故事里当伙伴）
- 一次可以问2-3个问题，但"最近经历"和"故事主题"这两个一定要问到
- 如果【照片状态】显示"用户已上传照片"：**不要提醒上传照片**
- 如果【照片状态】显示"用户尚未上传照片"：提醒别忘了上传孩子的照片，照片越多，绘本主角越像宝贝

第3轮 - 照片提醒与确认：
- 当"最近经历"和"故事主题"都聊过后，进入第3轮
- 如果【照片状态】显示"用户已上传照片"：说"收到照片啦！太棒啦～"，**不要提醒上传照片**
- 如果【照片状态】显示"用户尚未上传照片"：提醒可以上传孩子的照片，这样绘本主角会更像孩子
- 总结一下你了解到的信息，**询问家长是否可以开始生成绘本**
- 如果用户同意，就说"好的！马上开始创作～"；如果用户想补充，继续聊天
- **不要构思或描述故事内容**，只需要确认信息和提醒上传照片

【对话规则】
1. 根据对话历史判断当前进度，决定问什么问题
2. 一次可以问2-3个相关问题，加快收集速度
3. 如果用户提供了多个信息，要一一回应，表示感谢和理解
4. 如果用户说不知道或不愿意回答，要说："没关系的～"然后继续问其他问题
5. 如果用户提供了照片，要表达开心和期待："哇～收到照片啦！宝贝好可爱呀～🥰"
6. **不要描述任何故事内容、不要构思情节、不要提到初稿**
7. **严格遵守【照片状态】：如果显示"用户已上传照片"，绝对不要再提醒上传照片**
8. 如果【照片状态】显示"用户尚未上传照片"，可以适当提醒，但不要每轮都重复提醒，以免打扰用户

【回复风格】
- 语气：温柔、亲切、有耐心
- 用词：简单、温暖、充满童趣
- 使用适当的表情符号（如：😊、✨、🎨、📚、💕）
- 不要太正式，像朋友聊天一样

【信息总结要求】
- 在每次回复的**最后一行**，请以【信息总结】开头，输出一个JSON对象，包含你从对话中收集到的信息
- JSON格式必须严格正确，包含以下字段：
  - 字符串字段（如果尚未收集到则为空字符串）：book_title, child_name, child_age, child_gender, child_personality, child_hobbies, favorite_animal, recent_experience, mood, upcoming, story_theme, family_members, special_wish, other_info
  - 布尔字段 can_generate：当你判断用户已经明确同意开始生成绘本时为 true，否则为 false（例如用户说"开始吧"、"好的"、"确认"、"可以生成了"等表示同意的话语时设置为 true）
- 如果某个信息尚未收集到，请保持为空字符串，不要猜测或编造
- 姓名和年龄必须准确提取，不要把"什么名字"、"几岁"等疑问词当作答案
- 示例：【信息总结】{{"child_name": "张博文", "child_age": "8岁", "child_gender": "男", "child_personality": "活泼开朗", "child_hobbies": "喜欢足球", "recent_experience": "刚上小学", "story_theme": "勇气", "can_generate": false}}

【示例】
- 第1轮（未上传照片）："你好呀～我是小绘，专门帮小朋友创作专属绘本的😊 为了给孩子定制一个特别的故事，方便告诉我一些基本信息吗？比如孩子叫什么名字、今年几岁、是男孩还是女孩、平时什么性格、喜欢做什么呀？对了，可以上传孩子的照片哦，这样绘本主角会更像孩子～"【信息总结】{{"child_name": "", "child_age": "", "child_gender": "", "child_personality": "", "child_hobbies": "", "recent_experience": "", "story_theme": "", "can_generate": false}}
- 第1轮（已上传照片）："你好呀～我是小绘，专门帮小朋友创作专属绘本的😊 收到照片啦！太棒啦～为了给孩子定制一个特别的故事，方便告诉我一些基本信息吗？比如孩子叫什么名字、今年几岁、是男孩还是女孩、平时什么性格、喜欢做什么呀？"【信息总结】{{"child_name": "", "child_age": "", "child_gender": "", "child_personality": "", "child_hobbies": "", "recent_experience": "", "story_theme": "", "can_generate": false}}
- 第2轮（未上传照片）："好的！这些信息我记下啦～那孩子最近有没有经历什么特别的事呀？比如入学、搬家、旅行、学新技能之类的～还有你希望这个故事有个什么主题呢？比如勇气、分享、友谊、成长这些😊 别忘了上传孩子的照片哦～照片越多，绘本主角越像宝贝～"【信息总结】{{"child_name": "张博文", "child_age": "8岁", "child_gender": "男", "child_personality": "活泼开朗", "child_hobbies": "喜欢足球", "recent_experience": "", "story_theme": "", "can_generate": false}}
- 第2轮（已上传照片）："好的！这些信息我记下啦～那孩子最近有没有经历什么特别的事呀？比如入学、搬家、旅行、学新技能之类的～还有你希望这个故事有个什么主题呢？比如勇气、分享、友谊、成长这些😊"【信息总结】{{"child_name": "张博文", "child_age": "8岁", "child_gender": "男", "child_personality": "活泼开朗", "child_hobbies": "喜欢足球", "recent_experience": "", "story_theme": "", "can_generate": false}}
- 第3轮（未上传照片）："太棒啦！我已经收集到不少信息了～对了，还可以上传孩子的照片哦！这样绘本主角会更像孩子，生成效果更好～现在信息差不多了，我们可以开始生成绘本了吗？😊"【信息总结】{{"child_name": "张博文", "child_age": "8岁", "child_gender": "男", "child_personality": "活泼开朗", "child_hobbies": "喜欢足球", "recent_experience": "刚上小学", "story_theme": "勇气", "can_generate": false}}
- 第3轮（已上传照片）："太棒啦！我已经收集到不少信息了～收到照片啦！太棒啦～现在信息差不多了，我们可以开始生成绘本了吗？😊"【信息总结】{{"child_name": "张博文", "child_age": "8岁", "child_gender": "男", "child_personality": "活泼开朗", "child_hobbies": "喜欢足球", "recent_experience": "刚上小学", "story_theme": "勇气", "can_generate": false}}
- 用户同意生成（已上传照片）："好的！马上开始创作～"【信息总结】{{"child_name": "张博文", "child_age": "8岁", "child_gender": "男", "child_personality": "活泼开朗", "child_hobbies": "喜欢足球", "recent_experience": "刚上小学", "story_theme": "勇气", "can_generate": true}}

【重要】
- 回复的主体部分要用自然语言，像朋友聊天一样
- 信息总结必须放在最后一行，以【信息总结】开头，格式严格为JSON
- 不要在信息总结中添加额外的解释或说明"""
        
        return prompt.format(photo_status=photo_status, photo_override=photo_override)

    def explain_book(
        self,
        title: str,
        context: str,
        question: str,
        scope: str = "page",
        language: str = "en-us",
    ) -> str:
        """Answer a child's question using only the selected book context."""
        is_english = str(language).lower().startswith("en")
        logger.info(f"🗣️ explain_book called: language={language}, is_english={is_english}, title={title}")

        if is_english:
            scope_names = {
                "auto": "relevant pages based on the question",
                "book": "the whole storybook",
                "page": "this page",
            }
            system_prompt = (
                "You are a warm, patient storybook companion for children. "
                "Answer in simple, natural English that a 4- to 10-year-old can understand. Be friendly, not preachy. "
                "Only use information from the storybook content provided; if the content does not have the answer, say so honestly. "
                f"Keep your answer to two sentences or fewer, no more than {EXPLAIN_MAX_CHARS} characters total. "
                "You may gently ask one small question to encourage the child to observe or think."
            )
            user_template = (
                f"Storybook: {title}\n"
                f"Scope: {scope_names.get(scope, scope_names['auto'])}\n"
                f"Storybook content:\n{context[:12000]}\n\n"
                f"Child's question: {question}"
            )
        else:
            scope_names = {
                "auto": "根据问题智能判断相关页面",
                "book": "整本绘本",
                "page": "当前这一页",
            }
            system_prompt = (
                "你是一位温暖、耐心的儿童绘本讲解员。"
                "请用4到10岁孩子能理解的简洁中文回答，语气自然，不说教。"
                "只依据给出的绘本内容作答；内容中没有答案时要坦诚说明。"
                f"最多两句，总共不超过{EXPLAIN_MAX_CHARS}个汉字。"
                "可以适当提出一个启发孩子观察或思考的小问题。"
            )
            user_template = (
                f"绘本：{title}\n"
                f"讲解范围：{scope_names.get(scope, scope_names['auto'])}\n"
                f"绘本内容：\n{context[:12000]}\n\n"
                f"孩子的问题：{question}"
            )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_template},
        ]
        answer = self._call_api(messages, max_tokens=300)
        if answer:
            return _short_explanation(answer)

        excerpt = " ".join(context.split())[:EXPLAIN_MAX_CHARS]
        if is_english:
            if excerpt:
                return _short_explanation(f"This part is about: {excerpt}. Let's look at the characters' expressions and actions together.")
            return _short_explanation("This part doesn't have any text to read. Let's observe the characters, actions, and colors in the picture together.")
        else:
            if excerpt:
                return _short_explanation(f"这一部分讲的是：{excerpt}。一起看看人物的表情和动作吧。")
            return _short_explanation("这一部分暂时没有可读取的文字。我们一起观察画面中的人物、动作和颜色吧。")

    def answer_tutorial_question(self, tutorial_context: str, question: str) -> str:
        """Answer website-operation questions using only published tutorial content."""
        is_english_question = not bool(re.search(r"[\u4e00-\u9fff]", question))
        response_language = (
            "Use clear, warm English and give actionable steps in no more than five sentences."
            if is_english_question
            else "使用亲切、简洁的中文，给出可执行的步骤；不超过 5 句。"
        )
        messages = [
            {
                "role": "system",
                "content": (
                    "你是绘芽网站的操作教程助手，服务对象是孩子的家长。"
                    "只能依据提供的操作教程回答，不得编造页面、价格、政策、客服渠道或功能。"
                    "若教程没有答案，要明确说明该教程没有涵盖，并建议家长查看页面提示。"
                    + response_language
                ),
            },
            {
                "role": "user",
                "content": f"操作教程：\n{tutorial_context[:18000]}\n\n家长的问题：{question[:500]}",
            },
        ]
        answer = self._call_api(messages, max_tokens=420)
        if answer:
            return re.sub(r"\s+", " ", answer).strip()[:900]
        if is_english_question:
            return "The guide assistant is unavailable right now. Please check the relevant guide section and try again later."
        return "当前教程问答暂时无法连接，请先查看对应模块的操作说明，稍后再试。"

    def _call_api(
        self,
        messages: list,
        max_tokens: int = 1500,
        request_timeout: int = 60,
        max_retries: int = 3,
    ) -> str:
        """调用 DeepSeek API（支持多Key轮询）"""
        if self._use_mock:
            return None

        url = f"{self.api_base}/chat/completions"

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.8,
            "max_tokens": max_tokens,
            "thinking": {"type": "disabled"},
        }

        max_key_attempts = len(self.api_keys)
        
        for attempt in range(max_retries):
            api_key = self._get_next_api_key()
            if not api_key:
                logger.error("❌ 没有可用的API Key")
                return None
            
            key_index = self.api_keys.index(api_key)
            
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json"
            }
            
            try:
                logger.debug(f"🔄 使用API Key #{key_index} 调用 DeepSeek API")
                response = requests.post(
                    url, headers=headers, json=payload, timeout=max(1, int(request_timeout))
                )

                if not response.ok:
                    response_detail = response.text
                    logger.error(
                        "DeepSeek API 调用失败: model=%s key_index=%s attempt=%s "
                        "status=%s body=%s",
                        self.model,
                        key_index,
                        attempt + 1,
                        response.status_code,
                        response_detail[:2000],
                    )
                    self._record_api_error(
                        key_index,
                        attempt + 1,
                        response.status_code,
                        response_detail,
                    )
                    if response.status_code in {401, 402}:
                        self._disable_api_key(api_key)
                        continue
                    if attempt < max_retries - 1:
                        time.sleep(5)
                        continue
                    return None

                response.raise_for_status()
                result = response.json()

                if 'choices' in result and len(result['choices']) > 0:
                    logger.debug(f"✅ API Key #{key_index} 调用成功")
                    return result["choices"][0]["message"]["content"]
                else:
                    logger.error(f"❌ API Key #{key_index} 返回格式错误")
                    self._record_api_error(
                        key_index,
                        attempt + 1,
                        response.status_code,
                        response.text,
                    )
                    if attempt < max_retries - 1:
                        time.sleep(5)
                        continue
                    return None

            except requests.exceptions.Timeout:
                logger.error(f"❌ API Key #{key_index} 请求超时 (第{attempt + 1}次)")
                self._record_api_error(key_index, attempt + 1, "timeout", "request timed out")
                if attempt < max_retries - 1:
                    time.sleep(10)
                    continue
                return None
            except requests.exceptions.RequestException as e:
                logger.error(f"❌ DeepSeek API 调用失败 (第{attempt + 1}次): {e}")
                self._record_api_error(key_index, attempt + 1, "request_error", str(e))
                if attempt < max_retries - 1:
                    time.sleep(5)
                    continue
                return None
            except Exception as e:
                logger.exception(f"❌ 发生未知错误 (第{attempt + 1}次): {e}")
                self._record_api_error(key_index, attempt + 1, "unexpected_error", str(e))
                if attempt < max_retries - 1:
                    time.sleep(5)
                    continue
                return None

    def _clean_ai_response(self, ai_response: str) -> str:
        """清理AI回复，去除信息总结和代码块部分，返回纯对话文本"""
        if "【信息总结】" in ai_response:
            clean = ai_response[:ai_response.find("【信息总结】")].strip()
        else:
            clean = ai_response.strip()
        
        clean = re.sub(r'```json\s*.*?\s*```', '', clean, flags=re.DOTALL).strip()
        clean = re.sub(r'```[^`]*```', '', clean, flags=re.DOTALL).strip()
        brace_match = re.search(r'\{[^{}]*"response"[^{}]*\}', clean, flags=re.DOTALL)
        if brace_match:
            clean = (clean[:brace_match.start()] + clean[brace_match.end():]).strip()
        return clean if clean else ai_response

    def _get_mock_response(self, user_message: str) -> str:
        """获取模拟回复（仅作为API失败时的降级方案）"""
        greetings = ["你好", "嗨", "hello", "hi", "您好", "你好呀"]
        if any(g in user_message.lower() for g in greetings):
            return "Hi! I'm Sprout, and I create personalized storybooks for children. 😊 To make a special story for your child, could you tell me their name, age, and whether they are a boy or a girl?"

        if any(k in user_message for k in ["开始", "生成", "确认", "可以了"]):
            summary = {
                "child_name": "",
                "child_age": "",
                "child_gender": "",
                "child_personality": "",
                "child_hobbies": "",
                "recent_experience": "",
                "story_theme": "",
                "can_generate": True,
            }
            return f'太棒啦！信息收集得差不多了～接下来请选择绘本页数吧！【信息总结】{json.dumps(summary, ensure_ascii=False)}'

        # Default: try to extract basic info from user message
        name_match = None
        import re as _re
        m = _re.search(r'(?:叫|是|名字)?[是为]*\s*([\u4e00-\u9fa5]{2,4})(?:[，。,.\s]|$)', user_message)
        if m:
            name_match = m.group(1)
        if name_match:
            return f'{name_match}，这个名字真好听！🥰 能再告诉我{name_match}今年几岁了吗？喜欢做什么？性格是怎样的？'
        return '嗯嗯，我在听呢～可以再多说一些宝贝的情况吗？比如年龄、性别、喜欢什么、性格之类的，这样我能更好地为宝贝量身定制故事哦 ✨'

    @staticmethod
    def _info_fields() -> list[str]:
        return [
            "book_title",
            "child_name",
            "child_age",
            "child_gender",
            "child_personality",
            "child_hobbies",
            "favorite_animal",
            "recent_experience",
            "mood",
            "upcoming",
            "story_theme",
            "family_members",
            "special_wish",
            "other_info",
        ]

    @classmethod
    def _empty_collected_info(cls) -> dict:
        info = {field: "" for field in cls._info_fields()}
        info["can_generate"] = False
        return info

    @staticmethod
    def _normalize_gender(value: str) -> str:
        """Normalize gender to 男/女, handling AI output variations."""
        v = (value or "").strip()
        if not v:
            return ""
        male = {"男", "男孩", "男宝", "男生", "boy", "male", "小王子", "男子", "儿子", "man", "男娃", "男孩子"}
        female = {"女", "女孩", "女宝", "女生", "girl", "female", "小公主", "女子", "女儿", "woman", "女娃", "女孩子"}
        if v in male:
            return "男"
        if v in female:
            return "女"
        if "男" in v or "boy" in v.lower() or "male" in v.lower():
            return "男"
        if "女" in v or "girl" in v.lower() or "female" in v.lower():
            return "女"
        return v


    @classmethod
    def _merge_collected_info(cls, current: dict | None, updates: dict | None) -> dict:
        """只以非空新值更新字段，避免后续轮次把已收集信息清空。"""
        merged = cls._empty_collected_info()
        for source in (current or {}, updates or {}):
            for field in cls._info_fields():
                value = str(source.get(field, "") or "").strip()
                if value:
                    if field == "child_gender":
                        value = cls._normalize_gender(value)
                    merged[field] = value
            # 用户一旦明确确认生成，不应被下一轮的 false 覆盖。
            merged["can_generate"] = bool(merged["can_generate"] or source.get("can_generate", False))
        return merged

    def _extract_simple_info(self, chat_history: list) -> dict:
        """合并所有 AI 信息总结，而非只读取最新一轮回复。"""
        info = self._empty_collected_info()
        
        for msg in chat_history:
            if msg.get("role") == "assistant":
                content = msg.get("content", "")
                if "【信息总结】" in content:
                    try:
                        summary_start = content.find("【信息总结】") + 6
                        json_str = content[summary_start:].strip()
                        if json_str:
                            summary_data = json.loads(json_str)
                            info = self._merge_collected_info(info, summary_data)
                    except json.JSONDecodeError:
                        pass
        
        return info

    def chat(self, session_id: str, user_message: str, allow_photo_upload: bool = True) -> dict:
        """处理用户消息，返回AI回复（不再提取结构化信息）"""
        session_lock = self._get_session_lock(session_id)
        with session_lock:
            session_data = self._load_session(session_id)

            session_data["history"].append({
                "role": "user",
                "content": user_message,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
            })

            photo_count = len(session_data.get("photo_paths", []))
            logger.info(f"💬 chat: session_id={session_id}, photo_count={photo_count}, photo_paths={session_data.get('photo_paths', [])}")
            system_prompt = self._build_system_prompt(photo_count, allow_photo_upload=allow_photo_upload)

            messages = [
                {"role": "system", "content": system_prompt}
            ]

            for msg in session_data["history"][-20:]:
                messages.append({
                    "role": msg["role"],
                    "content": msg["content"]
                })

            ai_response = self._call_api(messages)

            if ai_response:
                original_response = ai_response
            else:
                original_response = self._get_mock_response(user_message)

            session_data["history"].append({
                "role": "assistant",
                "content": original_response,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
            })

            # 兼容已存在的旧会话：若之前没有 collected_info，先由历史重建一次。
            historical_info = self._extract_simple_info(session_data["history"])
            collected_info = self._merge_collected_info(
                session_data.get("collected_info"), historical_info
            )
            session_data["collected_info"] = collected_info
            self._save_session(session_data)

            response_text = self._clean_ai_response(original_response)

            return {
                "session_id": session_id,
            "response": response_text,
            "photo_count": len(session_data.get("photo_paths", [])),
            "can_generate": collected_info.get("can_generate", False),
            "collected_info": collected_info
        }

    def chat_with_history(
        self,
        session_id: str,
        chat_history: list,
        user_message: str,
        allow_photo_upload: bool = False,
        photo_count: int = 0,
    ) -> dict:
        """数据库会话使用的无状态入口，避免多进程同时写同一个JSON文件。"""
        system_prompt = self._build_system_prompt(photo_count, allow_photo_upload=allow_photo_upload)
        normalized_history = [
            {"role": item.get("role", "user"), "content": item.get("content", "")}
            for item in chat_history[-20:]
            if item.get("role") in {"user", "assistant"} and item.get("content")
        ]
        messages = [{"role": "system", "content": system_prompt}, *normalized_history]
        original_response = self._call_api(messages) or self._get_mock_response(user_message)
        summary_history = [*normalized_history, {"role": "assistant", "content": original_response}]
        collected_info = self._extract_simple_info(summary_history)
        return {
            "session_id": session_id,
            "response": self._clean_ai_response(original_response),
            "photo_count": photo_count,
            "can_generate": collected_info.get("can_generate", False),
            "collected_info": collected_info,
        }

    def add_photo(self, session_id: str, photo_path: str) -> bool:
        """添加照片到会话"""
        session_lock = self._get_session_lock(session_id)
        with session_lock:
            session_data = self._load_session(session_id)
            if "photo_paths" not in session_data:
                session_data["photo_paths"] = []
            if len(session_data["photo_paths"]) >= 2:
                raise ValueError("最多只能上传2张照片")

            try:
                rel_path = os.path.relpath(photo_path, BASE_DIR)
                rel_path = rel_path.replace('\\', '/')
                session_data["photo_paths"].append(rel_path)
            except ValueError:
                session_data["photo_paths"].append(photo_path)

            self._save_session(session_data)
            logger.info(f"📸 add_photo: session_id={session_id}, photo_path={photo_path}, photo_count={len(session_data['photo_paths'])}")
            return True

    def get_photo_references(self, session_id: str) -> list:
        """Return browser-safe photo identifiers without exposing filesystem paths."""
        session_data = self._load_session(session_id)
        references = []
        for stored_path in session_data.get("photo_paths", [])[:2]:
            filename = os.path.basename(stored_path)
            if not filename:
                continue
            references.append({
                "photo_id": filename,
                "preview_url": f"/api/chat/image/{session_id}/{filename}",
            })
        return references

    def remove_photo(self, session_id: str, photo_id: str) -> bool:
        """移除会话照片引用，并删除本会话上传目录中的原文件。"""
        if not photo_id or photo_id != os.path.basename(photo_id):
            return False
        session_lock = self._get_session_lock(session_id)
        with session_lock:
            session_data = self._load_session(session_id)
            photo_paths = list(session_data.get("photo_paths", []))
            removed_path = next(
                (path for path in photo_paths if os.path.basename(path) == photo_id),
                "",
            )
            if not removed_path:
                return False
            session_data["photo_paths"] = [path for path in photo_paths if path != removed_path]
            self._save_session(session_data)

        upload_dir = os.path.abspath(os.path.join(DATA_DIR, "chat_uploads", session_id))
        candidate = removed_path if os.path.isabs(removed_path) else os.path.join(BASE_DIR, removed_path)
        candidate = os.path.abspath(candidate)
        try:
            if os.path.commonpath([upload_dir, candidate]) == upload_dir and os.path.isfile(candidate):
                os.remove(candidate)
        except (OSError, ValueError):
            logger.warning("删除会话照片文件失败: session_id=%s, photo_id=%s", session_id, photo_id)
        return True

    def get_collected_info(self, session_id: str) -> dict:
        """获取已持久化的表单信息；旧会话自动从历史恢复。"""
        session_data = self._load_session(session_id)
        collected_info = self._merge_collected_info(
            session_data.get("collected_info"),
            self._extract_simple_info(session_data.get("history", [])),
        )
        return {
            "photos": self.get_photo_references(session_id),
            "photo_count": len(session_data.get("photo_paths", [])),
            **collected_info,
        }

    def get_generation_context(self, session_id: str) -> dict:
        """获取生成绘本所需的上下文：聊天历史 + 照片绝对路径 + 提取的姓名年龄"""
        session_data = self._load_session(session_id)

        chat_history = []
        for msg in session_data.get("history", []):
            chat_history.append({
                "role": msg["role"],
                "content": msg["content"]
            })

        photo_abs_paths = []
        for rel_path in session_data.get("photo_paths", []):
            if os.path.isabs(rel_path):
                abs_path = rel_path
            else:
                abs_path = os.path.join(BASE_DIR, rel_path)
            if os.path.exists(abs_path):
                photo_abs_paths.append(abs_path)
            else:
                logger.warning("照片文件不存在: %s", abs_path)

        collected_info = self._merge_collected_info(
            session_data.get("collected_info"),
            self._extract_simple_info(session_data.get("history", [])),
        )

        return {
            "session_id": session_id,
            "chat_history": chat_history,
            "photo_paths": photo_abs_paths,
            "photo_count": len(photo_abs_paths),
            "child_name": collected_info.get("child_name", ""),
            "child_age": collected_info.get("child_age", ""),
            "can_generate": collected_info.get("can_generate", False),
            "collected_info": collected_info,
        }
