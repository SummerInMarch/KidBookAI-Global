# generate_book.py
# ============================================
# 儿童绘本生成器 - 主程序入口
# 技术栈：DeepSeek + 豆包(火山方舟)
# ============================================

import sys
import os
import time
import uuid
import json
import shutil
import re

# 添加项目根目录到路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from book import ScriptAgent, StoryboardAgent, ImageAgent
from book import PDFGenerator
from config import BASE_DIR, DATA_DIR
from book.education import validate_education_script


def _load_checkpoint(path: str) -> dict:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as source:
            return json.load(source)
    except (OSError, ValueError):
        return {}


def _save_checkpoint(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp_path = f"{path}.{os.getpid()}.tmp"
    with open(temp_path, "w", encoding="utf-8") as target:
        json.dump(data, target, ensure_ascii=False, indent=2)
    os.replace(temp_path, path)


def _extract_generated_book_title(script: str) -> str:
    """提取 DeepSeek 在剧本首行返回的整本绘本标题。"""
    match = re.search(r"^\s*【绘本标题】\s*(.+?)\s*$", str(script or ""), re.MULTILINE)
    if not match:
        return ""
    title = re.sub(r"\s+", "", match.group(1))
    title = title.strip("《》〈〉“”\"'`，,。.!！?？:：;；")
    return title[:60]


def _checkpoint_has_placeholder(checkpoint: dict) -> bool:
    """检查点里是否存在占位图片（占位图说明上次并未真正成功出图）。"""
    for p in checkpoint.get("pages_with_images") or []:
        if "scenes" in p:
            for scene in p["scenes"]:
                if scene.get("is_placeholder"):
                    return True
        elif p.get("is_placeholder"):
            return True
    return False


def _update_web_progress(task_id: str, progress: int, step: str, **extra):
    """更新网页任务状态（仅当传入 task_id 时生效）"""
    if not task_id:
        return
    try:
        import json, os, threading
        from config import DATA_DIR
        status_dir = os.path.join(DATA_DIR, "output", "tasks")
        os.makedirs(status_dir, exist_ok=True)
        status = {
            "task_id": task_id,
            "status": "running",
            "progress": progress,
            "step": step,
        }
        status.update(extra)
        path = os.path.join(status_dir, f"{task_id}.json")
        tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(status, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception as e:
        print(f"⚠️ 任务状态写入失败: {e}")


def _safe_dir_name(value: str, fallback: str = "book") -> str:
    """把用户输入压成安全的单级目录名，保留中文但去掉路径字符。"""
    import re

    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", (value or "").strip())
    cleaned = cleaned.strip(" ._")
    return (cleaned or fallback)[:50]


def _fill_scenes(pages: list, target_count: int, style_prompt: str) -> list:
    """
    补齐场景数量到目标数量
    
    Args:
        pages: 当前分镜页面列表
        target_count: 目标场景数量
        style_prompt: 风格提示词
    
    Returns:
        补齐后的页面列表
    """
    from book.storyboard_agent import StoryboardAgent
    
    storyboard_agent = StoryboardAgent()
    current_scene = 0
    
    for page in pages:
        if "scenes" in page:
            current_scene += len(page["scenes"])
        else:
            current_scene += 1
    
    needed = target_count - current_scene
    if needed <= 0:
        return pages
    
    print(f"   需要补齐 {needed} 个场景")
    
    # 创建新的场景
    new_scenes = []
    for i in range(needed):
        scene_num = current_scene + i + 1
        
        # 生成补齐场景的描述（使用更具体的描述）
        image_desc = f"温馨的儿童绘本场景，第{scene_num}个画面，温暖可爱的风格，柔和的色彩，适合儿童阅读"
        text = f"故事继续发展，充满欢乐与想象..."
        
        image_prompt = storyboard_agent._enhance_prompt(
            image_desc, style_prompt, 
            title=f"场景{scene_num}", 
            text=text,
            use_ref_image=False
        )
        
        new_scenes.append({
            "scene_num": scene_num,
            "image_desc": image_desc,
            "image_prompt": image_prompt,
            "text": text,
            "title": f"场景{scene_num}"
        })
    
    # 将新场景添加到现有页面或创建新页面
    if pages:
        last_page = pages[-1]
        if "scenes" in last_page:
            last_page["scenes"].extend(new_scenes)
        else:
            # 将旧格式页面转换为场景格式
            old_scene = {
                "scene_num": current_scene - needed,
                "image_desc": last_page.get("image_desc", ""),
                "image_prompt": last_page.get("image_prompt", ""),
                "text": last_page.get("text", ""),
                "title": last_page.get("title", "")
            }
            last_page["scenes"] = [old_scene] + new_scenes
            last_page.pop("image_desc", None)
            last_page.pop("image_prompt", None)
            last_page.pop("text", None)
            last_page.pop("title", None)
    else:
        pages.append({
            "page_num": 1,
            "scenes": new_scenes
        })
    
    return pages


def _scenes_from_pages(pages: list) -> list:
    """Flatten the storyboard while keeping its original scene order."""
    scenes = []
    for page in pages:
        if not isinstance(page, dict):
            continue
        page_scenes = page.get("scenes")
        if isinstance(page_scenes, list):
            scenes.extend(scene for scene in page_scenes if isinstance(scene, dict))
        else:
            scenes.append(page)
    return scenes


class IncompleteImageGenerationError(RuntimeError):
    """Raised when a book still contains missing or placeholder illustrations."""


def _image_generation_stats(pages: list, expected_total: int) -> dict:
    """Summarize real, placeholder, and missing illustration results."""
    scenes = _scenes_from_pages(pages)
    result_total = len(scenes)
    placeholder_count = sum(bool(scene.get("is_placeholder")) for scene in scenes)
    image_success = sum(
        bool(scene.get("local_image_path")) and not scene.get("is_placeholder")
        for scene in scenes
    )
    expected_total = max(0, int(expected_total))
    return {
        "image_success": image_success,
        "image_total": expected_total,
        "image_result_total": result_total,
        "placeholder_count": placeholder_count,
        "complete": (
            expected_total > 0
            and result_total == expected_total
            and image_success == expected_total
            and placeholder_count == 0
        ),
    }


def _require_complete_image_generation(stats: dict) -> None:
    """Stop completion when any paid page lacks a real generated illustration."""
    if stats.get("complete"):
        return
    success = int(stats.get("image_success", 0))
    expected = int(stats.get("image_total", 0))
    placeholders = int(stats.get("placeholder_count", 0))
    returned = int(stats.get("image_result_total", 0))
    raise IncompleteImageGenerationError(
        f"插画未完整生成：成功 {success}/{expected}，占位图 {placeholders}，返回结果 {returned}/{expected}"
    )


def _write_storyboard_artifacts(session_dir: str, pages: list, issues: list) -> tuple[str, str]:
    """Persist the exact storyboard and its validation result before images are requested."""
    storyboard_file = os.path.join(session_dir, "02_storyboard.txt")
    validation_file = os.path.join(session_dir, "02_storyboard_validation.json")

    with open(storyboard_file, "w", encoding="utf-8") as f:
        for p in pages:
            if not isinstance(p, dict):
                f.write(f"\n{'=' * 50}\n【页面数据错误】\n{p!r}\n")
                continue
            f.write(f"\n{'=' * 50}\n")
            f.write(f"第 {p.get('page_num', '?')} 页\n")
            f.write(f"{'=' * 50}\n")
            scenes = p.get("scenes") if isinstance(p.get("scenes"), list) else [p]
            for scene_index, scene in enumerate(scenes, start=1):
                if len(scenes) > 1:
                    f.write(f"\n--- 场景 {scene_index} ---\n")
                if not isinstance(scene, dict):
                    f.write(f"【分镜数据错误】\n{scene!r}\n")
                    continue
                f.write(f"【画面描述】\n{scene.get('image_desc', '')}\n\n")
                f.write(f"【图像Prompt】\n{scene.get('image_prompt', '')}\n\n")
                f.write(f"【文字内容】\n{scene.get('text', '')}\n")

    report = {
        "valid": not issues,
        "issue_count": len(issues),
        "issues": issues,
        "page_count": len(pages),
        "scene_count": len(_scenes_from_pages(pages)),
    }
    with open(validation_file, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return storyboard_file, validation_file


def _save_reader_webp(source_path: str, destination_path: str) -> bool:
    """Create a compact reader copy without changing the print-quality original."""
    try:
        from PIL import Image, ImageOps

        with Image.open(source_path) as source:
            image = ImageOps.exif_transpose(source)
            # A reader never displays a larger raster than this.  Keeping the
            # original separately preserves PDF and print quality.
            image.thumbnail((1440, 1920), Image.Resampling.LANCZOS)
            if image.mode not in {"RGB", "RGBA"}:
                image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
            image.save(destination_path, "WEBP", quality=80, method=6)
        return True
    except Exception as exc:
        # Reader delivery can safely fall back to the original image.  A WebP
        # conversion failure must never fail the completed book.
        print(f"⚠️ 阅读版图片压缩失败，将回退原图: {source_path} ({exc})")
        return False


def _retain_reader_page_images(pages: list, page_dir: str, reader_page_dir: str) -> list:
    """Persist originals plus compact WebP copies before temporary files are removed."""
    os.makedirs(page_dir, exist_ok=True)
    os.makedirs(reader_page_dir, exist_ok=True)
    retained_paths = []
    for index, scene in enumerate(_scenes_from_pages(pages), start=1):
        source_path = str(scene.get("local_image_path") or "")
        if not source_path or not os.path.isfile(source_path):
            raise RuntimeError(f"第 {index} 页原图不存在，无法保存阅读页")
        extension = os.path.splitext(source_path)[1].lower() or ".png"
        destination = os.path.join(page_dir, f"page-{index:04d}{extension}")
        if os.path.abspath(source_path) != os.path.abspath(destination):
            shutil.copy2(source_path, destination)
        scene["local_image_path"] = destination
        reader_destination = os.path.join(reader_page_dir, f"page-{index:04d}.webp")
        if _save_reader_webp(destination, reader_destination):
            scene["reader_image_path"] = reader_destination
        else:
            scene.pop("reader_image_path", None)
        retained_paths.append(destination)
    if not retained_paths:
        raise RuntimeError("没有可保存的绘本原图")
    return retained_paths


def generate_pdf_from_checkpoint(task_id: str, book_title: str = "", grid_layout: str = "1x1") -> str:
    """Create a downloadable PDF from the retained original page images."""
    safe_task_id = _safe_dir_name(task_id, "")
    if safe_task_id != task_id:
        raise ValueError("非法任务ID")
    user_dir = os.path.join(DATA_DIR, task_id)
    checkpoint_path = os.path.join(user_dir, "sessions", "checkpoint.json")
    checkpoint = _load_checkpoint(checkpoint_path)
    scenes = _scenes_from_pages(checkpoint.get("pages_with_images") or [])
    if not scenes:
        raise RuntimeError("绘本原图不存在，无法合成 PDF")
    for index, scene in enumerate(scenes, start=1):
        if not os.path.isfile(str(scene.get("local_image_path") or "")):
            raise RuntimeError(f"第 {index} 页原图不存在，无法合成 PDF")

    title = str(book_title or checkpoint.get("book_title") or "绘本").strip() or "绘本"
    pdf_generator = PDFGenerator(output_dir=os.path.join(user_dir, "books"))
    pdf_path = pdf_generator.generate_grid(scenes, title, grid_layout=grid_layout)
    if not pdf_path:
        raise RuntimeError("PDF 合成失败")
    checkpoint["pdf_path"] = pdf_path
    _save_checkpoint(checkpoint_path, checkpoint)
    return pdf_path


def generate_book(
    chat_history: list = None,
    book_title: str = "",
    child_name: str = "",
    child_age: str = "",
    gender: str = "",
    personality: str = "",
    interests: str = "",
    favorite_animal: str = "",
    values: str = "",
    scene: str = "",
    family_members: str = "",
    special_wish: str = "",
    other_info: str = "",
    photo_path: str = None,
    photo_paths: list = None,
    prepared_ref_image_paths: list = None,
    recent_event: str = "",
    mood: str = "",
    upcoming: str = "",
    character_pronouns: str = "",
    cultural_setting: str = "",
    topics_to_avoid: str = "",
    user_id: str = "",
    task_id: str = "",
    page_count: int = 12,
    api_choice: str = "ark",
    grid_layout: str = "1x1",
    print_ready: bool = False,
    generate_pdf: bool = True,
    auto_generate_title: bool = False,
    content_language: str = "en",
    book_type: str = "story",
    education: dict = None,
) -> str:
    """
    生成绘本的完整流程

    Args:
        chat_history: 与家长的完整聊天历史（新架构优先使用），格式为 [{"role": "user"/"assistant", "content": "..."}]
        book_title: 用户指定的绘本名称（可选）
        child_name: 孩子姓名（可选，新架构下从 chat_history 提取）
        child_age: 孩子年龄（可选）
        gender: 性别（可选）
        personality: 性格特点（可选）
        interests: 兴趣爱好（可选）
        favorite_animal: 喜欢的动物（可选）
        values: 希望传达的价值观（可选）
        scene: 故事场景（可选）
        family_members: 家庭成员（可选）
        special_wish: 特殊愿望（可选）
        other_info: 其他补充资料，如星座、属相、小名等（可选）
        photo_path: 孩子照片路径（可选，单张兼容，可为相对路径）
        photo_paths: 孩子照片路径列表（可选，多张，优先使用，可为相对路径）
        recent_event: 孩子最近发生的一件事（可选）
        grid_mode: 是否使用网格布局模式
        grid_layout: 网格布局选项，"2x2"/"4x3"/"5x4"
        mood: 孩子最近的心情（可选）
        upcoming: 孩子即将经历的事（可选）
        user_id: 用户ID
        task_id: 任务ID（网页模式用，用于显示进度）
        api_choice: 图像生成API：dashscope 或 ark
        auto_generate_title: 是否使用 DeepSeek 生成整本绘本标题

    Returns:
        PDF 文件路径；当 generate_pdf=False 时，图片成功后返回空字符串；失败返回 None
    """
    from datetime import datetime
    from config import BASE_DIR

    # 如果没有 child_name，从 chat_history 中让 AI 不需要也能正常工作，目录名用 task_id
    display_name = child_name or ("Little Explorer" if book_type == "education" else "宝贝")
    final_book_title = str(book_title or "").strip()
    _update_web_progress(task_id, 2, "🔧 正在初始化...", child_name=display_name)

    # ========== 会话记录初始化 ==========
    timestamp = int(time.time())
    formatted_time = datetime.fromtimestamp(timestamp).strftime("%Y%m%d%H%M")
    # 有 task_id 时固定工作目录，使自动重试可以复用剧本、分镜和已完成图片。
    unique_suffix = uuid.uuid4().hex[:8]
    safe_display_name = _safe_dir_name(display_name, "book")
    session_id = _safe_dir_name(task_id, "book") if task_id else (
        f"{safe_display_name}-{formatted_time}-{unique_suffix}" if child_name else f"book-{formatted_time}-{unique_suffix}"
    )
    session_data = {
        "session_id": session_id,
        "timestamp": timestamp,
        "datetime": datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S"),
        "user_input": {
            "chat_history": chat_history,
            "book_title": final_book_title,
            "child_name": child_name,
            "child_age": child_age,
            "gender": gender,
            "personality": personality,
            "interests": interests,
            "favorite_animal": favorite_animal,
            "values": values,
            "scene": scene,
            "family_members": family_members,
            "special_wish": special_wish,
            "other_info": other_info,
            "photo_path": photo_path,
            "photo_paths": photo_paths,
            "prepared_ref_image_paths": prepared_ref_image_paths,
            "recent_event": recent_event,
            "mood": mood,
            "upcoming": upcoming,
            "book_type": book_type,
            "education": education or {},
            "content_language": content_language,
        },
        "script": "",
        "pages": [],
        "pdf_path": "",
        "stats": {}
    }
    user_dir = os.path.join(DATA_DIR, session_id)
    session_dir = os.path.join(user_dir, "sessions")
    user_temp_dir = os.path.join(user_dir, "temp", "images")
    user_upload_dir = os.path.join(user_dir, "uploads")
    user_books_dir = os.path.join(user_dir, "books")
    user_pages_dir = os.path.join(user_dir, "pages")
    retained_avatar_dir = os.path.join(user_dir, "retained", "avatars")
    global_avatar_dir = os.path.join(DATA_DIR, "avatars")
    global_avatar_index = os.path.join(global_avatar_dir, "index.json")
    checkpoint_path = os.path.join(session_dir, "checkpoint.json")
    
    os.makedirs(session_dir, exist_ok=True)
    os.makedirs(user_temp_dir, exist_ok=True)
    os.makedirs(user_upload_dir, exist_ok=True)
    os.makedirs(user_books_dir, exist_ok=True)
    os.makedirs(user_pages_dir, exist_ok=True)
    os.makedirs(retained_avatar_dir, exist_ok=True)
    checkpoint = _load_checkpoint(checkpoint_path)
    final_book_title = str(checkpoint.get("book_title") or final_book_title).strip()

    existing_pdf = checkpoint.get("pdf_path", "")
    existing_print_pdf = checkpoint.get("print_pdf_path", "")
    # 说明：generate_book 自身没有 retry_failed 参数（重试标志位于 book_service 层，未透传到这里），
    # 因此这里改用检查点里的"占位图片"信息来判断上次是否真正成功——
    # 若上次生成里存在占位图，说明绘本并未真正成功，人工重试时应重新生成而非直接复用旧 PDF。
    # 局限：无法区分"新任务命中旧检查点"与"显式人工重试"，只能以占位图作为是否重生成的依据。
    if (
        existing_pdf
        and os.path.isfile(existing_pdf)
        and not _checkpoint_has_placeholder(checkpoint)
        and (not print_ready or (existing_print_pdf and os.path.isfile(existing_print_pdf)))
    ):
        _update_web_progress(task_id, 100, "✅ 复用已完成绘本", child_name=display_name)
        return existing_pdf
    elif existing_pdf and _checkpoint_has_placeholder(checkpoint):
        # 上次存在占位图，清掉缓存的 pdf_path，强制重新走完整生成流程
        checkpoint["pdf_path"] = ""
    
    session_data["user_dir"] = user_dir
    
    # ========== 程序头部 ==========
    print("\n" + "=" * 60)
    print("      📚 儿童绘本生成器")
    print("      技术栈：DeepSeek + 豆包(火山方舟)")
    print("=" * 60)
    
    # 1. 设置风格提示词（让 AI 自由发挥）
    style_name = "AI自由创作"
    style_prompt = "温暖可爱的儿童绘本风格，高清插画"
    
    session_data["user_input"]["style_name"] = style_name
    session_data["user_input"]["style_prompt"] = style_prompt
    
    scene_count = page_count
    
    # 2. 显示绘本信息
    print("\n📝 绘本信息：")
    print("-" * 40)
    if chat_history:
        print(f"  数据来源：聊天历史（{len(chat_history)}条消息）")
    if child_name:
        print(f"  孩子姓名：{child_name}")
    if child_age:
        print(f"  孩子年龄：{child_age}")
    if gender:
        print(f"  性别：{gender}")
    if personality:
        print(f"  性格特点：{personality}")
    if interests:
        print(f"  兴趣爱好：{interests}")
    if favorite_animal:
        print(f"  喜欢的动物：{favorite_animal}")
    if values:
        print(f"  价值观：{values}")
    if scene:
        print(f"  故事场景：{scene}")
    if family_members:
        print(f"  家庭成员：{family_members}")
    if special_wish:
        print(f"  特殊愿望：{special_wish}")
    if photo_paths:
        print(f"  参考照片：{len(photo_paths)}张")
    print(f"  风格：{style_name}")
    print(f"  场景数：{scene_count}个")
    print("-" * 40)
    
    _update_web_progress(task_id, 5, "🤖 正在初始化 AI 模型...")

    # 3. 初始化 Agent
    print("\n🤖 初始化 Agent...")
    try:
        script_agent = ScriptAgent()
        import hashlib as _hl2
        # 检查当前用户的角色头像缓存
        global_avatar_dir2 = os.path.join(DATA_DIR, "avatars")
        global_avatar_index2 = os.path.join(global_avatar_dir2, "index.json")
        cached_avatars = []
        if child_name and os.path.exists(global_avatar_index2):
            try:
                with open(global_avatar_index2, 'r', encoding='utf-8') as f:
                    av_idx = json.load(f)
                avatar_identity = f"{user_id}:{child_name.strip()}" if user_id else child_name.strip()
                child_hash2 = _hl2.md5(avatar_identity.encode()).hexdigest()[:12]
                if child_hash2 in av_idx:
                    av_path = os.path.join(global_avatar_dir2, av_idx[child_hash2]["avatar_path"])
                    if os.path.exists(av_path):
                        cached_avatars.append(av_path)
                        print(f"🎨 找到缓存头像: {av_path}")
            except Exception:
                pass

        # 新上传照片先卡通化；缓存头像和中断检查点已经是卡通图，直接复用。
        def _to_abs(p):
            if not p:
                return None
            if os.path.isabs(p):
                return p if os.path.exists(p) else None
            abs_p = os.path.join(BASE_DIR, p)
            return abs_p if os.path.exists(abs_p) else None

        abs_photo_paths = [p for p in (_to_abs(p) for p in (photo_paths or [])) if p]
        if not abs_photo_paths and photo_path:
            ap = _to_abs(photo_path)
            if ap:
                abs_photo_paths = [ap]

        prepared_ref_paths = []
        for path in prepared_ref_image_paths or []:
            absolute_path = _to_abs(path)
            if absolute_path and absolute_path not in prepared_ref_paths:
                prepared_ref_paths.append(absolute_path)
        for path in cached_avatars:
            if path not in prepared_ref_paths:
                prepared_ref_paths.append(path)
        checkpoint_ref = checkpoint.get("character_reference_path", "")
        if checkpoint_ref and os.path.isfile(checkpoint_ref) and checkpoint_ref not in prepared_ref_paths:
            prepared_ref_paths.append(checkpoint_ref)

        needs_generated_character = not abs_photo_paths and not prepared_ref_paths
        if needs_generated_character:
            _update_web_progress(task_id, 6, "🎨 正在设计卡通主角...", child_name=display_name)
        character_description = "，".join(
            item for item in [
                f"{child_age}儿童" if child_age else "儿童",
                gender,
                f"性格{personality}" if personality else "",
                f"喜欢{interests}" if interests else "",
            ]
            if item
        )
        image_agent = ImageAgent(
            ref_image_paths=abs_photo_paths,
            prepared_ref_image_paths=prepared_ref_paths,
            character_description=character_description if needs_generated_character else "",
            temp_dir=user_temp_dir,
            api_choice=api_choice,
            grid_layout=grid_layout,
        )
        if not image_agent.use_ref_image:
            raise RuntimeError("卡通主角参考图生成失败，请稍后自动重试")
        if needs_generated_character:
            generated_ref = next(
                (
                    path for path in image_agent.ref_image_paths
                    if os.path.basename(path) == "generated_character_cartoon.png"
                ),
                "",
            )
            if generated_ref:
                checkpoint["character_reference_path"] = generated_ref
                _save_checkpoint(checkpoint_path, checkpoint)
        storyboard_agent = StoryboardAgent(use_ref_image=True)
        pdf_generator = PDFGenerator(output_dir=user_books_dir)
        print("✅ Agent 初始化完成")
    except Exception as e:
        print(f"❌ Agent 初始化失败: {e}")
        _update_web_progress(task_id, 0, "❌ 初始化失败", message=str(e))
        return None

    _update_web_progress(task_id, 10, "📝 正在生成故事剧本 (步骤 1/4)...")

    # ========== 4. 生成剧本 ==========
    print(f"\n📝 步骤 1/4: 生成定制化剧本...")
    print("-" * 50)
    
    t_script_start = time.time()
    
    script = checkpoint.get("script", "")
    if script:
        print("♻️ 复用已生成剧本")
    else:
        script = script_agent.generate(
            child_name=child_name,
            child_age=child_age,
            gender=gender,
            personality=personality,
            interests=interests,
            favorite_animal=favorite_animal,
            values=values,
            scene=scene,
            family_members=family_members,
            special_wish=special_wish,
            other_info=other_info,
            recent_event=recent_event,
            mood=mood,
            upcoming=upcoming,
            character_pronouns=character_pronouns,
            cultural_setting=cultural_setting,
            topics_to_avoid=topics_to_avoid,
            style_prompt=style_prompt,
            scene_count=scene_count,
            chat_history=chat_history,
            content_language=content_language,
            book_type=book_type,
            education=education,
        )
    if book_type == "education":
        issues = validate_education_script(script, education or {}, scene_count)
        if issues:
            retry_config = {
                **(education or {}),
                "retry_instruction": (
                    "The previous draft failed the child-safety or structure check. "
                    "Include every required page, stay focused on the learning topic, and output only the storybook."
                ),
            }
            script = script_agent.generate(
                child_name=child_name,
                child_age=child_age,
                gender=gender,
                personality=personality,
                interests=interests,
                favorite_animal=favorite_animal,
                values=values,
                scene=scene,
                family_members=family_members,
                special_wish=special_wish,
                other_info=other_info,
                recent_event=recent_event,
                mood=mood,
                upcoming=upcoming,
                character_pronouns=character_pronouns,
                cultural_setting=cultural_setting,
                topics_to_avoid=topics_to_avoid,
                style_prompt=style_prompt,
                scene_count=scene_count,
                chat_history=chat_history,
                content_language=content_language,
                book_type=book_type,
                education=retry_config,
            )
            issues = validate_education_script(script, education or {}, scene_count)
            if issues:
                raise ValueError(f"Educational storybook validation failed: {'; '.join(issues[:3])}")

    
    if not script:
        print("❌ 剧本生成失败")
        _update_web_progress(task_id, 0, "❌ 剧本生成失败", message="DeepSeek API 可能无法访问")
        return None

    script_time = int(time.time() - t_script_start)
    if auto_generate_title:
        final_book_title = _extract_generated_book_title(script) or final_book_title
    if not final_book_title:
        final_book_title = f"{display_name}'s Storybook" if str(content_language).lower().startswith("en") else f"{display_name}的绘本"
    session_data["script"] = script
    session_data["user_input"]["book_title"] = final_book_title
    checkpoint["script"] = script
    checkpoint["book_title"] = final_book_title
    _save_checkpoint(checkpoint_path, checkpoint)
    session_data["stats"]["script_time"] = script_time
    print(f"✅ 剧本生成成功 ({len(script)}字符, 用时 {script_time}秒)")

    _update_web_progress(task_id, 25, "🎬 正在拆解分镜 (步骤 2/4)...")
    print("-" * 50)
    
    # 保存剧本到文件
    script_file = f"{session_dir}/01_script.txt"
    with open(script_file, 'w', encoding='utf-8') as f:
        f.write(script)
    print(f"📁 剧本已保存: {script_file}")
    
    # 显示剧本摘要
    lines = script.split('\n')
    for i, line in enumerate(lines[:8]):
        print(line)
    if len(lines) > 8:
        print("...")
    print("-" * 50)
    
    # ========== 5. 分镜拆解 ==========
    print(f"\n🎬 步骤 2/4: 分镜拆解...")
    print("-" * 50)
    
    t_storyboard_start = time.time()
    pages = checkpoint.get("pages") or []
    if pages:
        print("♻️ 复用已完成分镜")
    else:
        pages = storyboard_agent.parse(script, style_prompt)
    
    if not pages:
        print("❌ 分镜拆解失败")
        _update_web_progress(task_id, 0, "❌ 分镜拆解失败", message="剧本格式可能不合预期")
        return None

    storyboard_time = int(time.time() - t_storyboard_start)
    # 支持两种数据格式：scenes 多场景，或者旧式单图单文字
    def _normalize_page(p):
        if "scenes" in p:
            return {"page_num": p["page_num"], "scenes": p["scenes"]}
        return {
            "page_num": p["page_num"],
            "image_desc": p.get("image_desc", ""),
            "image_prompt": p.get("image_prompt", ""),
            "text": p.get("text", "")
        }
    session_data["pages"] = [_normalize_page(p) for p in pages]
    session_data["stats"]["storyboard_time"] = storyboard_time
    
    # 统计场景总数
    total_scenes = 0
    for p in pages:
        if "scenes" in p:
            total_scenes += len(p["scenes"])
        else:
            total_scenes += 1
    
    print(f"✅ 分镜拆解完成，共 {len(pages)} 页 / {total_scenes} 个场景 (用时 {storyboard_time}秒)")
    
    # 场景补齐：如果场景数不足预期，进行补齐
    if total_scenes < scene_count:
        print(f"⚠️  场景数不足 ({total_scenes}/{scene_count})，正在补齐...")
        pages = _fill_scenes(pages, scene_count, style_prompt)
        total_scenes = scene_count
        print(f"✅ 场景补齐完成，共 {total_scenes} 个场景")
    elif total_scenes > scene_count:
        # 场景截断：锁定付费页数，绝不生成超过 scene_count 的场景，避免成本膨胀
        print(f"⚠️  场景数超出 ({total_scenes}/{scene_count})，正在截断到锁定页数...")
        trimmed_pages = []
        kept = 0
        for p in pages:
            if kept >= scene_count:
                break
            if "scenes" in p:
                remaining = scene_count - kept
                p["scenes"] = p["scenes"][:remaining]
                kept += len(p["scenes"])
                trimmed_pages.append(p)
            else:
                kept += 1
                trimmed_pages.append(p)
        pages = trimmed_pages
        total_scenes = scene_count
        print(f"✅ 场景截断完成，共 {total_scenes} 个场景")

    # 图片生成前必须落盘并校验分镜；任何空正文都不能继续消耗图片 API。
    storyboard_issues = StoryboardAgent.validate_pages(pages)
    storyboard_file, validation_file = _write_storyboard_artifacts(
        session_dir, pages, storyboard_issues
    )
    print(f"📁 分镜已保存: {storyboard_file}")
    print(f"📋 分镜校验结果: {validation_file}")
    if storyboard_issues:
        summary = "；".join(storyboard_issues[:3])
        print(f"❌ 分镜校验失败，已阻止图像生成：{summary}")
        _update_web_progress(
            task_id,
            25,
            "❌ 分镜校验失败，未生成图像",
            message=f"{summary}。请重新生成剧本后再试。",
            storyboard_issues=storyboard_issues,
        )
        return None

    checkpoint["pages"] = pages
    _save_checkpoint(checkpoint_path, checkpoint)

    _update_web_progress(task_id, 30, "✅ 分镜校验通过，准备生成图像...")
    
    # 显示分镜摘要
    for i, page in enumerate(pages[:3]):
        print(f"\n  第{page['page_num']}页：")
        if "scenes" in page:
            for si, scene in enumerate(page["scenes"]):
                desc = scene.get('image_desc', '')[:50]
                txt = scene.get('text', '')[:30]
                print(f"    场景{si+1} 画面：{desc}...")
                print(f"    场景{si+1} 文字：{txt}...")
        else:
            print(f"    画面：{page['image_desc'][:50]}...")
            print(f"    文字：{page['text'][:30]}...")
    if len(pages) > 3:
        print(f"\n  ... 还有 {len(pages) - 3} 页")
    print("-" * 50)
    
    # ========== 6. 生成图像 ==========
    print(f"\n🎨 步骤 3/4: 生成图像...")
    
    _update_web_progress(task_id, 32, "🎨 正在生成图像 (步骤 3/4)...")

    t_image_start = time.time()

    def _img_progress(done, total, page_num):
        # 图像生成占 32% ~ 92% 的进度范围
        pct = int(32 + (done / max(total, 1)) * 60)
        _update_web_progress(
            task_id, pct,
            f"🎨 正在生成图像，已完成 {done}/{total}",
            image_done=done,
            image_total=total,
            image_page=page_num
        )

    checkpoint_pages = checkpoint.get("pages_with_images") or []
    checkpoint_scenes = _scenes_from_pages(checkpoint_pages)
    checkpoint_complete = (
        (checkpoint.get("image_stats") or {}).get("complete")
        and len(checkpoint_scenes) == total_scenes
        and all(
            scene.get("local_image_path") and os.path.isfile(str(scene.get("local_image_path")))
            and not scene.get("is_placeholder") for scene in checkpoint_scenes
        )
    )
    if checkpoint_complete:
        pages_for_generation = checkpoint_pages
    else:
        # A partial result must never become the source of truth for a retry.
        # Keep the complete storyboard and regenerate the incomplete batch.
        pages_for_generation = pages
    generation_issues = StoryboardAgent.validate_pages(pages_for_generation)
    if generation_issues:
        summary = "；".join(generation_issues[:3])
        print(f"❌ 待生成分镜校验失败，已阻止图像生成：{summary}")
        _update_web_progress(
            task_id,
            30,
            "❌ 分镜校验失败，未生成图像",
            message=f"{summary}。请重新生成剧本后再试。",
            storyboard_issues=generation_issues,
        )
        return None
    pages_with_images = image_agent.generate(pages_for_generation, progress_callback=_img_progress)

    if not pages_with_images:
        print("❌ 图像生成失败")
        _update_web_progress(task_id, 0, "❌ 图像生成失败", message="豆包 API 可能无法访问")
        return None
    
    image_time = int(time.time() - t_image_start)
    
    image_stats = _image_generation_stats(pages_with_images, total_scenes)
    image_success = image_stats["image_success"]
    image_total = image_stats["image_total"]
    placeholder_count = image_stats["placeholder_count"]

    session_data["stats"]["image_time"] = image_time
    session_data["stats"].update(image_stats)
    reader_pages_dir = os.path.join(user_dir, "reader_pages")
    retained_page_paths = _retain_reader_page_images(
        pages_with_images, user_pages_dir, reader_pages_dir
    )
    session_data["reader_page_paths"] = retained_page_paths
    checkpoint["pages_with_images"] = pages_with_images
    checkpoint["reader_page_paths"] = [
        scene.get("reader_image_path") or scene.get("local_image_path")
        for scene in _scenes_from_pages(pages_with_images)
    ]
    checkpoint["image_stats"] = image_stats
    checkpoint["book_title"] = final_book_title
    _save_checkpoint(checkpoint_path, checkpoint)

    if not image_stats["complete"]:
        print(
            f"⚠️ 插画未完整生成：成功 {image_success}/{image_total} 张，"
            f"占位图 {placeholder_count} 张，准备自动重试"
        )
        _update_web_progress(
            task_id, 92,
            "⚠️ 插画未完整生成，正在准备自动重试",
            child_name=display_name,
            **image_stats,
        )
        # 检查点已保存，下一次尝试会复用真图，并重新生成仍标记为占位的页面。
        _require_complete_image_generation(image_stats)

    print(f"\n✅ 图像生成完成，成功 {image_success}/{image_total} 张 (用时 {image_time}秒)")
    
    # 保存图像信息
    image_file = f"{session_dir}/03_images.txt"
    with open(image_file, 'w', encoding='utf-8') as f:
        for p in pages_with_images:
            if "scenes" in p:
                for scene in p["scenes"]:
                    f.write(f"第{p['page_num']}页 场景{scene.get('scene_num', '?')}: "
                            f"local={scene.get('local_image_path', 'N/A')}, url={scene.get('image_url', 'N/A')}\n")
            else:
                f.write(f"第{p['page_num']}页: local={p.get('local_image_path', 'N/A')}, "
                        f"url={p.get('image_url', 'N/A')}\n")
    
    # ========== 7. 按需生成 PDF ==========
    pdf_path = ""
    print_pdf_path = ""
    pdf_time = 0
    scenes_list = _scenes_from_pages(pages_with_images)
    if generate_pdf:
        _update_web_progress(task_id, 93, "📄 正在合成 PDF (步骤 4/4)...")
        print(f"\n📄 步骤 4/4: 生成 PDF...")
        print("-" * 50)
        t_pdf_start = time.time()
        pdf_path = pdf_generator.generate_grid(scenes_list, final_book_title, grid_layout=grid_layout)
        pdf_time = int(time.time() - t_pdf_start)
        if not pdf_path:
            print("❌ PDF 生成失败")
            _update_web_progress(task_id, 0, "❌ PDF 生成失败", message="PDF 合成过程出错")
            return None
    if print_ready:
        print_pdf_path = pdf_generator.generate_print_ready_square(
            scenes_list,
            final_book_title,
            child_name=display_name,
            gender=gender,
        )
        if not print_pdf_path:
            print("❌ 印厂版 PDF 生成失败")
            _update_web_progress(task_id, 0, "❌ 印厂版 PDF 生成失败", message="印厂版 PDF 合成过程出错")
            return None

    session_data["pdf_path"] = pdf_path
    session_data["print_pdf_path"] = print_pdf_path
    checkpoint["pdf_path"] = pdf_path
    checkpoint["print_pdf_path"] = print_pdf_path
    _save_checkpoint(checkpoint_path, checkpoint)
    if pdf_path:
        print(f"✅ PDF 生成成功 (用时 {pdf_time}秒)")
    else:
        print("✅ 原图已保存，PDF 将在用户下载时合成")
    
    # ========== 8. 完成 ==========
    print("\n" + "=" * 60)
    print("🎉 绘本生成完成！")
    print(f"📁 原图目录: {user_pages_dir}")
    if pdf_path:
        print(f"📁 PDF文件: {pdf_path}")
    print(f"📁 会话数据: {session_dir}/")
    print("=" * 60)
    
    # 保存完整的会话数据（JSON）
    total_time = int(time.time() - timestamp)
    session_data["stats"]["total_time"] = total_time
    session_data["stats"]["total_pages"] = len(pages)
    
    session_json = f"{session_dir}/session_info.json"
    with open(session_json, 'w', encoding='utf-8') as f:
        json.dump(session_data, f, ensure_ascii=False, indent=2)
    print(f"\n📁 会话元数据: {session_json}")

    # 卡通化参考图属于可复用用户资产，普通生成图片已复制到正式 pages 目录。
    # 保存到全局头像缓存
    os.makedirs(global_avatar_dir, exist_ok=True)
    avatar_index = {}
    if os.path.exists(global_avatar_index):
        try:
            with open(global_avatar_index, 'r', encoding='utf-8') as f:
                avatar_index = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            # 索引损坏不阻断生成，按空索引重建
            print(f"⚠️ 头像索引读取失败，将重建: {exc}")
    child_key = child_name.strip()
    if child_key:
        import hashlib as _hl
        avatar_identity = f"{user_id}:{child_key}" if user_id else child_key
        child_hash = _hl.md5(avatar_identity.encode()).hexdigest()[:12]
    for filename in os.listdir(user_temp_dir):
        source_path = os.path.join(user_temp_dir, filename)
        if filename.endswith("_cartoon.png") and os.path.isfile(source_path):
            shutil.copy2(source_path, os.path.join(retained_avatar_dir, filename))
            # copy to global cache
            global_filename = f"{child_hash}.png"
            global_path = os.path.join(global_avatar_dir, global_filename)
            shutil.copy2(source_path, global_path)
            avatar_index[child_hash] = {
                "child_name": child_key,
                "avatar_path": global_filename,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")
            }
    if avatar_index:
        with open(global_avatar_index, 'w', encoding='utf-8') as f:
            json.dump(avatar_index, f, ensure_ascii=False)
    shutil.rmtree(user_temp_dir, ignore_errors=True)
    
    # 9. 成本估算
    print("\n💰 本次生成成本估算：")
    print(f"   - DeepSeek 调用: ¥0.1-0.3")
    print(f"   - 豆包 ({image_total}张图): ¥{image_total * 0.2:.1f}")
    print(f"   - 总计: ¥{0.2 + image_total * 0.2:.1f}")
    
    # 10. 生成时间统计
    print("\n⏱️  生成时间：")
    print(f"   - 剧本生成: {script_time}秒")
    print(f"   - 分镜拆解: {storyboard_time}秒")
    print(f"   - 图像生成: {image_time}秒")
    print(f"   - PDF 生成: {pdf_time}秒")
    print(f"   - 总计: {total_time}秒 ({total_time // 60}分{total_time % 60}秒)")
    
    return pdf_path


def interactive_mode():
    """
    交互模式：命令行输入生成绘本
    """
    print("\n" + "=" * 60)
    print("      📚 儿童绘本生成器 - 交互模式")
    print("      定制化绘本，让每个孩子成为故事主角")
    print("=" * 60)
    
    # ========== 第一部分：基本信息 ==========
    print("\n📝【第一部分：基本信息】")
    print("-" * 40)
    
    # 孩子姓名
    child_name = input("孩子姓名：").strip()
    if not child_name:
        print("❌ 姓名不能为空")
        return
    
    # 孩子年龄
    child_age = input("孩子年龄（如：5岁）：").strip()
    if not child_age:
        child_age = "5岁"
    # 如果只输入了数字，自动补"岁"
    if child_age.isdigit():
        child_age = f"{child_age}岁"
    
    # 性别
    gender = input("性别（男孩/女孩，可直接回车跳过）：").strip()
    
    # ========== 第二部分：性格与兴趣 ==========
    print("\n🎯【第二部分：性格与兴趣】（帮助创作更贴合孩子的故事）")
    print("-" * 40)
    
    # 性格特点
    print("\n孩子的性格特点是什么？（可多选，用逗号分隔）")
    print("  示例：勇敢、好奇、善良、活泼、安静、调皮、温柔、坚强")
    personality = input("性格特点：").strip()
    if personality in ["无", "不知道", "没有", "none", ""]:
        personality = ""
    
    # 兴趣爱好
    print("\n孩子有什么兴趣爱好？（可多选，用逗号分隔）")
    print("  示例：动物、恐龙、太空、海洋、公主、骑士、机器人、画画、音乐")
    interests = input("兴趣爱好：").strip()
    if interests in ["无", "不知道", "没有", "none", ""]:
        interests = ""
    
    # 喜欢的动物
    print("\n孩子最喜欢的动物是什么？")
    print("  示例：小狗、小猫、小兔子、恐龙、独角兽、小熊、小鸟")
    favorite_animal = input("喜欢的动物：").strip()
    if favorite_animal in ["无", "不知道", "没有", "none", ""]:
        favorite_animal = ""
    
    # ========== 第三部分：故事定制 ==========
    print("\n📖【第三部分：故事定制】")
    print("-" * 40)
    
    # 价值观
    print("\n希望故事传达什么价值观？（可多选，用逗号分隔）")
    print("  示例：友谊、勇气、诚实、分享、坚持、环保、爱心、责任")
    values = input("价值观：").strip()
    if values in ["无", "不知道", "没有", "none", ""]:
        values = ""
    
    # 故事场景
    print("\n希望故事发生在哪里？")
    print("  示例：森林、海洋、太空、城堡、农场、魔法世界、学校、家")
    scene = input("故事场景：").strip()
    if scene in ["无", "不知道", "没有", "none", ""]:
        scene = ""
    
    # 家庭成员
    print("\n要在故事中加入家庭成员吗？（可多选，用逗号分隔）")
    print("  示例：爸爸、妈妈、哥哥、姐姐、弟弟、妹妹、爷爷、奶奶、宠物")
    family_members = input("家庭成员（直接回车跳过）：").strip()
    if family_members in ["无", "不知道", "没有", "none", ""]:
        family_members = ""
    
    # 特殊愿望
    print("\n孩子有什么小心愿或梦想吗？")
    print("  示例：想飞、想探险、想交朋友、想学魔法、想当宇航员")
    special_wish = input("特殊愿望（直接回车跳过）：").strip()
    if special_wish in ["无", "不知道", "没有", "none", ""]:
        special_wish = ""
    
    # ========== 确认信息 ==========
    print("\n" + "=" * 60)
    print("📋 确认绘本信息：")
    print("-" * 40)
    print(f"  孩子姓名：{child_name}")
    print(f"  孩子年龄：{child_age}")
    if gender:
        print(f"  性别：{gender}")
    if personality:
        print(f"  性格特点：{personality}")
    if interests:
        print(f"  兴趣爱好：{interests}")
    if favorite_animal:
        print(f"  喜欢的动物：{favorite_animal}")
    if values:
        print(f"  价值观：{values}")
    if scene:
        print(f"  故事场景：{scene}")
    if family_members:
        print(f"  家庭成员：{family_members}")
    if special_wish:
        print(f"  特殊愿望：{special_wish}")
    print(f"  风格：AI自由创作")
    print("-" * 40)
    
    confirm = input("\n确认开始生成？(y/n)：").strip().lower()
    if confirm != 'y':
        print("已取消生成")
        return
    
    # 生成绘本
    pdf_path = generate_book(
        child_name=child_name,
        child_age=child_age,
        gender=gender,
        personality=personality,
        interests=interests,
        favorite_animal=favorite_animal,
        values=values,
        scene=scene,
        family_members=family_members,
        special_wish=special_wish
    )
    
    if pdf_path:
        print("\n🎉 生成成功！绘本已保存到：")
        print(f"   {pdf_path}")
    else:
        print("\n❌ 生成失败，请检查错误信息")


if __name__ == "__main__":
    try:
        # 检查是否带有参数
        if len(sys.argv) > 1:
            # 命令行参数模式
            import argparse
            
            parser = argparse.ArgumentParser(description='儿童绘本生成器 - 定制化绘本')
            parser.add_argument('--name', '-n', required=True, help='孩子姓名')
            parser.add_argument('--age', '-a', required=True, help='孩子年龄')
            parser.add_argument('--gender', '-g', default='', help='性别（男孩/女孩）')
            parser.add_argument('--personality', '-p', default='', help='性格特点（用逗号分隔）')
            parser.add_argument('--interests', '-i', default='', help='兴趣爱好（用逗号分隔）')
            parser.add_argument('--animal', default='', help='喜欢的动物')
            parser.add_argument('--values', '-v', default='', help='价值观（用逗号分隔）')
            parser.add_argument('--scene', default='', help='故事场景')
            parser.add_argument('--family', '-f', default='', help='家庭成员（用逗号分隔）')
            parser.add_argument('--wish', '-w', default='', help='特殊愿望')
            parser.add_argument('--pages', type=int, default=12, help='绘本页数：4（短篇）或 12（推荐）或 20（长篇）')
            parser.add_argument('--photo', '-ph', default='', help='孩子照片路径（用于面部特征参考）')
            parser.add_argument('--api', default='ark', help='图像生成API：ark（火山方舟豆包）')
            
            args = parser.parse_args()
            
            pdf_path = generate_book(
                child_name=args.name,
                child_age=args.age,
                gender=args.gender,
                personality=args.personality,
                interests=args.interests,
                favorite_animal=args.animal,
                values=args.values,
                scene=args.scene,
                family_members=args.family,
                special_wish=args.wish,
                page_count=args.pages,
                photo_path=args.photo,
                api_choice=args.api
            )
            
            if pdf_path:
                print(f"\n✅ 绘本已生成: {pdf_path}")
                sys.exit(0)
            else:
                print("\n❌ 绘本生成失败")
                sys.exit(1)
        else:
            # 交互模式
            interactive_mode()
            
    except KeyboardInterrupt:
        print("\n\n👋 已取消生成")
        sys.exit(0)
    except Exception as e:
        print(f"\n❌ 发生错误: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
