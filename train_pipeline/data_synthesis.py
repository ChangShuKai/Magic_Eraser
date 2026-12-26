import glob
import math
import os
import random
import sys
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont
import torch
from torch.utils.data import Dataset

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(BASE_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from doc_preprocessor import normalize_illumination_and_whiten


FONT_DIR = os.path.join(BASE_DIR, "assets", "fonts")


def _discover_fonts() -> Tuple[List[str], List[str]]:
    print_candidates = [
        os.path.join(FONT_DIR, "NotoSansTC-Regular.otf"),
        os.path.join(FONT_DIR, "NotoSerifTC-Regular.otf"),
    ]
    hw_candidates = [
        os.path.join(FONT_DIR, "ChenYuluoyan-Thin-Monospaced.ttf"),
        os.path.join(FONT_DIR, "Iansui-Regular.ttf"),
        os.path.join(FONT_DIR, "LXGWWenKaiTC-Regular.ttf"),
    ]
    print_fonts = [p for p in print_candidates if os.path.exists(p) and os.path.getsize(p) > 100_000]
    hw_fonts = [p for p in hw_candidates if os.path.exists(p) and os.path.getsize(p) > 100_000]
    return print_fonts, hw_fonts


class ExamRestorationSynthesizer:
    """
    Generates realistic (degraded_rgb, clean_white_rgb, hw_mask) triplets covering:
      - Clean white scans, gray/recycled paper, uneven camera lighting & cast shadows
      - Warm/cool white balance, JPEG compression, lens/motion blur, bleed-through
      - Red/blue/black ballpoint & gel pens, graphite pencil, translucent highlighters
      - Real CJK handwriting fonts + procedural Bezier scribbles/checkmarks/cross-outs
      - Multi-scale fonts, tables, formulas, charts, and colored printed badges
    """

    PRINT_CORPUS = (
        "一、單一選擇題（每題2分，共70分）下列關於原子構造的敘述，何者正確？"
        "附圖為某物質加熱時間與溫度變化之關係圖，甲、乙、丙三鋁塊質量比為何？"
        "設一等差數列的公差為d，已知首項為57，試求第n項與前10項總和。"
        "若函數 y = ax + b 的圖形通過點(2, -5)，則下列關係何者正確？"
        "請比較左、右兩側溶液濃度及滲透作用方向，選出錯誤的選項。1234567890"
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz+-×÷=≠≤≥√∠△○%"
    )
    HW_CORPUS = (
        "解設原長為x公分可得100×S×80=300×16=>S=0.6甲乙丙面積比2:3:6"
        "答案選C因為摩擦力與正向力成正比選項A錯誤B正確D不一定"
        "2x+3y=15代入得x=3,y=3a=1,b=-3驗算正確姓名張書愷座號10"
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+-=÷×()"
    )

    def __init__(self, patch_size: int = 512, real_clean_dir: Optional[str] = None):
        self.patch_size = patch_size
        self.print_fonts, self.hw_fonts = _discover_fonts()
        if not self.hw_fonts:
            print(
                "[WARN] No handwriting fonts found in train_pipeline/assets/fonts! "
                "Run `python train_pipeline/download_assets.py` first. Falling back to procedural strokes + print fonts."
            )

        self._font_cache: Dict[Tuple[str, int], ImageFont.FreeTypeFont] = {}
        self.real_clean_paths: List[str] = []
        self._page_cache: Dict[str, np.ndarray] = {}
        if real_clean_dir and os.path.isdir(real_clean_dir):
            self.real_clean_paths = sorted(
                glob.glob(os.path.join(real_clean_dir, "*.png"))
                + glob.glob(os.path.join(real_clean_dir, "*.jpg"))
            )

    def _get_font(self, path: Optional[str], size: int) -> ImageFont.ImageFont:
        if path is None:
            pool = self.print_fonts
            path = random.choice(pool) if pool else None
        if path is None:
            return ImageFont.load_default()
        key = (path, size)
        if key not in self._font_cache:
            try:
                self._font_cache[key] = ImageFont.truetype(path, size)
            except Exception:
                return ImageFont.load_default()
        return self._font_cache[key]

    def _sample_text(self, corpus: str, min_len: int, max_len: int) -> str:
        n = random.randint(min_len, max_len)
        if random.random() < 0.65 and len(corpus) > n + 2:
            start = random.randint(0, len(corpus) - n - 1)
            return corpus[start : start + n]
        return "".join(random.choices(corpus, k=n))

    def _get_cached_page(self, path: str) -> Optional[np.ndarray]:
        if path not in self._page_cache:
            img = cv2.imread(path, cv2.IMREAD_COLOR)
            if img is None:
                return None
            if len(self._page_cache) >= 8:
                # Bound memory cache cleanly
                self._page_cache.pop(next(iter(self._page_cache)))
            self._page_cache[path] = img
        return self._page_cache[path]

    def create_clean_exam_patch(self) -> np.ndarray:
        """Return RGB uint8 clean exam patch with pure white background [249..255]."""
        ps = self.patch_size
        # Mix real clean exam paper crops (with multi-scale resizing!) and rich synthetic layouts
        if self.real_clean_paths and random.random() < 0.55:
            page_path = random.choice(self.real_clean_paths)
            page = self._get_cached_page(page_path)
            if page is not None:
                ph, pw = page.shape[:2]
                scale = random.uniform(0.50, 1.35)
                crop_src = int(round(ps / scale))
                crop_src = max(192, min(crop_src, min(ph, pw)))
                patch = None
                for _ in range(8):
                    x0 = random.randint(0, max(0, pw - crop_src))
                    y0 = random.randint(0, max(0, ph - crop_src))
                    cand = page[y0 : y0 + crop_src, x0 : x0 + crop_src]
                    # Prefer patches with printed content (~75% of time)
                    if np.mean(cand < 210) > 0.015 or random.random() < 0.25:
                        patch = cand
                        break
                if patch is None:
                    patch = page[0:crop_src, 0:crop_src]
                interp = cv2.INTER_AREA if crop_src > ps else cv2.INTER_CUBIC
                patch = cv2.resize(patch, (ps, ps), interpolation=interp)
                patch = normalize_illumination_and_whiten(patch, target_bg=254.0, strength=0.75)
                return cv2.cvtColor(patch, cv2.COLOR_BGR2RGB)

        # Synthetic clean exam patch (RGB white paper)
        bg_val = random.randint(249, 255)
        img = Image.new("RGB", (ps, ps), (bg_val, bg_val, bg_val))
        draw = ImageDraw.Draw(img)

        # 1. Optional colored printed header/badge (teaches model NOT to erase colored printed headers!)
        if random.random() < 0.25:
            badge_col = random.choice(
                [(90, 165, 220), (70, 145, 200), (110, 180, 145), (225, 235, 245), (210, 210, 215)]
            )
            by = random.randint(0, ps // 3)
            bh = random.randint(36, 95)
            draw.rectangle([0, by, ps, by + bh], fill=badge_col)
            if random.random() < 0.6:
                bx = random.randint(20, ps // 2)
                br = random.randint(22, 48)
                draw.ellipse([bx, by + 4, bx + br * 2, by + 4 + br * 2], fill=(65, 145, 205))
                f_hdr = self._get_font(random.choice(self.print_fonts) if self.print_fonts else None, random.randint(24, 38))
                draw.text((bx + 12, by + 12), "3-5 基礎練習", fill=(255, 255, 255), font=f_hdr)

        # 2. Printed diagrams, tables, grids, axes, shaded bulbs/shapes
        if random.random() < 0.65:
            kind = random.choice(["table", "axes", "parabola", "bar_chart", "grid", "shaded_shapes"])
            ink_gray = random.randint(10, 55)
            ink = (ink_gray, ink_gray, ink_gray)
            if kind == "table":
                tx, ty = random.randint(30, 140), random.randint(60, 240)
                rows, cols = random.randint(2, 4), random.randint(3, 5)
                cw = random.randint(55, 95)
                ch = random.randint(32, 48)
                lw = random.randint(1, 2)
                for r in range(rows + 1):
                    draw.line([(tx, ty + r * ch), (tx + cols * cw, ty + r * ch)], fill=ink, width=lw)
                for c in range(cols + 1):
                    draw.line([(tx + c * cw, ty), (tx + c * cw, ty + rows * ch)], fill=ink, width=lw)
                f_cell = self._get_font(random.choice(self.print_fonts) if self.print_fonts else None, random.randint(16, 24))
                for r in range(rows):
                    for c in range(cols):
                        draw.text((tx + c * cw + 8, ty + r * ch + 6), random.choice(["甲", "乙", "10", "50%", "30", "水"]), fill=ink, font=f_cell)
            elif kind == "axes":
                cx, cy = random.randint(120, 380), random.randint(140, 380)
                draw.line([(cx, 30), (cx, ps - 30)], fill=ink, width=2)
                draw.line([(30, cy), (ps - 30, cy)], fill=ink, width=2)
                pts = sorted([(random.randint(40, ps - 40), random.randint(40, ps - 40)) for _ in range(5)], key=lambda p: p[0])
                draw.line(pts, fill=ink, width=2)
            elif kind == "parabola":
                cx, cy = random.randint(180, 320), random.randint(260, 420)
                draw.line([(cx, 30), (cx, ps - 30)], fill=ink, width=2)
                draw.line([(30, cy), (ps - 30, cy)], fill=ink, width=2)
                a = random.uniform(-0.015, 0.015)
                pts = []
                for px in range(40, ps - 40, 4):
                    py = int(cy - a * (px - cx) ** 2)
                    if 20 <= py <= ps - 20:
                        pts.append((px, py))
                if len(pts) > 2:
                    draw.line(pts, fill=ink, width=2)
            elif kind == "bar_chart":
                by = random.randint(320, 440)
                draw.line([(50, by), (ps - 40, by)], fill=ink, width=2)
                for bx in range(70, ps - 80, 45):
                    bh = random.randint(30, 180)
                    sh = random.randint(90, 200)
                    draw.rectangle([bx, by - bh, bx + 26, by], fill=(sh, sh, sh), outline=ink, width=2)
            elif kind == "grid":
                step = random.randint(20, 40)
                gcol = random.randint(135, 195)
                for g in range(0, ps, step):
                    draw.line([(0, g), (ps, g)], fill=(gcol, gcol, gcol), width=1)
                    draw.line([(g, 0), (g, ps)], fill=(gcol, gcol, gcol), width=1)
            elif kind == "shaded_shapes":
                for _ in range(random.randint(2, 4)):
                    x, y = random.randint(40, ps - 150), random.randint(40, ps - 150)
                    r = random.randint(45, 110)
                    sh = random.randint(20, 180)
                    draw.ellipse([x, y, x + r, y + r], fill=(sh, sh, sh) if random.random() < 0.45 else None, outline=ink, width=2)

        # 3. Printed multi-scale text, question numbers, and ( ) answer brackets
        font_path = random.choice(self.print_fonts) if self.print_fonts else None
        font_size = random.randint(16, 46)
        font = self._get_font(font_path, font_size)
        line_h = int(font_size * random.uniform(1.35, 1.75))
        y = random.randint(12, 40)
        q_num = random.randint(1, 35)
        while y < ps - line_h:
            ink_v = random.randint(5, 65)
            ink = (ink_v, ink_v, ink_v)
            x = random.randint(12, 48)
            if random.random() < 0.45:
                prefix = f"{q_num}. (   ) "
                q_num += 1
            elif random.random() < 0.45:
                prefix = random.choice(["(A) ", "(B) ", "(C) ", "(D) ", "答：_______  "])
            else:
                prefix = ""
            txt = prefix + self._sample_text(self.PRINT_CORPUS, 8, 22)
            draw.text((x, y), txt, fill=ink, font=font)
            y += line_h

        arr = np.array(img, dtype=np.uint8)
        if random.random() < 0.4:
            arr = cv2.GaussianBlur(arr, (3, 3), random.uniform(0.2, 0.55))
        return arr

    @staticmethod
    def _sample_pen_color(ink_kind: str) -> Tuple[int, int, int]:
        if ink_kind == "blue":
            return (
                random.randint(10, 55),
                random.randint(45, 125),
                random.randint(140, 235),
            )
        if ink_kind == "red":
            return (
                random.randint(165, 240),
                random.randint(18, 70),
                random.randint(22, 85),
            )
        if ink_kind == "black":
            v = random.randint(14, 58)
            return (v + random.randint(-4, 4), v + random.randint(-4, 4), v + random.randint(-4, 4))
        if ink_kind == "pencil":
            v = random.randint(75, 145)
            return (v, v, v + random.randint(-3, 3))
        # highlighter
        return random.choice([
            (255, 242, 75),
            (255, 130, 185),
            (120, 245, 130),
            (110, 215, 255),
        ])

    def _draw_bezier_stroke(
        self,
        ink_rgb: np.ndarray,
        ink_alpha: np.ndarray,
        pts: List[Tuple[float, float]],
        color: Tuple[int, int, int],
        width: int,
        opacity: float,
    ) -> None:
        """Draw smooth interpolated pen path onto ink_rgb + ink_alpha buffers."""
        if len(pts) < 2:
            return
        dense: List[Tuple[int, int]] = []
        for i in range(len(pts) - 1):
            x0, y0 = pts[i]
            x1, y1 = pts[i + 1]
            cx = (x0 + x1) * 0.5 + random.uniform(-6, 6)
            cy = (y0 + y1) * 0.5 + random.uniform(-6, 6)
            steps = max(4, int(math.hypot(x1 - x0, y1 - y0) / 4))
            for t in np.linspace(0.0, 1.0, steps, endpoint=(i == len(pts) - 2)):
                bx = (1 - t) ** 2 * x0 + 2 * (1 - t) * t * cx + t ** 2 * x1
                by = (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cy + t ** 2 * y1
                dense.append((int(round(bx)), int(round(by))))

        poly = np.array(dense, dtype=np.int32).reshape(-1, 1, 2)
        layer_a = np.zeros_like(ink_alpha)
        cv2.polylines(layer_a, [poly], False, float(opacity), thickness=width, lineType=cv2.LINE_AA)
        # Update composite buffers
        sel = layer_a > 0.01
        w = layer_a[sel]
        for c in range(3):
            ink_rgb[sel, c] = ink_rgb[sel, c] * (1.0 - w) + color[c] * w
        ink_alpha[sel] = np.clip(ink_alpha[sel] + w * (1.0 - ink_alpha[sel]), 0.0, 1.0)

    def add_realistic_handwriting(
        self, clean_rgb: np.ndarray
    ) -> Tuple[np.ndarray, np.ndarray]:
        """
        Overlay realistic handwriting (red/blue/black pen, pencil, highlighter, scribbles, checkmarks)
        onto clean_rgb, returning (inked_rgb uint8, hw_mask float32 [0,1]).
        """
        ps = self.patch_size
        base_f = clean_rgb.astype(np.float32)

        # Accumulate opaque/semi-opaque pen ink and translucent highlighter ink separately
        pen_rgb = np.zeros((ps, ps, 3), dtype=np.float32)
        pen_alpha = np.zeros((ps, ps), dtype=np.float32)
        hl_mask = np.zeros((ps, ps), dtype=np.float32)
        hl_tint = np.ones((ps, ps, 3), dtype=np.float32)

        hw_font_pool = self.hw_fonts if self.hw_fonts else self.print_fonts

        # 1. Handwritten text blocks (using true handwriting fonts with per-char jitter)
        num_text_blocks = random.randint(2, 7)
        for _ in range(num_text_blocks):
            ink_kind = random.choices(["blue", "red", "black", "pencil"], weights=[0.42, 0.30, 0.16, 0.12])[0]
            color = self._sample_pen_color(ink_kind)
            opacity = random.uniform(0.62, 0.96) if ink_kind != "pencil" else random.uniform(0.45, 0.78)

            font_path = random.choice(hw_font_pool) if hw_font_pool else None
            fsize = random.randint(18, 46)
            font = self._get_font(font_path, fsize)

            txt = self._sample_text(self.HW_CORPUS, 2, 12)
            txt_layer = Image.new("L", (ps, ps), 0)
            td = ImageDraw.Draw(txt_layer)

            cur_x = random.randint(8, max(20, ps - 160))
            cur_y = random.randint(8, max(20, ps - 60))
            slope = random.uniform(-0.12, 0.12)
            sw = random.randint(0, 1) if fsize < 34 else random.randint(0, 2)
            for ch in txt:
                jx = cur_x + random.randint(-2, 2)
                jy = cur_y + int((cur_x - 20) * slope * 0.25) + random.randint(-3, 3)
                if 0 <= jx < ps - 10 and 0 <= jy < ps - 10:
                    try:
                        td.text((jx, jy), ch, fill=255, font=font, stroke_width=sw, stroke_fill=255)
                    except Exception:
                        td.text((jx, jy), ch, fill=255, font=font)
                adv = int(fsize * random.uniform(0.55, 0.92))
                cur_x += adv
                if cur_x > ps - 20:
                    break

            angle = random.uniform(-16, 16)
            if abs(angle) > 1.5:
                txt_layer = txt_layer.rotate(angle, resample=Image.BICUBIC, center=(ps // 2, ps // 2))

            alpha_np = (np.array(txt_layer, dtype=np.float32) / 255.0) * opacity
            if ink_kind == "pencil":
                # Graphite paper-tooth grain
                grain = np.random.uniform(0.45, 1.0, size=(ps, ps)).astype(np.float32)
                alpha_np *= grain

            sel = alpha_np > 0.02
            w = alpha_np[sel]
            for c in range(3):
                pen_rgb[sel, c] = pen_rgb[sel, c] * (1.0 - w) + color[c] * w
            pen_alpha[sel] = np.clip(pen_alpha[sel] + w * (1.0 - pen_alpha[sel]), 0.0, 1.0)

        # 2. Procedural handwriting strokes: checkmarks, crosses, circles, underlines, scribbles
        num_strokes = random.randint(2, 8)
        for _ in range(num_strokes):
            ink_kind = random.choices(["red", "blue", "black", "pencil"], weights=[0.42, 0.36, 0.14, 0.08])[0]
            color = self._sample_pen_color(ink_kind)
            opacity = random.uniform(0.65, 0.96) if ink_kind != "pencil" else random.uniform(0.5, 0.8)
            width = random.randint(1, 5)
            shape = random.choice(["squiggle", "check", "cross", "circle", "underline", "scratch_out"])

            if shape == "check":
                cx, cy = random.randint(40, ps - 80), random.randint(40, ps - 80)
                sz = random.randint(22, 65)
                pts = [(cx, cy), (cx + sz * 0.35, cy + sz * 0.45), (cx + sz * 1.15, cy - sz * 0.55)]
                self._draw_bezier_stroke(pen_rgb, pen_alpha, pts, color, width, opacity)
            elif shape == "cross":
                cx, cy = random.randint(40, ps - 80), random.randint(40, ps - 80)
                sz = random.randint(20, 50)
                self._draw_bezier_stroke(pen_rgb, pen_alpha, [(cx, cy), (cx + sz, cy + sz)], color, width, opacity)
                self._draw_bezier_stroke(pen_rgb, pen_alpha, [(cx + sz, cy), (cx, cy + sz)], color, width, opacity)
            elif shape == "underline":
                ux = random.randint(20, ps // 2)
                uy = random.randint(30, ps - 30)
                uw = random.randint(60, 220)
                pts = [(ux + i * uw / 4.0, uy + random.uniform(-3, 3)) for i in range(5)]
                self._draw_bezier_stroke(pen_rgb, pen_alpha, pts, color, width, opacity)
            elif shape == "circle":
                cx, cy = random.randint(50, ps - 50), random.randint(50, ps - 50)
                rx, ry = random.randint(14, 48), random.randint(12, 36)
                layer_a = np.zeros_like(pen_alpha)
                cv2.ellipse(layer_a, (cx, cy), (rx, ry), random.uniform(-25, 25), 0, 350, float(opacity), width, cv2.LINE_AA)
                sel = layer_a > 0.01
                w = layer_a[sel]
                for c in range(3):
                    pen_rgb[sel, c] = pen_rgb[sel, c] * (1.0 - w) + color[c] * w
                pen_alpha[sel] = np.clip(pen_alpha[sel] + w * (1.0 - pen_alpha[sel]), 0.0, 1.0)
            elif shape == "scratch_out":
                # Dense zigzag cross-out overlapping printed brackets/text
                sx, sy = random.randint(30, ps - 140), random.randint(30, ps - 80)
                sw_box, sh_box = random.randint(28, 90), random.randint(18, 42)
                pts = []
                for k in range(random.randint(6, 11)):
                    px = sx + (k / 9.0) * sw_box + random.uniform(-5, 5)
                    py = sy + (0 if k % 2 == 0 else sh_box) + random.uniform(-4, 4)
                    pts.append((px, py))
                self._draw_bezier_stroke(pen_rgb, pen_alpha, pts, color, random.randint(2, 5), opacity)
            else:
                bx, by = random.randint(40, ps - 140), random.randint(40, ps - 90)
                pts = [(bx, by)]
                for _ in range(random.randint(2, 5)):
                    nx = int(np.clip(pts[-1][0] + random.randint(-60, 75), 10, ps - 10))
                    ny = int(np.clip(pts[-1][1] + random.randint(-35, 40), 10, ps - 10))
                    pts.append((nx, ny))
                self._draw_bezier_stroke(pen_rgb, pen_alpha, pts, color, width, opacity)

        # 3. Optional translucent highlighter stroke (multiplicative blending)
        if random.random() < 0.35:
            hl_col = self._sample_pen_color("highlighter")
            hx0, hy0 = random.randint(20, ps - 200), random.randint(30, ps - 40)
            hx1, hy1 = min(ps - 10, hx0 + random.randint(80, 240)), hy0 + random.randint(-12, 12)
            hl_a = np.zeros((ps, ps), dtype=np.float32)
            cv2.line(hl_a, (hx0, hy0), (hx1, hy1), 1.0, thickness=random.randint(14, 24), lineType=cv2.LINE_AA)
            sel = hl_a > 0.05
            strength = random.uniform(0.55, 0.85)
            for c in range(3):
                target_mult = hl_col[c] / 255.0
                hl_tint[sel, c] *= 1.0 - hl_a[sel] * strength * (1.0 - target_mult)
            hl_mask = np.maximum(hl_mask, hl_a * strength)

        # Slight ink bleed / anti-aliasing blur on pen alpha
        if random.random() < 0.7:
            k_sigma = random.uniform(0.25, 0.65)
            pen_alpha = cv2.GaussianBlur(pen_alpha, (3, 3), k_sigma)
            pen_rgb = cv2.GaussianBlur(pen_rgb, (3, 3), k_sigma)

        # Apply highlighter multiplicatively first, then opaque pen strokes on top
        inked = base_f * hl_tint
        inked = inked * (1.0 - pen_alpha[..., None]) + pen_rgb * pen_alpha[..., None]
        inked = np.clip(inked, 0, 255).astype(np.uint8)

        # Total handwriting supervision mask (union of pen strokes & highlighters)
        hw_mask = np.clip(np.maximum(pen_alpha, hl_mask * 0.85), 0.0, 1.0)
        # Convert to clean soft-binary mask (core=1, subtle edge)
        hw_mask = np.clip((hw_mask > 0.08).astype(np.float32) * 0.7 + hw_mask * 0.3, 0.0, 1.0)
        return inked, hw_mask

    def apply_real_world_degradation(
        self, inked_rgb: np.ndarray, clean_rgb: np.ndarray
    ) -> np.ndarray:
        """
        Simulate everyday imperfect user inputs ONLY on the input image:
          - Gray / recycled / yellowed paper albedo
          - Uneven camera lighting gradients & soft cast hand/phone shadows
          - Color temperature cast & paper fiber noise
          - Bleed-through from reverse side of paper
          - Camera blur, downscale/upscale compression, sensor noise, JPEG artifacts
          - Random partial preprocessor flattening (so model excels both raw & pre-whitened)
        """
        ps = self.patch_size
        out = inked_rgb.astype(np.float32)

        # 1. Optional faint bleed-through from reverse side (mirrored ghost text)
        if random.random() < 0.25:
            ghost = cv2.flip(clean_rgb, 1).astype(np.float32)
            ghost_alpha = random.uniform(0.04, 0.11)
            # Only darken where ghost has ink
            out = out * (1.0 - ghost_alpha * (1.0 - ghost / 255.0))

        # 2. Paper color & grayness (multiplicative reflectance)
        regime = random.choices(
            ["clean_scan", "gray_paper", "phone_shadow", "warm_cool_photo"],
            weights=[0.18, 0.28, 0.34, 0.20],
        )[0]

        if regime == "clean_scan":
            paper_tint = np.array([random.uniform(0.93, 1.0)] * 3, dtype=np.float32)
        elif regime == "gray_paper":
            base_g = random.uniform(0.58, 0.86)
            paper_tint = np.array(
                [base_g + random.uniform(-0.03, 0.03) for _ in range(3)], dtype=np.float32
            )
        elif regime == "warm_cool_photo":
            if random.random() < 0.65:  # warm tungsten
                paper_tint = np.array([random.uniform(0.84, 0.96), random.uniform(0.78, 0.90), random.uniform(0.64, 0.80)], dtype=np.float32)
            else:  # cool fluorescent / overcast
                paper_tint = np.array([random.uniform(0.68, 0.84), random.uniform(0.76, 0.90), random.uniform(0.82, 0.96)], dtype=np.float32)
        else:  # phone_shadow
            paper_tint = np.array([random.uniform(0.78, 0.95), random.uniform(0.76, 0.93), random.uniform(0.70, 0.90)], dtype=np.float32)

        # Smooth paper fiber noise
        low_res = np.random.normal(1.0, random.uniform(0.01, 0.035), (ps // 8, ps // 8, 1)).astype(np.float32)
        fiber = cv2.resize(low_res, (ps, ps), interpolation=cv2.INTER_CUBIC)[..., None]
        illumination = paper_tint.reshape(1, 1, 3) * fiber

        # 3. Uneven directional lighting gradient & cast polygon shadows
        yy, xx = np.mgrid[0:ps, 0:ps].astype(np.float32) / float(ps)
        if regime in ("phone_shadow", "warm_cool_photo") or random.random() < 0.55:
            gx = random.uniform(-0.35, 0.35)
            gy = random.uniform(-0.35, 0.35)
            grad = np.clip(1.0 + gx * (xx - 0.5) + gy * (yy - 0.5), 0.55, 1.15)
            illumination = illumination * grad[..., None]

        if regime == "phone_shadow" or random.random() < 0.45:
            # Cast shadow polygon with soft Gaussian edge + subtle cool blue shadow tint
            sh_mask = np.zeros((ps, ps), dtype=np.float32)
            p1 = (random.randint(-ps // 2, ps), random.randint(-ps // 2, ps))
            p2 = (random.randint(0, ps + ps // 2), random.randint(-ps // 2, ps))
            p3 = (random.randint(0, ps + ps // 2), random.randint(0, ps + ps // 2))
            p4 = (random.randint(-ps // 2, ps), random.randint(0, ps + ps // 2))
            cv2.fillPoly(sh_mask, [np.array([p1, p2, p3, p4], dtype=np.int32)], 1.0)
            blur_k = random.choice([31, 51, 81, 111])
            sh_mask = cv2.GaussianBlur(sh_mask, (blur_k, blur_k), blur_k * 0.35)
            dark_factor = random.uniform(0.38, 0.72)
            shadow_tint = np.array([dark_factor * 0.94, dark_factor * 0.98, dark_factor * 1.06], dtype=np.float32)
            illumination = illumination * (1.0 - sh_mask[..., None]) + illumination * shadow_tint.reshape(1, 1, 3) * sh_mask[..., None]

        out = np.clip(out * illumination, 0, 255)

        # 4. Optional partial illumination pre-normalization (simulating imperfect preprocessor output)
        if regime != "clean_scan" and random.random() < 0.32:
            out_bgr = cv2.cvtColor(out.astype(np.uint8), cv2.COLOR_RGB2BGR)
            pre_bgr = normalize_illumination_and_whiten(out_bgr, target_bg=252.0, strength=random.uniform(0.55, 0.92))
            out = cv2.cvtColor(pre_bgr, cv2.COLOR_BGR2RGB).astype(np.float32)

        # 5. Camera lens defocus / motion blur / low-res messenger compression
        if random.random() < 0.45:
            if random.random() < 0.7:
                out = cv2.GaussianBlur(out, (3, 3), random.uniform(0.3, 1.15))
            else:
                k = random.choice([3, 5])
                kern = np.zeros((k, k), dtype=np.float32)
                if random.random() < 0.5:
                    kern[k // 2, :] = 1.0 / k
                else:
                    kern[:, k // 2] = 1.0 / k
                out = cv2.filter2D(out, -1, kern)

        if random.random() < 0.35:
            ds = random.uniform(0.45, 0.85)
            small = cv2.resize(out, (int(ps * ds), int(ps * ds)), interpolation=cv2.INTER_AREA)
            out = cv2.resize(small, (ps, ps), interpolation=cv2.INTER_CUBIC)

        # 6. Sensor noise & JPEG compression artifacts
        if random.random() < 0.65:
            sigma = random.uniform(1.5, 8.5)
            noise = np.random.normal(0.0, sigma, out.shape).astype(np.float32)
            # Slight color noise
            chroma_n = np.random.normal(0.0, sigma * 0.4, (ps, ps, 3)).astype(np.float32)
            out = np.clip(out + noise + chroma_n, 0, 255)

        out_u8 = np.clip(out, 0, 255).astype(np.uint8)
        if random.random() < 0.70:
            q = random.randint(45, 92)
            bgr = cv2.cvtColor(out_u8, cv2.COLOR_RGB2BGR)
            _, enc = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, q])
            dec = cv2.imdecode(enc, cv2.IMREAD_COLOR)
            out_u8 = cv2.cvtColor(dec, cv2.COLOR_BGR2RGB)

        return out_u8

    def generate_sample(self) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        clean_rgb = self.create_clean_exam_patch()
        inked_rgb, hw_mask = self.add_realistic_handwriting(clean_rgb)
        degraded_rgb = self.apply_real_world_degradation(inked_rgb, clean_rgb)
        return degraded_rgb, clean_rgb, hw_mask


class SyntheticExamDataset(Dataset):
    """PyTorch Dataset wrapping ExamRestorationSynthesizer, returning (input_3ch, target_3ch, mask_1ch)."""

    def __init__(
        self,
        length: int = 2000,
        patch_size: int = 512,
        real_clean_dir: Optional[str] = None,
        deterministic_seed: Optional[int] = None,
    ):
        self.length = length
        self.patch_size = patch_size
        self.deterministic_seed = deterministic_seed
        self.synth = ExamRestorationSynthesizer(patch_size=patch_size, real_clean_dir=real_clean_dir)

    def __len__(self) -> int:
        return self.length

    def __getitem__(self, idx: int) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        if self.deterministic_seed is not None:
            py_state = random.getstate()
            np_state = np.random.get_state()
            random.seed(self.deterministic_seed + idx * 101)
            np.random.seed((self.deterministic_seed + idx * 101) % (2**32 - 1))
            inp_rgb, tgt_rgb, hw_mask = self.synth.generate_sample()
            random.setstate(py_state)
            np.random.set_state(np_state)
        else:
            inp_rgb, tgt_rgb, hw_mask = self.synth.generate_sample()

        inp_t = torch.from_numpy(inp_rgb.transpose(2, 0, 1)).float() / 255.0
        tgt_t = torch.from_numpy(tgt_rgb.transpose(2, 0, 1)).float() / 255.0
        msk_t = torch.from_numpy(hw_mask[None, ...]).float()
        return inp_t, tgt_t, msk_t


if __name__ == "__main__":
    synth = ExamRestorationSynthesizer(patch_size=512, real_clean_dir=os.path.join(REPO_ROOT, "real_data", "target"))
    inp, tgt, msk = synth.generate_sample()
    Image.fromarray(inp).save(os.path.join(BASE_DIR, "test_input.png"))
    Image.fromarray(tgt).save(os.path.join(BASE_DIR, "test_target.png"))
    Image.fromarray((msk * 255).astype(np.uint8)).save(os.path.join(BASE_DIR, "test_mask.png"))
    print("Saved realistic sample triplets: test_input.png, test_target.png, test_mask.png")
