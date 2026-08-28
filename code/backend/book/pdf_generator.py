# utils/pdf_generator.py
# PDF 生成工具 - 将图像和文字合成为绘本 PDF（支持图文穿插排版）

import os
import random
import time
import requests
import uuid
from io import BytesIO
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.utils import ImageReader
from reportlab.lib.units import mm
from config import FONT_PATH, OUTPUT_DIR


# 纸质绘本的通用方形内页边框。中央窗口与原始插画统一为 7:9，
# 使故事页可完整贴满窗口，而无需裁掉人物或正文。
PRINT_SQUARE_FRAME_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "assets", "print_square_frame_v2.png")
)
# The compact v2 border gives the 7:9 story page most of the physical sheet,
# while leaving the top brand mark and a thin bottom decorative edge visible.
PRINT_SQUARE_CONTENT_WIDTH_RATIO = 0.69
PRINT_SQUARE_CONTENT_HEIGHT_RATIO = PRINT_SQUARE_CONTENT_WIDTH_RATIO * 9 / 7
PRINT_SQUARE_CONTENT_BOTTOM_RATIO = 0.007
PRINT_COVER_BOY_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "assets", "print_cover_boy.png")
)
PRINT_COVER_GIRL_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "assets", "print_cover_girl.png")
)
PRINT_COVER_BACK_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "assets", "print_cover_back.png")
)
PRINT_COVER_LOGO_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "assets", "print_cover_logo.png")
)
PRINT_COVER_TITLE_FONT_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "frontend", "fonts", "youyuan.ttf")
)
PRINT_COVER_WARM_WORDS = (
    "愿每一次翻页，都有温暖相伴。",
    "把童年的美好，轻轻珍藏起来。",
    "愿好奇与勇气，陪你慢慢长大。",
    "每一个小故事，都藏着大大的爱。",
    "愿你的世界，永远明亮又柔软。",
)


class PDFGenerator:
    """PDF 生成工具"""
    
    def __init__(self, output_dir: str = None):
        self.output_dir = output_dir if output_dir else OUTPUT_DIR
        os.makedirs(self.output_dir, exist_ok=True)
        self.font_name = self._register_font()
        self.cover_title_font_name = self._register_cover_title_font()
    
    def _register_font(self) -> str:
        """注册中文字体"""
        try:
            if os.path.exists(FONT_PATH):
                pdfmetrics.registerFont(TTFont('SimHei', FONT_PATH))
                print(f"✅ 中文字体加载成功: {FONT_PATH}")
                return 'SimHei'
            else:
                print(f"⚠️ 未找到中文字体文件: {FONT_PATH}")
                return 'Helvetica'
        except Exception as e:
            print(f"⚠️ 字体加载失败: {e}")
            return 'Helvetica'

    def _register_cover_title_font(self) -> str:
        """注册封面标题的圆润字体；缺失时回退到正文中文字体。"""
        try:
            if os.path.isfile(PRINT_COVER_TITLE_FONT_PATH):
                pdfmetrics.registerFont(TTFont("YouYuan", PRINT_COVER_TITLE_FONT_PATH))
                return "YouYuan"
        except Exception as exc:
            print(f"⚠️ 封面标题字体加载失败: {exc}")
        return self.font_name
    
    def generate(self, pages: list, book_title: str = "绘本") -> str:
        """
        生成绘本 PDF（支持每页1-2个画面，图文穿插排版）
        
        Args:
            pages: 包含页面信息的列表（支持 scenes 多场景格式）
            book_title: 绘本标题
        
        Returns:
            PDF 文件路径
        """
        from datetime import datetime
        formatted_time = datetime.now().strftime("%Y%m%d%H%M")
        safe_title = self._sanitize_filename(book_title)
        filename = f"{safe_title}-{formatted_time}-{uuid.uuid4().hex[:8]}.pdf"
        output_path = os.path.join(self.output_dir, filename)
        
        print(f"\n📄 开始生成 PDF: {filename}")
        print("-" * 50)
        
        try:
            c = canvas.Canvas(output_path, pagesize=A4)
            width, height = A4
            
            for i, page in enumerate(pages):
                page_num = page.get('page_num', i + 1)
                print(f"  处理第 {page_num} 页...")
                
                # 设置白色背景
                c.setFillColorRGB(1, 1, 1)
                c.rect(0, 0, width, height, fill=True)
                
                # 绘制页码标题（页顶小字）
                c.setFont(self.font_name, 10)
                c.setFillColorRGB(0.5, 0.5, 0.5)
                title_text = f"第 {page_num} 页"
                tw = c.stringWidth(title_text, self.font_name, 10)
                c.drawString((width - tw) / 2, height - 25, title_text)
                
                # 处理多场景格式：scenes
                if "scenes" in page:
                    scenes = page["scenes"]
                    self._draw_multiscene_page(c, width, height, page_num, scenes)
                # 处理旧格式：单图单文
                elif "local_image_path" in page or "image_url" in page:
                    self._draw_single_scene_page(c, width, height, page_num, page)
                
                # 绘制页码（页脚）
                c.setFont(self.font_name, 10)
                c.setFillColorRGB(0.5, 0.5, 0.5)
                page_text = f"- {page_num} -"
                pw = c.stringWidth(page_text, self.font_name, 10)
                c.drawString((width - pw) / 2, 20, page_text)
                
                # 新增一页
                c.showPage()
            
            c.save()
            print("-" * 50)
            print(f"✅ PDF 生成完成: {output_path}")
            return output_path
            
        except Exception as e:
            print(f"❌ PDF 生成失败: {e}")
            import traceback
            traceback.print_exc()
            return None
    
    def _draw_multiscene_page(self, c, width, height, page_num, scenes):
        """
        绘制多场景页面：图文穿插排版
        布局：
            - 场景1：大图片 (上半部分占45%) + 文字
            - 场景2：中等图片 + 文字（如果有第2个场景）
            或
            - 场景1：左图 + 右图 + 文字（如果2个场景）
        """
        margin = 30
        content_top = height - 50  # 页面顶部内容起点
        content_bottom = 40  # 页面底部内容边界
        
        if len(scenes) >= 2:
            # ======= 双场景布局 =======
            # 场景1：上半部分 - 图片 + 文字
            scene1 = scenes[0]
            scene2 = scenes[1]
            
            # 垂直方向：上下各占一半左右
            mid_line = (content_top + content_bottom) / 2 + 10
            
            # --- 场景1：上方 ---
            self._draw_scene_block(
                c, margin, mid_line + 15,
                width - 2 * margin, content_top - mid_line - 15,
                scene1, text_first=False
            )
            
            # --- 场景2：下方 ---
            self._draw_scene_block(
                c, margin, content_bottom,
                width - 2 * margin, mid_line - content_bottom - 15,
                scene2, text_first=False
            )
        
        elif len(scenes) == 1:
            # ======= 单场景大布局 =======
            scene = scenes[0]
            self._draw_scene_block(
                c, margin, content_bottom,
                width - 2 * margin, content_top - content_bottom,
                scene, text_first=False
            )
    
    def _draw_scene_block(self, c, x, y, block_width, block_height, scene, text_first=False):
        """
        绘制一个场景块：图片 + 文字
        布局：图片在左/上，文字在右/下，根据比例自动选择
        
        Args:
            x, y: 区域左下角坐标
            block_width, block_height: 可用区域大小
            scene: 场景数据
            text_first: 是否先显示文字（默认先图片后文字）
        """
        # 黄金比例：图片占55%，文字占45%
        # 根据区块形状决定是左右布局还是上下布局
        if block_width > block_height:
            # 宽 > 高：左右布局
            img_width = block_width * 0.55
            img_height = block_height
            text_width = block_width - img_width - 15
            text_height = block_height
            
            if text_first:
                # 文字在左
                text_x, text_y = x, y
                img_x, img_y = x + text_width + 15, y
            else:
                # 图片在左
                img_x, img_y = x, y
                text_x, text_y = x + img_width + 15, y
            
            self._draw_image(c, img_x, img_y, img_width, img_height, scene)
            self._draw_text_block(c, text_x, text_y, text_width, text_height, scene)
        else:
            # 高 >= 宽：上下布局
            img_height = block_height * 0.58
            img_width = block_width
            text_height = block_height - img_height - 10
            text_width = block_width
            
            if text_first:
                # 文字在上
                text_x, text_y = x, y + img_height + 10
                img_x, img_y = x, y
            else:
                # 图片在上
                img_x, img_y = x, y + text_height + 10
                text_x, text_y = x, y
            
            self._draw_image(c, img_x, img_y, img_width, img_height, scene)
            self._draw_text_block(c, text_x, text_y, text_width, text_height, scene)
    
    def _draw_image(self, c, x, y, img_width, img_height, scene):
        """绘制图像（自动居中并保持比例）"""
        local_path = scene.get("local_image_path")
        image_url = scene.get("image_url")
        
        img_data = None
        if local_path and os.path.exists(local_path):
            img_data = local_path
        elif image_url:
            img_data = self._download_image(image_url)
        
        if img_data:
            try:
                # reportlab 的 drawImage 左下角为锚点
                # 我们传入的 (x, y) 是区域左下角
                # drawImage 不能直接接收 BytesIO 流（会抛 TypeError），
                # 因此当来源为下载得到的 BytesIO 时用 ImageReader 包一层；本地文件路径(str)可直接传入
                draw_source = ImageReader(img_data) if isinstance(img_data, BytesIO) else img_data
                c.drawImage(
                    draw_source,
                    x, y,
                    width=img_width,
                    height=img_height,
                    preserveAspectRatio=True,
                    mask='auto'
                )
            except Exception as e:
                print(f"    ⚠️ 绘制图像出错: {e}")
                self._draw_image_placeholder(c, x, y, img_width, img_height)
        else:
            self._draw_image_placeholder(c, x, y, img_width, img_height)
    
    def _draw_image_placeholder(self, c, x, y, w, h):
        """绘制图像占位符"""
        c.setStrokeColorRGB(0.85, 0.85, 0.85)
        c.setFillColorRGB(0.97, 0.97, 0.97)
        c.rect(x, y, w, h, fill=True, stroke=True)
        
        c.setFont(self.font_name, 12)
        c.setFillColorRGB(0.6, 0.6, 0.6)
        ph_text = "（图像生成失败）"
        tw = c.stringWidth(ph_text, self.font_name, 12)
        c.drawString(x + (w - tw) / 2, y + h / 2, ph_text)
    
    def _draw_text_block(self, c, x, y, text_width, text_height, scene):
        """
        绘制文字块（支持自动换行）
        (x, y) 是区域左下角坐标
        """
        text = scene.get("text", "")
        if not text:
            return
        
        # 字体大小：根据可用高度自适应
        font_size = self._auto_font_size(text, text_width, text_height)
        c.setFont(self.font_name, font_size)
        c.setFillColorRGB(0.15, 0.15, 0.15)
        
        # 自动换行
        lines = self._wrap_text_by_width(c, text, text_width, font_size)
        
        # 计算实际文本高度，垂直居中或从顶部开始
        line_spacing = font_size * 1.5
        total_text_height = len(lines) * line_spacing
        
        # 从顶部开始，向下绘制
        # (x, y) 是区域左下角，所以顶部 y 位置 = y + text_height - font_size
        current_y = y + text_height - font_size
        
        for line in lines:
            if current_y < y:
                break
            c.drawString(x, current_y, line)
            current_y -= line_spacing
    
    def _auto_font_size(self, text, width, height):
        """根据文字和区域大小自动选择合适的字体大小"""
        text_clean = self._clean_text(text)
        char_count = len(text_clean)
        
        # 粗略估算：每页每个场景一般10-40字
        # 根据可用高度决定最大字号
        # 一般 1 行需要 font_size * 1.5 高度
        if height < 80:
            # 高度小，用小字
            max_by_height = 12
        elif height < 150:
            max_by_height = 14
        elif height < 250:
            max_by_height = 16
        else:
            max_by_height = 18
        
        # 同时也根据字数限制
        if char_count > 60:
            max_by_chars = 12
        elif char_count > 40:
            max_by_chars = 14
        elif char_count > 20:
            max_by_chars = 16
        else:
            max_by_chars = 18
        
        return min(max_by_height, max_by_chars)
    
    def _wrap_text_by_width(self, c, text, max_width, font_size):
        """根据像素宽度自动换行"""
        text = self._clean_text(text)
        lines = []
        current_line = ""
        
        for char in text:
            test_line = current_line + char
            test_width = c.stringWidth(test_line, self.font_name, font_size)
            
            if test_width > max_width and current_line:
                lines.append(current_line)
                current_line = char
            elif char in ['。', '！', '？', '；'] and test_width > max_width * 0.6:
                # 在标点处优先换行
                lines.append(current_line + char)
                current_line = ""
            elif char in ['，', '、'] and test_width > max_width * 0.7:
                lines.append(current_line + char)
                current_line = ""
            elif char in ['\n']:
                lines.append(current_line)
                current_line = ""
            else:
                current_line = test_line
        
        if current_line.strip():
            lines.append(current_line)
        
        return lines
    
    def _draw_single_scene_page(self, c, width, height, page_num, page):
        """兼容旧格式：单图单文字页面"""
        scene = {
            "text": page.get("text", ""),
            "local_image_path": page.get("local_image_path"),
            "image_url": page.get("image_url")
        }
        margin = 30
        content_top = height - 50
        content_bottom = 40
        self._draw_scene_block(
            c, margin, content_bottom,
            width - 2 * margin, content_top - content_bottom,
            scene, text_first=False
        )
    
    def _clean_text(self, text: str) -> str:
        """清理文本中的特殊字符和格式符号"""
        text = text.replace('##', '').replace('#', '')
        text = ' '.join(text.split())
        text = ''.join([c if ord(c) >= 32 else ' ' for c in text])
        return text
    
    def _wrap_text(self, text: str, max_chars: int) -> list:
        """文字换行处理（简单字符数方式，供兼容）"""
        text = self._clean_text(text)
        lines = []
        current_line = ""
        
        for char in text:
            current_line += char
            if char in ['。', '！', '？']:
                lines.append(current_line)
                current_line = ""
            elif char in ['；', '：', '，', '、'] and len(current_line) >= max_chars:
                lines.append(current_line)
                current_line = ""
            elif len(current_line) >= max_chars:
                lines.append(current_line)
                current_line = ""
        
        if current_line.strip():
            lines.append(current_line)
        
        return lines if lines else [text]
    
    def generate_grid(self, scenes: list, book_title: str = "绘本", overlay_text: bool = False, grid_layout: str = "4x3") -> str:
        """
        生成网格布局的绘本 PDF（A4横放，紧密排列）
        每张卡片包含：图片（Qwen-Image 直接在图像中渲染文字）
        
        Args:
            scenes: 包含所有场景信息的列表
            book_title: 绘本标题
            overlay_text: 是否在 PDF 中叠加文字（默认关闭，因为 Qwen-Image 已嵌入文字）
            grid_layout: 网格布局选项，"2x2"（2列2行=4张/页）或 "4x3"（4列3行=12张/页）或 "5x4"（5列4行=20张/页）
        
        Returns:
            PDF 文件路径
        """
        layout_options = {
            "1x1": {"cols": 1, "rows": 1},
            "2x2": {"cols": 2, "rows": 2},
            "4x3": {"cols": 4, "rows": 3},
            "5x4": {"cols": 5, "rows": 4},
        }
        
        layout = layout_options.get(grid_layout, layout_options["4x3"])
        cols = layout["cols"]
        rows = layout["rows"]
        
        from datetime import datetime
        formatted_time = datetime.now().strftime("%Y%m%d%H%M")
        safe_title = self._sanitize_filename(book_title)
        filename = f"{safe_title}-{formatted_time}-{uuid.uuid4().hex[:8]}.pdf"
        output_path = os.path.join(self.output_dir, filename)
        
        cards_per_page = rows * cols
        
        print(f"\n📄 开始生成网格布局 PDF: {filename} ({cols}×{rows}，每页{cards_per_page}张)")
        print("-" * 50)
        
        try:
            from reportlab.lib.pagesizes import landscape
            
            if grid_layout == "1x1":
                c = canvas.Canvas(output_path, pagesize=A4)
                width, height = A4
            else:
                c = canvas.Canvas(output_path, pagesize=landscape(A4))
                width, height = landscape(A4)
            
            border_width = 1
            
            card_width = (width - (cols - 1) * border_width) / cols
            card_height = (height - (rows - 1) * border_width) / rows
            
            total_scenes = len(scenes)
            pages_needed = (total_scenes + cards_per_page - 1) // cards_per_page
            
            for page_idx in range(pages_needed):
                c.setFillColorRGB(1, 1, 1)
                c.rect(0, 0, width, height, fill=True)
                
                start_idx = page_idx * cards_per_page
                end_idx = min(start_idx + cards_per_page, total_scenes)
                
                for i in range(start_idx, end_idx):
                    scene = scenes[i]
                    card_idx = i - start_idx
                    
                    row = card_idx // cols
                    col = card_idx % cols
                    
                    card_x = col * (card_width + border_width)
                    card_y = height - (row + 1) * card_height - row * border_width
                    
                    c.setStrokeColorRGB(0.2, 0.2, 0.2)
                    c.setLineWidth(border_width)
                    c.rect(card_x, card_y, card_width, card_height)
                    
                    self._draw_image(c, card_x, card_y, card_width, card_height, scene)
                    
                    if overlay_text:
                        self._draw_text_on_image(c, card_x, card_y, card_width, card_height, scene)
                
                c.showPage()
            
            c.save()
            print("-" * 50)
            print(f"✅ PDF 生成完成: {output_path}")
            return output_path
            
        except Exception as e:
            print(f"❌ PDF 生成失败: {e}")
            import traceback
            traceback.print_exc()
            return None

    def generate_print_ready_square(
        self,
        scenes: list,
        book_title: str = "绘本",
        child_name: str = "宝贝",
        gender: str = "",
    ) -> str:
        """Generate a 210 mm square printer PDF with a 3 mm bleed and page frame.

        The print frame fills the full 216 x 216 mm page, including the bleed.
        The central 7:9 window matches the source illustration ratio, so the
        original story page fills it without cropping or whitespace.
        """
        trim_size = 210 * mm
        bleed = 3 * mm
        page_size = trim_size + 2 * bleed
        from datetime import datetime

        formatted_time = datetime.now().strftime("%Y%m%d%H%M")
        safe_title = self._sanitize_filename(book_title)
        filename = f"{safe_title}-print-210x210-bleed3-{formatted_time}-{uuid.uuid4().hex[:8]}.pdf"
        output_path = os.path.join(self.output_dir, filename)

        try:
            document = canvas.Canvas(output_path, pagesize=(page_size, page_size))
            self._draw_print_front_cover(document, page_size, book_title, child_name, gender)
            for scene in scenes:
                # The branded frame occupies both the trim and bleed areas.
                # Retain the neutral background as a safe fallback if an
                # installation omits the non-critical frame resource.
                if not self._draw_print_square_frame(document, page_size):
                    document.setFillColorRGB(0.96, 0.94, 0.89)
                    document.rect(0, 0, page_size, page_size, fill=True, stroke=False)

                # The supplied frame reserves a central 7:9 portrait window.
                # Generated story images use the same 1344x1728 (7:9) ratio,
                # so they touch all four edges without crop or letterboxing.
                content_width = page_size * PRINT_SQUARE_CONTENT_WIDTH_RATIO
                content_height = page_size * PRINT_SQUARE_CONTENT_HEIGHT_RATIO
                content_x = (page_size - content_width) / 2
                content_y = page_size * PRINT_SQUARE_CONTENT_BOTTOM_RATIO
                self._draw_image_contain(
                    document,
                    content_x,
                    content_y,
                    content_width,
                    content_height,
                    scene,
                )
                document.showPage()
            self._draw_print_back_cover(document, page_size)
            document.save()
            print(f"✅ 印厂版 PDF 生成完成: {output_path}")
            return output_path
        except Exception as exc:
            print(f"❌ 印厂版 PDF 生成失败: {exc}")
            return None

    def _draw_print_front_cover(
        self, document, page_size: float, book_title: str, child_name: str, gender: str
    ) -> None:
        """绘制方形封面首页，并在原图留白处写入标题和孩子姓名。"""
        cover_path = PRINT_COVER_GIRL_PATH if "女" in str(gender) else PRINT_COVER_BOY_PATH
        self._draw_image_cover(document, cover_path, 0, 0, page_size, page_size)

        title = (book_title or "绘本").strip()
        # 标题仅使用藤蔓围出的留白区域，避免压到树、天空等插画元素。
        title_font_size = 18 * mm
        title_max_width = page_size * 0.42
        title_lines = self._split_cover_title_into_two_lines(title)
        while (
            max(
                document.stringWidth(line, self.cover_title_font_name, title_font_size)
                for line in title_lines
            )
            > title_max_width
            and title_font_size > 6 * mm
        ):
            title_font_size -= 0.5 * mm
        title_leading = title_font_size * 1.16
        title_center_y = page_size * 0.55
        document.setFont(self.cover_title_font_name, title_font_size)
        document.setFillColorRGB(0.31, 0.22, 0.13)
        # 幼圆字体配合同色描边，保留圆润感并提升封面标题的饱满度。
        document.setStrokeColorRGB(0.31, 0.22, 0.13)
        document.setLineWidth(0.75 * mm)
        for index, line in enumerate(title_lines):
            text_width = document.stringWidth(line, self.cover_title_font_name, title_font_size)
            line_y = title_center_y + (len(title_lines) - 1 - index) * title_leading - title_leading / 2
            title_text = document.beginText((page_size - text_width) / 2, line_y)
            title_text.setFont(self.cover_title_font_name, title_font_size)
            title_text.setTextRenderMode(2)
            title_text.textOut(line)
            document.drawText(title_text)

        name = (child_name or "宝贝").strip()
        name_font_size = 9 * mm
        document.setFont(self.font_name, name_font_size)
        document.setFillColorRGB(0.36, 0.28, 0.19)
        name_width = document.stringWidth(name, self.font_name, name_font_size)
        name_text = document.beginText(page_size - name_width - page_size * 0.085, page_size * 0.075)
        name_text.setFont(self.font_name, name_font_size)
        name_text.setTextRenderMode(0)
        name_text.textOut(name)
        document.drawText(name_text)
        document.showPage()

    def _draw_print_back_cover(self, document, page_size: float) -> None:
        """绘制方形封底，并在品牌标识下方添加随机暖心语。"""
        self._draw_image_cover(document, PRINT_COVER_BACK_PATH, 0, 0, page_size, page_size)
        logo_width = page_size * 0.36
        logo_height = logo_width * 0.9
        document.drawImage(
            ImageReader(PRINT_COVER_LOGO_PATH),
            (page_size - logo_width) / 2,
            page_size * 0.41,
            width=logo_width,
            height=logo_height,
            preserveAspectRatio=True,
            mask="auto",
        )
        message = random.choice(PRINT_COVER_WARM_WORDS)
        font_size = 7 * mm
        document.setFont(self.font_name, font_size)
        document.setFillColorRGB(0.18, 0.31, 0.46)
        text_width = document.stringWidth(message, self.font_name, font_size)
        document.drawString((page_size - text_width) / 2, page_size * 0.34, message)
        document.showPage()

    def _draw_image_cover(self, document, image_path: str, x: float, y: float, width: float, height: float) -> None:
        """以居中裁切方式铺满封面，避免拉伸非方形原图。"""
        if not os.path.isfile(image_path):
            raise FileNotFoundError(f"封面资源不存在: {image_path}")
        reader = ImageReader(image_path)
        image_width, image_height = reader.getSize()
        if image_width <= 0 or image_height <= 0:
            raise ValueError(f"封面资源尺寸无效: {image_path}")
        scale = max(width / image_width, height / image_height)
        drawn_width = image_width * scale
        drawn_height = image_height * scale
        document.drawImage(
            reader,
            x + (width - drawn_width) / 2,
            y + (height - drawn_height) / 2,
            width=drawn_width,
            height=drawn_height,
            mask="auto",
        )

    @staticmethod
    def _split_cover_title_into_two_lines(text: str) -> list[str]:
        """将标题均衡拆为两行，优先在标点后换行。"""
        if len(text) <= 4:
            return [text or "绘本"]

        midpoint = len(text) / 2
        break_positions = [
            index + 1
            for index, char in enumerate(text)
            if char in "，、。！？；：" and 2 <= index + 1 <= len(text) - 2
        ]
        split_at = (
            min(break_positions, key=lambda index: abs(index - midpoint))
            if break_positions
            else (len(text) + 1) // 2
        )
        return [text[:split_at], text[split_at:]]

    @staticmethod
    def _draw_print_square_frame(document, page_size: float) -> bool:
        """Draw the bundled square print frame across the complete bleed page."""
        if not os.path.isfile(PRINT_SQUARE_FRAME_PATH):
            print(f"⚠️ 未找到印厂边框资源，使用纯色底图: {PRINT_SQUARE_FRAME_PATH}")
            return False
        try:
            document.drawImage(
                ImageReader(PRINT_SQUARE_FRAME_PATH),
                0,
                0,
                width=page_size,
                height=page_size,
                preserveAspectRatio=False,
                mask="auto",
            )
            return True
        except Exception as exc:
            print(f"⚠️ 印厂边框绘制失败，使用纯色底图: {exc}")
            return False

    def _draw_image_contain(self, c, x, y, width, height, scene):
        """Draw a full image without crop, centred in the square trim area."""
        local_path = scene.get("local_image_path")
        image_url = scene.get("image_url")
        image_source = local_path if local_path and os.path.isfile(local_path) else None
        if not image_source and image_url:
            image_source = self._download_image(image_url)
        if not image_source:
            self._draw_image_placeholder(c, x, y, width, height)
            return
        try:
            reader = ImageReader(image_source)
            image_width, image_height = reader.getSize()
            if image_width <= 0 or image_height <= 0:
                raise ValueError("invalid image dimensions")
            scale = min(width / image_width, height / image_height)
            drawn_width = image_width * scale
            drawn_height = image_height * scale
            c.drawImage(
                reader,
                x + (width - drawn_width) / 2,
                y + (height - drawn_height) / 2,
                width=drawn_width,
                height=drawn_height,
                mask="auto",
            )
        except Exception as exc:
            print(f"    ⚠️ 印厂版绘制图片出错: {exc}")
            self._draw_image_placeholder(c, x, y, width, height)
    
    def _draw_text_on_image(self, c, x, y, width, height, scene):
        """
        在图片上叠加文字（卡片底部区域）
        """
        text = scene.get("text", "")
        if not text:
            return
        
        text_margin = 8
        text_height = height * 0.35
        
        text_area_x = x + text_margin
        text_area_y = y + text_margin
        text_area_width = width - 2 * text_margin
        text_area_height = text_height - 2 * text_margin
        
        c.setFillColorRGB(1, 1, 1)
        c.setFillAlpha(0.8)
        c.rect(text_area_x, text_area_y, text_area_width, text_area_height, fill=True)
        c.setFillAlpha(1.0)
        
        font_size = 10
        if height > 200:
            font_size = 12
        if height > 250:
            font_size = 14
        
        c.setFont(self.font_name, font_size)
        
        lines = self._wrap_text_by_width(c, text, text_area_width, font_size)
        line_spacing = font_size * 1.4
        
        current_y = text_area_y + text_area_height - font_size
        
        for line in lines:
            if current_y < text_area_y:
                break
            c.setFillColorRGB(0.1, 0.1, 0.1)
            c.drawString(text_area_x, current_y, line)
            current_y -= line_spacing
    
    def _download_image(self, url: str) -> BytesIO:
        """下载图像"""
        try:
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
            }
            response = requests.get(url, timeout=60, headers=headers)
            response.raise_for_status()
            return BytesIO(response.content)
        except Exception as e:
            return None
    
    def _sanitize_filename(self, filename: str) -> str:
        """清理文件名中的非法字符"""
        illegal_chars = ['\\', '/', ':', '*', '?', '"', '<', '>', '|']
        for char in illegal_chars:
            filename = filename.replace(char, '_')
        return filename[:50]
