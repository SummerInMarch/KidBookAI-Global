# agents/storyboard_agent.py
# 分镜拆解 Agent - 将剧本拆解为图像生成 Prompt

import re
import requests
import threading
from config import DEEPSEEK_API_KEY, DEEPSEEK_API_KEYS, DEEPSEEK_API_BASE, DEEPSEEK_MODEL


class StoryboardAgent:
    """分镜拆解 Agent"""

    _api_key_index = 0
    _api_key_lock = threading.Lock()
    _disabled_keys = set()
    _disabled_keys_lock = threading.Lock()
    
    def __init__(self, use_ref_image: bool = False):
        self.api_keys = [k for k in DEEPSEEK_API_KEYS if k and not k.startswith('your_')]
        if not self.api_keys and DEEPSEEK_API_KEY and not DEEPSEEK_API_KEY.startswith('your_'):
            self.api_keys = [DEEPSEEK_API_KEY]
        self.api_base = DEEPSEEK_API_BASE
        self.model = DEEPSEEK_MODEL
        self.use_ref_image = use_ref_image

    def _get_next_api_key(self) -> str:
        """获取下一个可用 DeepSeek API Key。"""
        with self._api_key_lock:
            if not self.api_keys:
                return ""

            for _ in range(len(self.api_keys)):
                key = self.api_keys[self._api_key_index]
                self.__class__._api_key_index = (self._api_key_index + 1) % len(self.api_keys)
                with self._disabled_keys_lock:
                    if key not in self._disabled_keys:
                        return key
            return ""

    def _disable_api_key(self, key: str):
        with self._disabled_keys_lock:
            self._disabled_keys.add(key)
        key_index = self.api_keys.index(key) if key in self.api_keys else "unknown"
        print(f"⚠️ DeepSeek API Key #{key_index} 已禁用")
    
    def parse(self, script: str, style_prompt: str = "") -> list:
        """
        解析剧本，提取每页内容（支持每页1-2个画面）
        
        Args:
            script: 完整的剧本文本
            style_prompt: 风格提示词
        
        Returns:
            包含每页信息的列表，每一页可能有多个画面
        """
        # 方法1：尝试用正则表达式解析
        pages = self._parse_with_regex(script, style_prompt)
        
        issues = self.validate_pages(pages)

        if not pages or issues:
            # 正则虽然可能找到了场景，但只要任一场景正文、画面或提示词不完整，
            # 就不能把不完整数据交给图像生成。先尝试用结构化 LLM 解析修复。
            reason = "未找到有效场景" if not pages else "；".join(issues[:3])
            print(f"⚠️ 正则分镜不完整（{reason}），尝试使用 LLM 辅助解析...")
            repaired_pages = self._parse_with_llm(script, style_prompt)
            if repaired_pages and not self.validate_pages(repaired_pages):
                pages = repaired_pages
            elif repaired_pages:
                print("⚠️ LLM 辅助解析结果仍不完整，将由后续校验阻止生成图片。")
        
        return pages

    @staticmethod
    def validate_pages(pages: list) -> list:
        """Return human-readable problems instead of silently accepting incomplete scenes."""
        if not isinstance(pages, list) or not pages:
            return ["没有解析到任何分镜"]

        issues = []
        for page_index, page in enumerate(pages, start=1):
            if not isinstance(page, dict):
                issues.append(f"第{page_index}页数据格式错误")
                continue
            page_num = page.get("page_num", page_index)
            scenes = page.get("scenes") if isinstance(page.get("scenes"), list) else [page]
            if not scenes:
                issues.append(f"第{page_num}页没有场景")
                continue
            for scene_index, scene in enumerate(scenes, start=1):
                if not isinstance(scene, dict):
                    issues.append(f"第{page_num}页场景{scene_index}数据格式错误")
                    continue
                prefix = f"第{page_num}页场景{scene_index}"
                image_desc = str(scene.get("image_desc") or "").strip()
                text = str(scene.get("text") or "").strip()
                image_prompt = str(scene.get("image_prompt") or "").strip()
                if not image_desc:
                    issues.append(f"{prefix}缺少画面描述")
                if not text:
                    issues.append(f"{prefix}缺少正文")
                if not image_prompt:
                    issues.append(f"{prefix}缺少图片提示词")
                elif text and "嵌入正文文字" not in image_prompt:
                    issues.append(f"{prefix}正文未写入图片提示词")
        return issues
    
    def _parse_with_regex(self, script: str, style_prompt: str) -> list:
        """使用正则表达式解析剧本（支持12个场景格式）"""
        pages = []
        
        import re as _re
        script_cleaned = _re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', script)
        
        scene_pattern = r'【场景\s*(\d+)】\s*\n?\s*【标题\s*\1】(.+?)\n?\s*【画面\s*\1】(.+?)(?=【场景\s*\d+】|$)'
        scene_matches = re.findall(scene_pattern, script_cleaned, re.DOTALL)
        
        if scene_matches:
            for scene_num, title, content in scene_matches:
                # DeepSeek 偶尔会把【文字2】写成【文字1】或【场景文本】。
                # 场景边界已经由上面的 scene_pattern 确定，正文标签在该边界内按
                # 顺序识别即可，不能再因为编号漂移而丢掉整页正文。
                text_match = re.search(
                    r'【(?:文字|场景文本|文字内容)\s*(?:\d+)?】\s*(.+)',
                    content,
                    re.DOTALL,
                )
                if text_match:
                    text_content = text_match.group(1).strip()
                    img_desc = content[:text_match.start()].strip()
                else:
                    text_content = ""
                    img_desc = content.strip()
                
                title = title.strip() if title else self._extract_title(text_content, img_desc)
                
                if img_desc:
                    image_prompt = self._enhance_prompt(img_desc, style_prompt, title, text_content, self.use_ref_image)
                    pages.append({
                        "page_num": int(scene_num),
                        "scene_num": int(scene_num),
                        "image_desc": img_desc,
                        "image_prompt": image_prompt,
                        "text": text_content,
                        "title": title
                    })
            return pages
        
        page_sections = re.split(r'第\s*(\d+)\s*页[：:]?', script_cleaned)
        
        i = 1
        while i < len(page_sections) - 1:
            try:
                page_num = int(page_sections[i])
            except (ValueError, IndexError):
                i += 2
                continue
            
            page_content = page_sections[i + 1]
            
            scenes = []
            
            title_matches = re.findall(r'【标题\s*(\d*)】(.+?)(?=【|$)', page_content, re.DOTALL)
            image_matches = re.findall(r'【画面\s*(\d*)】(.+?)(?=【|$)', page_content, re.DOTALL)
            text_matches = re.findall(
                r'【(?:文字|场景文本|文字内容)\s*(\d*)】(.+?)(?=【|$)',
                page_content,
                re.DOTALL,
            )
            
            if image_matches and text_matches:
                for idx, (_, img_desc) in enumerate(image_matches):
                    img_desc = img_desc.strip()
                    if idx < len(text_matches):
                        text_content = text_matches[idx][1].strip()
                    else:
                        text_content = ""
                    
                    title = ""
                    if idx < len(title_matches):
                        title = title_matches[idx][1].strip()
                    
                    if not title:
                        title = self._extract_title(text_content, img_desc)
                    
                    if img_desc and text_content:
                        image_prompt = self._enhance_prompt(img_desc, style_prompt, title, text_content, self.use_ref_image)
                        scenes.append({
                            "scene_num": idx + 1,
                            "image_desc": img_desc,
                            "image_prompt": image_prompt,
                            "text": text_content,
                            "title": title
                        })
            else:
                image_match = re.search(r'【画面描述】(.+?)【文字', page_content, re.DOTALL)
                text_match = re.search(r'【文字内容】(.+?)$', page_content, re.DOTALL)
                
                if image_match and text_match:
                    img_desc = image_match.group(1).strip()
                    text_content = text_match.group(1).strip()
                    title = self._extract_title(text_content, img_desc)
                    image_prompt = self._enhance_prompt(img_desc, style_prompt, title, text_content, self.use_ref_image)
                    scenes.append({
                        "scene_num": 1,
                        "image_desc": img_desc,
                        "image_prompt": image_prompt,
                        "text": text_content,
                        "title": title
                    })
                else:
                    alt_image = re.search(r'画面[：:]\s*([^\n]+)', page_content)
                    alt_text = re.search(r'文字[：:]\s*([^\n]+)', page_content)
                    if alt_image and alt_text:
                        img_desc = alt_image.group(1).strip()
                        text_content = alt_text.group(1).strip()
                        title = self._extract_title(text_content, img_desc)
                        image_prompt = self._enhance_prompt(img_desc, style_prompt, title, text_content, self.use_ref_image)
                        scenes.append({
                            "scene_num": 1,
                            "image_desc": img_desc,
                            "image_prompt": image_prompt,
                            "text": text_content,
                            "title": title
                        })
            
            if scenes:
                pages.append({
                    "page_num": page_num,
                    "scenes": scenes
                })
            
            i += 2
        
        return pages
    
    def _parse_with_llm(self, script: str, style_prompt: str) -> list:
        """使用 LLM 辅助解析剧本（支持每页1-2个画面）"""
        import json
        import re as _re
        script_cleaned = _re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', script)
        
        style_text = style_prompt if style_prompt else "温暖可爱的儿童绘本风格"
        prompt = """请将以下儿童绘本剧本解析为结构化数据。每页可能有1-2个画面场景。

【重要】请严格按照以下JSON格式输出（只输出JSON，不要其他内容，不要用Markdown代码块）：
[
  {{{{
    "page_num": 1,
    "scenes": [
      {{{{
        "scene_num": 1,
        "image_desc": "第一个画面的详细描述",
        "text": "第一个场景的文字内容"
      }}}},
      {{{{
        "scene_num": 2,
        "image_desc": "第二个画面的详细描述（如果有）",
        "text": "第二个场景的文字内容（如果有）"
      }}}}
    ]
  }}}}
]

【剧本内容】
{script_cleaned}

【风格要求】
{style_text}
""".format(script_cleaned=script_cleaned, style_text=style_text)
        
        url = f"{self.api_base}/chat/completions"
        
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": prompt
                }
            ],
            "temperature": 0.1,
            "max_tokens": 4000
        }
        
        max_attempts = max(3, len(self.api_keys) * 3)
        for attempt in range(max_attempts):
            api_key = self._get_next_api_key()
            if not api_key:
                print("⚠️ LLM 辅助解析失败: 没有可用的 DeepSeek API Key")
                return []

            key_index = self.api_keys.index(api_key) if api_key in self.api_keys else "unknown"
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json"
            }

            try:
                response = requests.post(url, headers=headers, json=payload, timeout=120)
                if response.status_code in (401, 402):
                    print(f"⚠️ DeepSeek API Key #{key_index} 不可用，状态码: {response.status_code}")
                    self._disable_api_key(api_key)
                    continue
                response.raise_for_status()
                result = response.json()
            
                content = result["choices"][0]["message"]["content"]
            
                # 提取 JSON
                json_str = self._extract_json(content)
                if json_str:
                    json_str = _re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', json_str)

                    try:
                        data = json.loads(json_str)
                    except json.JSONDecodeError:
                        json_str = _re.sub(
                            r'("(?:[^"\\]|\\.)*")',
                            lambda m: m.group(0).replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t'),
                            json_str,
                            flags=_re.DOTALL
                        )
                        json_str = _re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', json_str)
                        data = json.loads(json_str)

                    pages = []
                    for item in data:
                        scenes_raw = item.get("scenes", [])
                        scenes = []
                        for scene in scenes_raw:
                            image_desc = scene.get("image_desc", "")
                            text = scene.get("text", "")
                            title = scene.get("title", "")
                            if not title:
                                title = self._extract_title(text, image_desc)
                            if image_desc and text:
                                image_prompt = self._enhance_prompt(image_desc, style_prompt, title, text, self.use_ref_image)
                                scenes.append({
                                    "scene_num": scene.get("scene_num", len(scenes) + 1),
                                    "image_desc": image_desc,
                                    "image_prompt": image_prompt,
                                    "text": text,
                                    "title": title
                                })
                        if scenes:
                            pages.append({
                                "page_num": item["page_num"],
                                "scenes": scenes
                            })

                    return pages

            except Exception as e:
                print(f"⚠️ LLM 辅助解析失败 (Key #{key_index}, 第{attempt + 1}次): {e}")
        
        return []
    
    def _enhance_prompt(self, image_desc: str, style_prompt: str, title: str = "", text: str = "", use_ref_image: bool = False) -> str:
        """增强图像描述，添加风格要求和文字嵌入（Qwen-Image 支持中文文字渲染和参考图）"""
        text_embed = ""
        if title:
            text_embed += f"画面左上角嵌入标题文字：'{title}'，"
        if text:
            text_embed += f"画面下方区域嵌入正文文字：'{text}'，"
        
        ref_image_instruction = ""
        if use_ref_image:
            ref_image_instruction = "严格参考输入图片中的人物面部特征，包括脸型轮廓、眼睛形状和大小、眉毛样式、鼻子形状、嘴巴形状、发型和发色等，生成一个卡通化的孩子角色，尽可能保留孩子的外貌特点和面部表情，但以绘本风格重新绘制。"
        
        enhanced = f"""{image_desc}。{ref_image_instruction}{text_embed}{style_prompt}。文字风格：手写卡通字体，颜色鲜艳，融入画面背景，不要遮挡主体人物，文字清晰可读，排版自然美观。"""
        return enhanced
    
    def _extract_title(self, text: str, image_desc: str) -> str:
        """智能生成不超过10字的简短标题"""
        text_clean = text.strip()
        desc_clean = image_desc.strip()
        
        if not text_clean and not desc_clean:
            return ""
        
        combined = f"{text_clean} {desc_clean}"
        
        keywords = []
        emotion_words = ["开心", "难过", "兴奋", "害怕", "勇敢", "温暖", "惊喜", "感动", "好奇", "期待"]
        action_words = ["画", "跑", "玩", "发现", "遇见", "帮助", "寻找", "学习", "冒险", "回家", "睡觉", "醒来", "出发"]
        
        for word in emotion_words:
            if word in combined:
                keywords.append(word)
                break
        
        for word in action_words:
            if word in combined:
                keywords.append(word)
                break
        
        names = []
        for name in ["小明", "小红", "小刚", "小美", "乐乐", "豆豆", "糖糖", "果果"]:
            if name in combined:
                names.append(name)
                break
        
        if not names:
            name_pattern = re.search(r'([\u4e00-\u9fa5]{2,4})的', combined)
            if name_pattern:
                names.append(name_pattern.group(1))
        
        title_parts = names + keywords
        
        if len(title_parts) >= 2:
            title = "".join(title_parts[:2])
            if len(title) <= 10:
                return title
        
        first_sentence = combined.split('。')[0].split('！')[0].split('？')[0].split('，')[0].split('；')[0]
        if len(first_sentence) <= 10:
            return first_sentence
        
        if text_clean:
            return text_clean[:10]
        
        return desc_clean[:10]
    
    def _extract_json(self, text: str) -> str:
        """从文本中提取 JSON 字符串"""
        start = text.find('[')
        end = text.rfind(']') + 1
        
        if start != -1 and end > start:
            return text[start:end]
        
        start = text.find('{')
        end = text.rfind('}') + 1
        
        if start != -1 and end > start:
            return text[start:end]
        
        return text
