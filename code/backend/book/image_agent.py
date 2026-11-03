# agents/image_agent.py
# 图像生成 Agent - 支持火山方舟 Doubao-Seedream（在线，支持中文文字渲染和图生图）和 Ovis-Image（本地）
# 支持多API Key并行调用，大幅提升生成速度

import os
import shutil
import time
import requests
import json
import threading
import concurrent.futures
from collections import deque
from http import HTTPStatus
from config import TEMP_DIR, IMAGE_SIZE_DEFAULT, IMAGE_SIZES, ARK_API_KEYS, ARK_API_BASE, ARK_MODEL, FONT_PATH, MAX_PARALLEL, ERROR_LOG_FILE, MOCK_IMAGE_GENERATION

def log_error(message):
    """简化的错误日志记录函数"""
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    log_line = f"{timestamp} | {message}\n"
    try:
        with open(ERROR_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(log_line)
        print(log_line.strip())
    except Exception as e:
        print(f"日志写入失败: {e}")


class APIKeyPool:
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._init_pool()
        return cls._instance

    def _init_pool(self):
        self.available_keys = deque()
        self.failure_counts = {}
        self.disabled_keys = set()
        self.lock = threading.Lock()
        self._reset()

    def _reset(self):
        with self.lock:
            valid_keys = []
            for i, key in enumerate(ARK_API_KEYS):
                if key and not key.startswith("your_"):
                    valid_keys.append(i)
                    self.failure_counts[i] = 0
            self.available_keys = deque(valid_keys)
            self.disabled_keys = set()
            print(f"APIKeyPool initialized: {len(valid_keys)} valid keys")

    def get_key(self):
        with self.lock:
            if not self.available_keys:
                log_error("没有可用的API Key！")
                return None
            return self.available_keys.popleft()

    def return_key(self, key_id, success):
        # success=False 仅用于「鉴权类失败」（如 401/403/无效密钥），此类失败才累计并可能永久禁用；
        # 限流/网络/超时等瞬时错误请改用 release_key，避免限流高峰把所有 Key 永久打死。
        with self.lock:
            if key_id in self.disabled_keys:
                return

            if success:
                self.failure_counts[key_id] = 0
                self.available_keys.append(key_id)
            else:
                self.failure_counts[key_id] += 1
                if self.failure_counts[key_id] >= 3:
                    self.disabled_keys.add(key_id)
                    log_error(f"{key_id}号API连续三次鉴权失败")
                    return
                self.available_keys.append(key_id)

    def release_key(self, key_id):
        # 瞬时错误（限流/网络/超时/空结果等）专用：直接放回池尾，不累计失败计数、不触发永久禁用。
        # 放到队尾相当于让其它 Key 先被取用，形成简单的软冷却，无需额外线程或计时器。
        with self.lock:
            if key_id in self.disabled_keys:
                return
            self.available_keys.append(key_id)

    def get_key_value(self, key_id):
        if 0 <= key_id < len(ARK_API_KEYS):
            return ARK_API_KEYS[key_id]
        return None

    def get_available_count(self):
        with self.lock:
            return len(self.available_keys)


class ImageAgent:
    """图像生成 Agent（使用火山方舟豆包 API）"""

    def __init__(
        self,
        ref_image_paths=None,
        ref_image_path: str = None,
        prepared_ref_image_paths=None,
        character_description: str = "",
        temp_dir: str = None,
        use_local_model=False,
        api_choice="ark",
        grid_layout="1x1",
    ):
        """
        Args:
            ref_image_paths: 用户上传的参考照片列表（推荐，多张）。
            ref_image_path: （兼容旧调用）单张参考照片路径。
            prepared_ref_image_paths: 已经卡通化的参考图，不再重复转换。
            character_description: 没有参考图时，用于自动生成卡通角色设定图的描述。
            temp_dir: 临时图像保存目录（可选，默认使用 config.TEMP_DIR）
            use_local_model: 是否使用本地 Ovis-Image 模型（支持中文文字渲染）
            api_choice: 图像生成 API 选择，"ark"（火山方舟豆包）
            grid_layout: 网格布局选项，"1x1"（1张/页）或 "2x2"（4张/页）或 "4x3"（12张/页）
        """
        self.api_key_pool = APIKeyPool()
        self.mock_generation = MOCK_IMAGE_GENERATION
        self.ark_api_base = ARK_API_BASE
        self.ark_model = ARK_MODEL
        self.api_choice = "ark"
        self.grid_layout = grid_layout
        self.image_size = IMAGE_SIZES.get(grid_layout, IMAGE_SIZE_DEFAULT)
        self.temp_dir = temp_dir if temp_dir else TEMP_DIR
        self.use_local_model = use_local_model
        self.local_model = None
        os.makedirs(self.temp_dir, exist_ok=True)
        
        self.log_file = os.path.join(self.temp_dir, "image_generation_logs.json")
        self._log_lock = threading.Lock()
        self._init_log_file()

        candidate_paths = []
        if ref_image_paths:
            if isinstance(ref_image_paths, str):
                candidate_paths = [ref_image_paths]
            else:
                candidate_paths = list(ref_image_paths)
        elif ref_image_path:
            candidate_paths = [ref_image_path]

        raw_ref_image_paths = []
        self.use_ref_image = False

        for p in candidate_paths:
            if not p or not os.path.exists(p):
                continue
            file_size = os.path.getsize(p)
            if file_size < 10 * 1024 * 1024:
                raw_ref_image_paths.append(p)
            else:
                print(f"    [ImageAgent] ⚠️  跳过（过大 {file_size / 1024 / 1024:.1f} MB，需<10MB）: {os.path.basename(p)}")

        self.ref_image_paths = (
            list(raw_ref_image_paths)
            if self.mock_generation
            else self._cartoonize_ref_images(raw_ref_image_paths)
        ) if raw_ref_image_paths else []
        prepared_paths = (
            [prepared_ref_image_paths]
            if isinstance(prepared_ref_image_paths, str)
            else list(prepared_ref_image_paths or [])
        )
        for path in prepared_paths:
            if path and os.path.isfile(path) and os.path.getsize(path) < 10 * 1024 * 1024:
                if path not in self.ref_image_paths:
                    self.ref_image_paths.append(path)

        if not self.mock_generation and not self.ref_image_paths and character_description:
            generated_path = self._generate_character_reference(character_description)
            if generated_path:
                self.ref_image_paths.append(generated_path)

        if self.ref_image_paths:
            self.use_ref_image = True
            if len(self.ref_image_paths) > 1:
                print(f"    [ImageAgent] 已加载 {len(self.ref_image_paths)} 张参考照片（已卡通化）："
                      f"{', '.join(os.path.basename(p) for p in self.ref_image_paths)}")
            else:
                p = self.ref_image_paths[0]
                print(f"    [ImageAgent] 已加载参考照片（已卡通化）："
                      f"{os.path.basename(p)} ({os.path.getsize(p) / 1024:.1f} KB)")
        else:
            self.ref_image_path = ref_image_path

        if self.use_local_model:
            self._load_local_model()
    
    def _init_log_file(self):
        if not os.path.exists(self.log_file):
            with open(self.log_file, "w", encoding="utf-8") as f:
                json.dump([], f, ensure_ascii=False, indent=2)

    def _cartoonize_ref_images(self, image_paths: list) -> list:
        """
        对参考图进行卡通化处理（使用豆包API），保留面部特征
        
        Args:
            image_paths: 原始参考图路径列表
        
        Returns:
            卡通化后的参考图路径列表
        """
        import base64
        import mimetypes
        
        cartoonized_paths = []
        
        for image_path in image_paths:
            try:
                print(f"    → 正在卡通化参考图: {os.path.basename(image_path)}")
                
                def encode_image(file_path):
                    mime_type, _ = mimetypes.guess_type(file_path)
                    if not mime_type or not mime_type.startswith("image/"):
                        return None
                    try:
                        with open(file_path, "rb") as f:
                            encoded = base64.b64encode(f.read()).decode("utf-8")
                            return f"data:{mime_type};base64,{encoded}"
                    except Exception:
                        return None
                
                encoded_image = encode_image(image_path)
                if not encoded_image:
                    print(f"    ⚠️  图片编码失败，跳过卡通化")
                    cartoonized_paths.append(image_path)
                    continue
                
                key_id = self.api_key_pool.get_key()
                if key_id is None:
                    print(f"    ⚠️  没有可用的API Key，跳过卡通化")
                    cartoonized_paths.append(image_path)
                    continue
                
                api_key = self.api_key_pool.get_key_value(key_id)
                
                cartoon_prompt = "将照片中的人物转换为可爱的卡通风格，保留人物面部特征，眼睛、鼻子、嘴巴等五官特征保持一致，使用温暖柔和的色彩，儿童绘本风格，高清插画风格，不要改变人物姿态和背景环境"
                
                payload = {
                    "model": self.ark_model,
                    "prompt": cartoon_prompt,
                    "response_format": "url",
                    "size": "1024x1024",
                    "stream": False,
                    "watermark": False,
                }
                
                if "pro" not in self.ark_model.lower():
                    payload["sequential_image_generation"] = "disabled"
                
                payload["image"] = [encoded_image]
                
                headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}"
                }
                
                response = requests.post(self.ark_api_base, json=payload, headers=headers, timeout=120)
                response.raise_for_status()
                result = response.json()
                
                cartoon_url = None
                if "data" in result:
                    data = result["data"]
                    if isinstance(data, list) and len(data) > 0:
                        if "url" in data[0]:
                            cartoon_url = data[0]["url"]
                    elif isinstance(data, dict) and "images" in data:
                        images = data["images"]
                        if images and len(images) > 0:
                            cartoon_url = images[0]
                
                if cartoon_url:
                    file_name = os.path.splitext(os.path.basename(image_path))[0]
                    cartoon_path = os.path.join(self.temp_dir, f"{file_name}_cartoon.png")
                    
                    cartoon_response = requests.get(cartoon_url, timeout=60)
                    cartoon_response.raise_for_status()
                    with open(cartoon_path, "wb") as f:
                        f.write(cartoon_response.content)
                    
                    print(f"    ✅ 卡通化完成: {os.path.basename(cartoon_path)}")
                    cartoonized_paths.append(cartoon_path)
                    self.api_key_pool.return_key(key_id, True)
                else:
                    print(f"    ⚠️  卡通化返回为空，使用原图")
                    cartoonized_paths.append(image_path)
                    # 空结果属于非鉴权错误，仅释放不计入永久禁用
                    self.api_key_pool.release_key(key_id)

            except Exception as e:
                print(f"    ⚠️  卡通化失败: {e}，使用原图")
                cartoonized_paths.append(image_path)
                if 'key_id' in locals() and key_id is not None:
                    # 网络/超时等瞬时异常，仅释放不计入永久禁用
                    self.api_key_pool.release_key(key_id)
        
        return cartoonized_paths

    def _generate_character_reference(self, character_description: str):
        """没有照片时先生成一张可复用的卡通角色设定图。"""
        prompt = (
            "儿童绘本角色设定图，单个儿童角色，"
            f"{character_description}。"
            "正面自然站立，全身完整入镜，五官清晰，服装简洁，"
            "温暖可爱的卡通插画风格，柔和明亮配色，纯浅色背景，"
            "角色设计稳定、便于后续连续画面保持一致，不要文字，不要其他人物。"
        )
        # 角色设定图是没有上传照片时的必经步骤。过去这里只试一个 Key，
        # 导致第一个 Key 暂时不可用时整个绘本任务立即失败。这里在同一任务中
        # 轮换当前池内的所有 Key，且不在日志中泄露密钥内容。
        key_attempts = self.api_key_pool.get_available_count()
        if key_attempts < 1:
            log_error("卡通主角参考图生成失败：没有可用的 ARK API Key")
            return None

        for attempt in range(1, key_attempts + 1):
            key_id = self.api_key_pool.get_key()
            if key_id is None:
                break
            api_key = self.api_key_pool.get_key_value(key_id)
            succeeded = False
            key_released = False
            image_url = None
            try:
                print(f"    → 未上传照片，正在自动设计卡通主角（Key #{key_id}，第 {attempt}/{key_attempts} 次）...")
                image_url = self._try_generate(
                    prompt,
                    scene_num=0,
                    api_key=api_key,
                    key_id=key_id,
                )
                if not image_url or image_url in ("RATE_LIMITED", "AUTH_FAILED"):
                    reason = image_url or "empty response"
                    print(f"    ⚠️  卡通主角设计未成功（Key #{key_id}）：{reason}")
                    if image_url == "AUTH_FAILED":
                        self.api_key_pool.return_key(key_id, False)
                    else:
                        self.api_key_pool.release_key(key_id)
                    key_released = True
                    continue

                target_path = os.path.join(self.temp_dir, "generated_character_cartoon.png")
                if os.path.isfile(image_url):
                    shutil.copy2(image_url, target_path)
                else:
                    response = requests.get(image_url, timeout=60)
                    response.raise_for_status()
                    with open(target_path, "wb") as target:
                        target.write(response.content)
                succeeded = True
                print(f"    ✅ 卡通主角设计完成: {os.path.basename(target_path)}")
                return target_path
            except Exception as exc:
                print(f"    ⚠️  卡通主角设计失败（Key #{key_id}）：{exc}")
            finally:
                # Key 在上面的失败分支已归还，避免重复入队。
                if succeeded:
                    self.api_key_pool.return_key(key_id, True)
                elif not key_released:
                    self.api_key_pool.release_key(key_id)

        log_error(f"卡通主角参考图生成失败：已尝试 {key_attempts} 个 ARK API Key")
        return None
    
    def _log_request(self, scene_num, prompt, attempt, api_type, status, error=None, response=None, elapsed_time=None, status_code=None, key_id=None):
        log_entry = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "scene_num": scene_num,
            "attempt": attempt,
            "api_type": api_type,
            "status": status,
            "status_code": status_code,
            "api_key_id": key_id,
            "image_size": self.image_size,
            "grid_layout": self.grid_layout,
            "prompt_length": len(prompt),
            "prompt_preview": prompt[:150] + "..." if len(prompt) > 150 else prompt,
            "elapsed_time": elapsed_time,
            "error": str(error) if error else None,
            "response": str(response)[:1000] if response else None,
            "ref_image_count": len(self.ref_image_paths) if hasattr(self, 'ref_image_paths') else 0
        }
        
        try:
            with self._log_lock:
                with open(self.log_file, "r", encoding="utf-8") as f:
                    logs = json.load(f)
                logs.append(log_entry)
                tmp_path = f"{self.log_file}.{os.getpid()}.{threading.get_ident()}.tmp"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(logs, f, ensure_ascii=False, indent=2)
                os.replace(tmp_path, self.log_file)
        except Exception as e:
            print(f"    ⚠️  写入日志失败: {e}")

    def _load_local_model(self):
        """加载本地 Ovis-Image 模型"""
        try:
            import torch
            from diffusers import OvisImagePipeline
            print("    [ImageAgent] 🚀 正在加载 Ovis-Image 本地模型...")
            model_id = "AIDC-AI/Ovis-Image-7B"

            self.local_model = OvisImagePipeline.from_pretrained(
                model_id,
                torch_dtype=torch.float16,
                use_safetensors=True,
            )

            self.local_model = self.local_model.to("cuda")

            if hasattr(self.local_model, 'enable_model_cpu_offload'):
                self.local_model.enable_model_cpu_offload()

            print("    [ImageAgent] ✅ Ovis-Image 模型加载成功！")
        except Exception as e:
            print(f"    [ImageAgent] ⚠️  加载本地模型失败: {e}")
            print("    → 将回退到通义万相在线API")
            self.use_local_model = False
            self.local_model = None

    def generate(self, pages: list, progress_callback=None) -> list:
        """
        批量生成图像（支持每页1-2个画面）
        支持多API Key并行调用，大幅提升生成速度

        Args:
            pages: 包含 scenes 的页面列表，每个 scene 有 image_prompt
            progress_callback: 可选回调，fn(done, total, page_num)

        Returns:
            包含图像 URL 的页面列表
        """
        result_pages = []
        success_count = 0
        total_count = 0

        for page in pages:
            if "scenes" in page:
                total_count += len(page["scenes"])
            elif "image_prompt" in page:
                total_count += 1

        if self.use_local_model:
            model_name = "Ovis-Image（本地）"
        else:
            model_name = "Doubao-Seedream（火山方舟豆包）"

        parallel_count = min(MAX_PARALLEL, self.api_key_pool.get_available_count())
        print(f"\n🎨 开始生成 {total_count} 张图像（使用 {model_name}，并行数: {parallel_count}）...")
        print("-" * 50)

        tasks = []
        index = 1
        for i, page in enumerate(pages):
            page_num = page.get("page_num", i + 1)

            if "scenes" in page:
                for scene_idx, scene in enumerate(page["scenes"]):
                    tasks.append({
                        "index": index,
                        "filename": f"{index:03d}.png",
                        "page_num": page_num,
                        "scene_num": scene["scene_num"],
                        "image_prompt": scene["image_prompt"],
                        "image_desc": scene.get("image_desc", ""),
                        "text": scene.get("text", ""),
                        "existing_local_image_path": scene.get("local_image_path", ""),
                        "is_placeholder": scene.get("is_placeholder", False)
                    })
                    index += 1
            elif "image_prompt" in page:
                tasks.append({
                    "index": index,
                    "filename": f"{index:03d}.png",
                    "page_num": page_num,
                    "scene_num": 0,
                    "image_prompt": page["image_prompt"],
                    "image_desc": page.get("image_desc", ""),
                    "text": page.get("text", ""),
                    "existing_local_image_path": page.get("local_image_path", ""),
                    "is_placeholder": page.get("is_placeholder", False)
                })
                index += 1

        results = self._generate_parallel(tasks, progress_callback, total_count)

        for result in results:
            # 占位图不算真正成功
            if result["local_image_path"] and not result.get("is_placeholder"):
                success_count += 1

        page_map = {}
        page_modes = {
            page.get("page_num", index + 1): "scenes" in page
            for index, page in enumerate(pages)
        }
        for result in results:
            page_num = result["page_num"]
            if page_modes.get(page_num, False):
                page_map.setdefault(page_num, {"page_num": page_num, "scenes": []})
                page_map[page_num]["scenes"].append({
                    "scene_num": result["scene_num"],
                    "image_desc": result["image_desc"],
                    "image_prompt": result["image_prompt"],
                    "text": result["text"],
                    "image_url": result["image_url"],
                    "local_image_path": result["local_image_path"],
                    "is_placeholder": result.get("is_placeholder", False)
                })
            else:
                page_map[page_num] = {
                    "page_num": page_num,
                    "image_desc": result["image_desc"],
                    "image_prompt": result["image_prompt"],
                    "text": result["text"],
                    "image_url": result["image_url"],
                    "local_image_path": result["local_image_path"],
                    "is_placeholder": result.get("is_placeholder", False)
                }

        result_pages = sorted(page_map.values(), key=lambda p: p["page_num"])

        print("-" * 50)
        print(f"✅ 图像生成完成：{success_count}/{total_count} 张成功")
        return result_pages

    def _extract_user_info(self):
        """从temp_dir路径中提取用户信息，格式：张三-202607202205"""
        try:
            parts = self.temp_dir.replace('\\', '/').split('/')
            for i, part in enumerate(parts):
                if part == 'data':
                    if i + 1 < len(parts):
                        return parts[i + 1]
            return "未知用户"
        except (AttributeError, TypeError, IndexError):
            return "未知用户"

    def _validate_image_file(self, path: str):
        """Validate that a generated file is a real, correctly sized, non-blank image."""
        if not path or not os.path.isfile(path):
            return False, "文件不存在"
        try:
            from PIL import Image, ImageStat

            with Image.open(path) as image:
                image.verify()
            with Image.open(path) as image:
                expected = None
                if self.image_size and "x" in self.image_size.lower():
                    width, height = self.image_size.lower().split("x", 1)
                    expected = (int(width), int(height))
                if expected and image.size != expected:
                    return False, f"尺寸错误：{image.size}，期望 {expected}"
                sample = image.convert("RGB")
                sample.thumbnail((96, 96))
                deviation = max(ImageStat.Stat(sample).stddev)
                if deviation < 1.0:
                    return False, "图片为空白或几乎没有内容"
            return True, ""
        except Exception as exc:
            return False, f"图片文件无效：{exc}"

    def _generate_parallel(self, tasks: list, progress_callback=None, total_count: int = 0):
        """
        并行生成图像
        """
        results = []
        done_count = 0
        done_count_lock = threading.Lock()
        user_info = self._extract_user_info()

        def _process_task(task):
            nonlocal done_count

            print(f"  正在生成第 {task['page_num']} 页 画面{task.get('scene_num', '')}...")

            existing_path = task.get("existing_local_image_path", "")
            # 若检查点记录该图为占位图片，则不复用，强制重新生成（占位图不是有效图片）
            if task.get("is_placeholder"):
                existing_path = ""
            deterministic_path = os.path.join(self.temp_dir, task["filename"])
            if not existing_path and os.path.isfile(deterministic_path):
                existing_path = deterministic_path
            if existing_path and os.path.isfile(existing_path):
                valid, reason = self._validate_image_file(existing_path)
                if not valid:
                    print(f"    ⚠️ 已有图片校验失败，重新生成：{reason}")
                    existing_path = ""
                else:
                    print(f"    ♻️ 复用已生成图片: {os.path.basename(existing_path)}")
                    with done_count_lock:
                        done_count += 1
                        if progress_callback:
                            progress_callback(done_count, total_count, task["page_num"])
                    return {
                        "index": task["index"],
                        "filename": task["filename"],
                        "page_num": task["page_num"],
                        "scene_num": task.get("scene_num", 0),
                        "image_prompt": task["image_prompt"],
                        "image_desc": task.get("image_desc", ""),
                        "text": task.get("text", ""),
                        "image_url": "",
                        "local_image_path": existing_path,
                        "is_placeholder": False,
                    }

            max_retries = 3
            success = False
            image_url = None
            local_path = None
            last_key_id = None
            is_placeholder = False

            for attempt in range(max_retries):
                key_id = self.api_key_pool.get_key()
                last_key_id = key_id
                if key_id is None:
                    print(f"    ⚠️  没有可用的API Key，等待重试...")
                    time.sleep(5)
                    continue

                api_key = self.api_key_pool.get_key_value(key_id)

                try:
                    image_url = self._try_generate(task["image_prompt"], task.get("scene_num", task["page_num"]), api_key, key_id)

                    if image_url and image_url not in ("RATE_LIMITED", "AUTH_FAILED"):
                        save_path = None
                        if image_url.startswith("http"):
                            save_path = os.path.join(self.temp_dir, task["filename"])
                            response = requests.get(image_url, timeout=60)
                            response.raise_for_status()
                            with open(save_path, "wb") as f:
                                f.write(response.content)
                            local_path = save_path
                            print(f"    ✅ [API_{key_id}] 图像生成并保存成功: {task['filename']}")
                        else:
                            local_path = image_url
                        valid, reason = self._validate_image_file(local_path)
                        if not valid:
                            print(f"    ⚠️ 图像基础校验失败，准备重试：{reason}")
                            log_error(f"{user_info}-{task['filename']}图片校验失败：{reason}")
                            if local_path and local_path == save_path and os.path.isfile(local_path):
                                os.remove(local_path)
                            local_path = None
                            self.api_key_pool.release_key(key_id)
                            time.sleep(1)
                            continue
                        success = True
                        break
                    elif image_url == "RATE_LIMITED":
                        log_error(f"{key_id}号API触发限流")
                        # 限流为瞬时错误：仅释放不计入永久禁用，避免限流高峰打死所有 Key
                        self.api_key_pool.release_key(key_id)
                        time.sleep(10)
                    elif image_url == "AUTH_FAILED":
                        log_error(f"{key_id}号API鉴权失败")
                        # 只有鉴权类失败才计入永久禁用计数
                        self.api_key_pool.return_key(key_id, False)
                        time.sleep(1)
                    else:
                        # 空结果等非鉴权错误按瞬时处理，仅释放不禁用
                        self.api_key_pool.release_key(key_id)
                        time.sleep(3)
                except Exception as e:
                    log_error(f"{key_id}号API请求异常: {type(e).__name__}: {e}")
                    # 网络/超时等瞬时异常：仅释放不计入永久禁用
                    self.api_key_pool.release_key(key_id)
                    time.sleep(3)

            if success and last_key_id is not None:
                self.api_key_pool.return_key(last_key_id, True)
            else:
                print(f"    ❌ 图像生成失败（已重试 {max_retries} 次），生成占位图片...")
                log_error(f"{user_info}-{task['filename']}连续三次生成失败")
                local_path = self._create_placeholder_image(task.get("text", ""), task.get("scene_num", task["page_num"]))
                # 标记该结果为占位图片，供下游区分（真图为 False，占位图为 True）
                is_placeholder = True

            with done_count_lock:
                done_count += 1
                if progress_callback:
                    progress_callback(done_count, total_count, task["page_num"])

            return {
                "index": task["index"],
                "filename": task["filename"],
                "page_num": task["page_num"],
                "scene_num": task.get("scene_num", 0),
                "image_prompt": task["image_prompt"],
                "image_desc": task.get("image_desc", ""),
                "text": task.get("text", ""),
                "image_url": image_url,
                "local_image_path": local_path,
                "is_placeholder": is_placeholder
            }

        parallel_count = min(MAX_PARALLEL, self.api_key_pool.get_available_count())

        if parallel_count > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=parallel_count) as executor:
                futures = {executor.submit(_process_task, task): task for task in tasks}
                for future in concurrent.futures.as_completed(futures):
                    try:
                        results.append(future.result())
                    except Exception as exc:
                        task = futures[future]
                        log_error(
                            f"{user_info}-任务执行异常: {type(exc).__name__}: {exc}"
                        )
                        results.append({
                            **task,
                            "image_url": "",
                            "local_image_path": self._create_placeholder_image(
                                task.get("text", ""),
                                task.get("scene_num", task.get("page_num", 0)),
                            ),
                            "is_placeholder": True,
                            "generation_error": str(exc),
                        })
        else:
            for task in tasks:
                results.append(_process_task(task))

        results.sort(key=lambda r: r["index"])
        return results

    def _create_placeholder_image(self, text: str, scene_num: int = 0) -> str:
        """
        当图像生成失败时，生成一个占位图片（浅色背景+场景文字）
        """
        try:
            from PIL import Image, ImageDraw, ImageFont
            
            w, h = 2048, 1920
            if self.image_size and "x" in self.image_size:
                w_str, h_str = self.image_size.lower().split("x", 1)
                w, h = int(w_str), int(h_str)
            
            img = Image.new('RGB', (w, h), color=(248, 245, 250))
            draw = ImageDraw.Draw(img)
            
            font_size = max(32, min(64, int(w / 50)))
            try:
                font = ImageFont.truetype(FONT_PATH, font_size)
            except (OSError, IOError):
                # 字体文件缺失或损坏时回落到默认字体，不影响占位图生成
                font = ImageFont.load_default()
            
            draw.text((w * 0.05, h * 0.35), f"场景 {scene_num}", font=font, fill=(100, 100, 100))
            
            lines = []
            line = ""
            max_chars_per_line = max(10, int(w / (font_size * 1.2)))
            for char in text[:150]:
                line += char
                if len(line) >= max_chars_per_line or char in ['，', '。', '！', '？']:
                    lines.append(line)
                    line = ""
            if line:
                lines.append(line)
            
            y = h * 0.45
            line_spacing = font_size * 1.4
            for line in lines[:10]:
                draw.text((w * 0.05, y), line, font=font, fill=(50, 50, 50))
                y += line_spacing
            
            draw.text((w * 0.05, y + font_size), "（图像生成失败，显示文本内容）", font=font, fill=(150, 150, 150))
            
            timestamp = int(time.time())
            filename = f"placeholder_{scene_num}_{timestamp}.png"
            save_path = os.path.join(self.temp_dir, filename)
            img.save(save_path)
            
            print(f"    → 生成占位图片: {filename}")
            return save_path
        except Exception as e:
            print(f"    ⚠️  生成占位图片失败: {e}")
            return None

    def _try_generate(self, prompt: str, scene_num: int = 0, api_key=None, key_id=None) -> str:
        """
        尝试生成图像，支持多次重试和简化 prompt 策略
        
        Args:
            prompt: 提示词
            scene_num: 场景编号
            api_key: API密钥（可选，用于并行模式）
            key_id: API密钥编号（可选，用于日志记录）
        
        Returns:
            图像URL或本地路径，失败返回None或"RATE_LIMITED"
        """
        if not api_key or api_key.startswith("your_"):
            print(f"    ⚠️  火山方舟 API 密钥未配置")
            self._log_request(scene_num, prompt, 0, "ark", "NO_API_KEY", key_id=key_id)
            return None
        
        current_prompt = prompt
        
        start_time = time.time()
        
        api_type = "local" if (self.use_local_model and self.local_model) else "ark"
        
        try:
            if self.use_local_model and self.local_model:
                result = self._generate_with_local_model(current_prompt)
            else:
                result = self._generate_with_ark(current_prompt, api_key)

            elapsed_time = round(time.time() - start_time, 2)
            
            if result and result not in ("RATE_LIMITED", "AUTH_FAILED"):
                print(f"    ✅ 图像生成成功 (耗时 {elapsed_time}s)")
                self._log_request(scene_num, current_prompt, 1, api_type,
                                 "SUCCESS", elapsed_time=elapsed_time, key_id=key_id)
                return result
            elif result == "RATE_LIMITED":
                print(f"    ⚠️  频率限制")
                self._log_request(scene_num, current_prompt, 1, api_type,
                                 "RATE_LIMITED", elapsed_time=elapsed_time, key_id=key_id)
                return "RATE_LIMITED"
            elif result == "AUTH_FAILED":
                print(f"    ⚠️  API 鉴权失败")
                self._log_request(scene_num, current_prompt, 1, api_type,
                                 "AUTH_FAILED", elapsed_time=elapsed_time, key_id=key_id)
                return "AUTH_FAILED"
            else:
                print(f"    ⚠️  图像为空")
                self._log_request(scene_num, current_prompt, 1, api_type, 
                                 "EMPTY_RESULT", elapsed_time=elapsed_time, key_id=key_id)
                return None
        except Exception as e:
            elapsed_time = round(time.time() - start_time, 2)
            print(f"    ⚠️  图像生成异常：{e}")
            self._log_request(scene_num, current_prompt, 1, api_type, 
                             "EXCEPTION", error=e, elapsed_time=elapsed_time, key_id=key_id)
            return None

    def _generate_with_local_model(self, prompt: str) -> str:
        """
        使用本地 Ovis-Image 模型生成图像（支持中文文字渲染）
        """
        import torch
        from PIL import Image

        try:
            print(f"    → 使用 Ovis-Image 生成图像...")

            width, height = 1024, 1024
            if self.image_size and "x" in self.image_size:
                w, h = self.image_size.lower().split("x", 1)
                width, height = int(w), int(h)

            image = self.local_model(
                prompt=prompt,
                width=width,
                height=height,
                num_inference_steps=30,
                guidance_scale=7.5,
            ).images[0]

            timestamp = int(time.time())
            filename = f"local_gen_{timestamp}.png"
            save_path = os.path.join(self.temp_dir, filename)
            image.save(save_path)

            print(f"    ✅ 本地生成成功: {filename}")
            return save_path

        except Exception as e:
            print(f"    ⚠️  本地模型生成失败: {e}")
            return None

    def _generate_with_ark(self, prompt: str, api_key=None) -> str:
        """
        使用火山方舟 Doubao-Seedream API 生成图像（支持中文文字渲染和图生图）。
        
        Args:
            prompt: 提示词
            api_key: API密钥（可选，用于并行模式）
        """
        import base64
        import mimetypes

        def encode_image(file_path):
            mime_type, _ = mimetypes.guess_type(file_path)
            if not mime_type or not mime_type.startswith("image/"):
                return None
            try:
                with open(file_path, "rb") as f:
                    encoded = base64.b64encode(f.read()).decode("utf-8")
                    return f"data:{mime_type};base64,{encoded}"
            except Exception:
                return None

        payload = {
            "model": self.ark_model,
            "prompt": prompt,
            "response_format": "url",
            "size": self.image_size,
            "stream": False,
            "watermark": False,
        }
        
        if "pro" not in self.ark_model.lower():
            payload["sequential_image_generation"] = "disabled"

        if self.use_ref_image and self.ref_image_paths:
            images = []
            for ref_path in self.ref_image_paths[:2]:
                encoded_image = encode_image(ref_path)
                if encoded_image:
                    images.append(encoded_image)
                    print(f"    → 使用参考图: {os.path.basename(ref_path)}")
            if images:
                payload["image"] = images

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}"
        }

        try:
            response = requests.post(self.ark_api_base, json=payload, headers=headers, timeout=120)
            response.raise_for_status()
            result = response.json()

            if "data" in result:
                data = result["data"]
                if isinstance(data, list) and len(data) > 0:
                    if "url" in data[0]:
                        return data[0]["url"]
                elif isinstance(data, dict) and "images" in data:
                    images = data["images"]
                    if images and len(images) > 0:
                        return images[0]
            elif "error" in result:
                error_msg = result["error"].get("message", "")
                error_code = result["error"].get("code", "")
                if "RateQuota" in error_msg or "Throttling" in error_msg or "429" in error_msg:
                    return "RATE_LIMITED"
                # 鉴权类错误（401/403/无效密钥）单独标记，只有这类才计入 Key 永久禁用
                _auth_flags = ("Unauthorized", "Forbidden", "AuthenticationError", "InvalidApiKey",
                               "invalid api key", "authentication", "401", "403")
                if any(f in str(error_code) for f in _auth_flags) or any(f in error_msg for f in _auth_flags):
                    return "AUTH_FAILED"
                print(f"    ⚠️  API 调用失败：code={error_code}, message={error_msg}")
                print(f"    → 请求参数: model={self.ark_model}, size={self.image_size}, prompt_len={len(prompt)}, ref_images={len(self.ref_image_paths) if self.use_ref_image else 0}")
                return None

            print(f"    ⚠️  API 返回成功，但没有图像 URL：{result}")
            return None

        except requests.exceptions.RequestException as e:
            error_msg = str(e)
            response = getattr(e, "response", None)
            if response is not None:
                # 方舟的错误体包含模型权限、余额、参数等真正的定位信息；只记录
                # 状态码和正文，不记录 Authorization 请求头或 API Key。
                body = response.text[:1000].replace("\n", " ")
                print(f"    ⚠️  ARK 请求失败：status={response.status_code}, body={body}")
            if "429" in error_msg or "RateLimit" in error_msg:
                return "RATE_LIMITED"
            # 鉴权失败（401/403）单独标记，仅这类错误计入 Key 永久禁用
            if "401" in error_msg or "403" in error_msg or "Unauthorized" in error_msg or "Forbidden" in error_msg:
                return "AUTH_FAILED"
            print(f"    ⚠️  API 请求异常：{e}")
            print(f"    → 请求参数: model={self.ark_model}, size={self.image_size}, prompt_len={len(prompt)}, ref_images={len(self.ref_image_paths) if self.use_ref_image else 0}")
            return None



    def _download_image(self, image_url: str, page_num: int, scene_idx: int = None) -> str:
        """下载图像并保存到本地"""
        if scene_idx is not None:
            filename = f"p{page_num}_scene{scene_idx}.png"
        else:
            filename = f"p{page_num}.png"

        save_path = os.path.join(self.temp_dir, filename)

        response = requests.get(image_url, timeout=60)
        response.raise_for_status()

        with open(save_path, "wb") as f:
            f.write(response.content)

        print(f"    ✅ 已保存: {filename}")
        return save_path
