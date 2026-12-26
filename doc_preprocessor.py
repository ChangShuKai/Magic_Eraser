import io
import math
from typing import Dict, Optional, Tuple, Union

import cv2
import numpy as np

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None
    ImageOps = None


def decode_image_bytes_exif(image_bytes: bytes) -> Optional[np.ndarray]:
    """
    Decode raw image bytes with automatic EXIF orientation correction.
    Alpha channels (if PNG/WebP has transparency) are composited onto white paper.
    Returns OpenCV BGR uint8 numpy array, or None on failure.
    """
    if not image_bytes:
        return None
    if Image is not None and ImageOps is not None:
        try:
            pil_img = Image.open(io.BytesIO(image_bytes))
            pil_img = ImageOps.exif_transpose(pil_img)
            if pil_img.mode in ("RGBA", "LA") or (
                pil_img.mode == "P" and "transparency" in pil_img.info
            ):
                rgba = pil_img.convert("RGBA")
                white_bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                pil_img = Image.alpha_composite(white_bg, rgba).convert("RGB")
            else:
                pil_img = pil_img.convert("RGB")
            rgb = np.array(pil_img, dtype=np.uint8)
            return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        except Exception:
            pass
    nparr = np.frombuffer(image_bytes, np.uint8)
    return cv2.imdecode(nparr, cv2.IMREAD_COLOR)


def load_image_exif(path_or_bytes: Union[str, bytes]) -> Optional[np.ndarray]:
    """Load an image file path (Unicode-safe) or bytes with EXIF orientation fix."""
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return decode_image_bytes_exif(bytes(path_or_bytes))
    try:
        with open(path_or_bytes, "rb") as f:
            return decode_image_bytes_exif(f.read())
    except Exception:
        return None


def _order_quad_points(pts: np.ndarray) -> np.ndarray:
    rect = np.zeros((4, 2), dtype="float32")
    s = pts.sum(axis=1)
    rect[0] = pts[np.argmin(s)]  # top-left
    rect[2] = pts[np.argmax(s)]  # bottom-right
    diff = np.diff(pts, axis=1)
    rect[1] = pts[np.argmin(diff)]  # top-right
    rect[3] = pts[np.argmax(diff)]  # bottom-left
    return rect


def _quad_angles_valid(rect: np.ndarray, min_deg: float = 55.0, max_deg: float = 125.0) -> bool:
    for i in range(4):
        p_prev = rect[(i - 1) % 4]
        p_curr = rect[i]
        p_next = rect[(i + 1) % 4]
        v1 = p_prev - p_curr
        v2 = p_next - p_curr
        n1 = np.linalg.norm(v1)
        n2 = np.linalg.norm(v2)
        if n1 < 10 or n2 < 10:
            return False
        cos_a = float(np.clip(np.dot(v1, v2) / (n1 * n2), -1.0, 1.0))
        deg = math.degrees(math.acos(cos_a))
        if deg < min_deg or deg > max_deg:
            return False
    return True


def _try_perspective_crop(image_bgr: np.ndarray) -> Tuple[np.ndarray, bool]:
    """
    Safely detect and warp a physical paper sheet photographed over a darker desk/table.
    Never crops into printed tables/boxes inside an already-cropped exam scan.
    """
    h, w = image_bgr.shape[:2]
    max_probe = 640.0
    ratio = max(h, w) / max_probe
    if ratio > 1.0:
        small = cv2.resize(
            image_bgr, (max(32, int(round(w / ratio))), max(32, int(round(h / ratio)))),
            interpolation=cv2.INTER_AREA,
        )
    else:
        small = image_bgr.copy()
        ratio = 1.0

    sh, sw = small.shape[:2]
    img_area = float(sh * sw)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

    # Erase printed text/tables so only paper vs background desk remains
    close_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (21, 21))
    paper_map = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, close_k)
    paper_blur = cv2.GaussianBlur(paper_map, (7, 7), 0)

    # Candidate 1: Otsu bright-paper segmentation
    _, otsu_bin = cv2.threshold(paper_blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    # Candidate 2: Canny on smoothed paper map
    edged = cv2.Canny(paper_blur, 40, 140)
    edged = cv2.dilate(edged, np.ones((3, 3), np.uint8), iterations=1)

    candidates = []
    for mask_src in (otsu_bin, edged):
        cnts, _ = cv2.findContours(mask_src, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cnts = sorted(cnts, key=cv2.contourArea, reverse=True)[:5]
        for c in cnts:
            area = cv2.contourArea(c)
            if area < 0.22 * img_area or area > 0.94 * img_area:
                continue
            peri = cv2.arcLength(c, True)
            approx = cv2.approxPolyDP(c, 0.025 * peri, True)
            if len(approx) == 4 and cv2.isContourConvex(approx):
                rect = _order_quad_points(approx.reshape(4, 2).astype(np.float32))
                if not _quad_angles_valid(rect):
                    continue

                # Contrast verification: paper interior must be distinctly brighter than outside desk
                quad_mask = np.zeros((sh, sw), dtype=np.uint8)
                cv2.fillPoly(quad_mask, [rect.astype(np.int32)], 255)
                in_vals = paper_blur[quad_mask == 255]
                out_vals = paper_blur[quad_mask == 0]
                if out_vals.size < 100 or in_vals.size < 100:
                    continue
                if float(np.median(in_vals)) - float(np.median(out_vals)) < 18.0:
                    continue
                candidates.append((area, rect))

    if not candidates:
        return image_bgr, False

    candidates.sort(key=lambda x: x[0], reverse=True)
    rect_orig = candidates[0][1] * ratio
    # Inset slightly (~0.4%) around centroid so dark desk pixels along the boundary are excluded
    centroid = rect_orig.mean(axis=0, keepdims=True)
    rect_orig = centroid + (rect_orig - centroid) * 0.994
    tl, tr, br, bl = rect_orig

    width_a = np.linalg.norm(br - bl)
    width_b = np.linalg.norm(tr - tl)
    max_w = int(round(max(width_a, width_b)))

    height_a = np.linalg.norm(tr - br)
    height_b = np.linalg.norm(tl - bl)
    max_h = int(round(max(height_a, height_b)))

    if max_w < 128 or max_h < 128:
        return image_bgr, False

    dst = np.array(
        [[0, 0], [max_w - 1, 0], [max_w - 1, max_h - 1], [0, max_h - 1]],
        dtype="float32",
    )
    M = cv2.getPerspectiveTransform(rect_orig, dst)
    warped = cv2.warpPerspective(
        image_bgr, M, (max_w, max_h),
        flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE,
    )
    return warped, True


def _estimate_skew_angle(image_bgr: np.ndarray) -> float:
    """Estimate dominant text-line tilt within [-12, +12] degrees."""
    h, w = image_bgr.shape[:2]
    scale = min(1.0, 900.0 / max(h, w))
    small = (
        cv2.resize(image_bgr, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        if scale < 1.0
        else image_bgr
    )
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

    # Black-hat isolates dark ink strokes regardless of uneven shadow/gray paper
    bh_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (17, 17))
    blackhat = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, bh_kernel)
    _, binary = cv2.threshold(blackhat, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

    # Merge adjacent characters horizontally into text lines
    line_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (23, 3))
    lines = cv2.dilate(binary, line_kernel, iterations=1)

    cnts, _ = cv2.findContours(lines, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    angles = []
    weights = []
    for c in cnts:
        if len(c) < 5:
            continue
        rect = cv2.minAreaRect(c)
        (_, _), (rw, rh), ang = rect
        long_dim = max(rw, rh)
        short_dim = max(1.0, min(rw, rh))
        if long_dim < 40 or (long_dim / short_dim) < 2.8:
            continue
        if rw < rh:
            ang = ang + 90.0
        while ang > 45.0:
            ang -= 90.0
        while ang < -45.0:
            ang += 90.0
        if abs(ang) <= 12.0:
            angles.append(ang)
            weights.append(long_dim)

    if len(angles) < 5:
        return 0.0

    angles_np = np.array(angles, dtype=np.float32)
    q25, q75 = np.percentile(angles_np, [25, 75])
    if (q75 - q25) > 3.5:
        return 0.0

    # Weighted median
    order = np.argsort(angles_np)
    sorted_ang = angles_np[order]
    sorted_w = np.array(weights, dtype=np.float32)[order]
    cum_w = np.cumsum(sorted_w)
    med_idx = int(np.searchsorted(cum_w, 0.5 * cum_w[-1]))
    med_ang = float(sorted_ang[min(med_idx, len(sorted_ang) - 1)])
    return med_ang if abs(med_ang) >= 0.4 else 0.0


def _rotate_keep_bounds(image_bgr: np.ndarray, angle_deg: float) -> np.ndarray:
    h, w = image_bgr.shape[:2]
    center = (w / 2.0, h / 2.0)
    M = cv2.getRotationMatrix2D(center, angle_deg, 1.0)
    cos = abs(M[0, 0])
    sin = abs(M[0, 1])
    new_w = int(math.ceil((h * sin) + (w * cos)))
    new_h = int(math.ceil((h * cos) + (w * sin)))
    M[0, 2] += (new_w / 2.0) - center[0]
    M[1, 2] += (new_h / 2.0) - center[1]
    return cv2.warpAffine(
        image_bgr, M, (new_w, new_h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REPLICATE,
    )


def smart_perspective_deskew(
    image_bgr: np.ndarray,
    enable_perspective: bool = True,
    enable_deskew: bool = True,
) -> Tuple[np.ndarray, Dict[str, float]]:
    """Apply safe perspective crop (only on true paper-on-desk photos) and text-line deskew."""
    if image_bgr is None:
        raise ValueError("image_bgr must not be None")

    out = image_bgr
    did_perspective = False
    if enable_perspective:
        out, did_perspective = _try_perspective_crop(out)

    skew_angle = 0.0
    if enable_deskew:
        skew_angle = _estimate_skew_angle(out)
        if abs(skew_angle) >= 0.4:
            out = _rotate_keep_bounds(out, skew_angle)

    return out, {"perspective_warped": float(did_perspective), "skew_angle_deg": float(skew_angle)}


def estimate_paper_illumination(image_bgr: np.ndarray, probe_max_dim: int = 320) -> np.ndarray:
    """
    Estimate smooth 3-channel paper illumination surface B(x,y) without eating dark filled diagrams.
    Uses downsampled large-radius morphological closing + bilateral smoothing.
    """
    h, w = image_bgr.shape[:2]
    scale = min(1.0, float(probe_max_dim) / max(h, w))
    pw = max(16, int(round(w * scale)))
    ph = max(16, int(round(h * scale)))
    small = cv2.resize(image_bgr, (pw, ph), interpolation=cv2.INTER_AREA) if scale < 1.0 else image_bgr.copy()

    # Kernel ~1/11 of short dimension so dark figures/diagrams (~15-20px at 320px scale) are bridged over
    k = max(15, (min(ph, pw) // 11) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))

    # Closing per channel removes dark ink & small-to-medium diagrams, leaving local paper illumination
    bg_small = cv2.morphologyEx(small, cv2.MORPH_CLOSE, kernel)
    # Median filter removes residual isolated bright/dark specks, Gaussian smooths shadow edges
    bg_small = cv2.medianBlur(bg_small, 7)
    bg_small = cv2.GaussianBlur(bg_small, (0, 0), sigmaX=max(3.0, k * 0.25))

    bg_full = cv2.resize(bg_small, (w, h), interpolation=cv2.INTER_LINEAR)
    return np.maximum(bg_full, 40)


def normalize_illumination_and_whiten(
    image_bgr: np.ndarray,
    target_bg: float = 252.0,
    strength: float = 0.90,
) -> np.ndarray:
    """
    Remove gray paper cast, color temperature tint, and uneven camera shadows
    while preserving black text and dark diagrams.
    """
    if image_bgr is None:
        raise ValueError("image_bgr must not be None")

    bg_full = estimate_paper_illumination(image_bgr).astype(np.float32)
    img_f = image_bgr.astype(np.float32)

    # Retinex-style per-channel normalization
    norm = np.clip((img_f / bg_full) * target_bg, 0.0, 255.0)
    if strength < 1.0:
        out = img_f * (1.0 - strength) + norm * strength
    else:
        out = norm

    return np.clip(out, 0, 255).astype(np.uint8)


def polish_white_background(
    image_bgr: np.ndarray,
    white_floor: float = 224.0,
    sat_thresh: float = 26.0,
) -> np.ndarray:
    """
    Gently snap clean, low-saturation paper background pixels toward pure white (255)
    using a smooth ramp so printed text anti-aliasing stays smooth.
    """
    if image_bgr is None:
        return None
    img_f = image_bgr.astype(np.float32)
    min_c = img_f.min(axis=2)
    max_c = img_f.max(axis=2)
    sat = max_c - min_c

    # Smooth ramp from white_floor -> 248
    t = np.clip((min_c - white_floor) / max(1.0, 248.0 - white_floor), 0.0, 1.0)
    alpha = t * t * (3.0 - 2.0 * t)  # smoothstep
    # Gate by low chroma so pale colored illustrations/strokes are respected unless nearly white
    sat_gate = np.clip(1.0 - (sat - sat_thresh * 0.5) / max(1.0, sat_thresh), 0.0, 1.0)
    w = (alpha * sat_gate)[..., None]
    polished = img_f * (1.0 - w) + 255.0 * w
    return np.clip(polished, 0, 255).astype(np.uint8)


def estimate_text_scale_and_autoscale(
    image_bgr: np.ndarray,
    target_char_px: float = 30.0,
    min_long_side: int = 1024,
    max_long_side: int = 2240,
    min_scale: float = 0.4,
    max_scale: float = 2.5,
) -> Tuple[np.ndarray, Dict[str, float]]:
    """
    Content-aware auto-scaling:
    Measures median printed character/glyph height using Black-Hat connected components,
    then rescales the image so text aligns with the model's trained stroke-width scale (~30px).
    """
    orig_h, orig_w = image_bgr.shape[:2]
    orig_long = max(orig_h, orig_w)

    probe_scale = min(1.0, 1280.0 / float(orig_long))
    if probe_scale < 1.0:
        probe = cv2.resize(
            image_bgr,
            (max(32, int(round(orig_w * probe_scale))), max(32, int(round(orig_h * probe_scale)))),
            interpolation=cv2.INTER_AREA,
        )
    else:
        probe = image_bgr

    gray = cv2.cvtColor(probe, cv2.COLOR_BGR2GRAY)
    bh_k = cv2.getStructuringElement(cv2.MORPH_RECT, (19, 19))
    blackhat = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, bh_k)
    _, bw = cv2.threshold(blackhat, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    # Connect fragmented CJK strokes
    bw = cv2.morphologyEx(bw, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))

    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(bw, connectivity=8)
    valid_heights = []
    for i in range(1, num_labels):
        cw = int(stats[i, cv2.CC_STAT_WIDTH])
        ch = int(stats[i, cv2.CC_STAT_HEIGHT])
        area = int(stats[i, cv2.CC_STAT_AREA])
        if area < 14 or ch < 7 or ch > 140 or cw < 4 or cw > 180:
            continue
        aspect = cw / float(ch)
        fill = area / float(cw * ch)
        if 0.15 <= aspect <= 5.5 and fill >= 0.12:
            valid_heights.append(ch)

    if len(valid_heights) >= 12:
        med_h_probe = float(np.percentile(valid_heights, 58))
        est_char_px = med_h_probe / probe_scale
        raw_scale = target_char_px / max(6.0, est_char_px)
        method = "glyph_cc"
    else:
        est_char_px = -1.0
        raw_scale = 1920.0 / float(orig_long)
        method = "resolution_fallback"

    scale = float(np.clip(raw_scale, min_scale, max_scale))

    # Enforce output dimension bounds [min_long_side, max_long_side]
    scaled_long = orig_long * scale
    if scaled_long > max_long_side:
        scale = max_long_side / float(orig_long)
    elif scaled_long < min_long_side:
        scale = min(max_scale, min_long_side / float(orig_long))

    new_w = max(64, int(round(orig_w * scale)))
    new_h = max(64, int(round(orig_h * scale)))

    # Keep dimensions reasonable multiples of 16 only if very close (tile padding handles exact)
    if abs(scale - 1.0) < 0.04:
        scaled = image_bgr.copy()
        scale = 1.0
        new_w, new_h = orig_w, orig_h
    else:
        interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
        scaled = cv2.resize(image_bgr, (new_w, new_h), interpolation=interp)

    info = {
        "orig_w": float(orig_w),
        "orig_h": float(orig_h),
        "new_w": float(new_w),
        "new_h": float(new_h),
        "scale": float(scale),
        "est_char_px": float(est_char_px),
        "method": method,
    }
    return scaled, info


def preprocess_for_inference(
    image_bgr: np.ndarray,
    deskew: bool = True,
    perspective: bool = True,
    whiten: bool = True,
    autoscale: bool = True,
    target_char_px: float = 30.0,
    min_long_side: int = 1024,
    max_long_side: int = 2048,
    whiten_strength: float = 0.90,
) -> Tuple[np.ndarray, Dict[str, float]]:
    """
    Full real-world document preprocessing pipeline:
      1. Optional safe perspective crop & text-line deskew
      2. Illumination / gray-background / shadow normalization
      3. Content-aware auto-scaling to canonical character scale
    """
    meta: Dict[str, float] = {}
    work = image_bgr
    if perspective or deskew:
        work, deskew_info = smart_perspective_deskew(
            work, enable_perspective=perspective, enable_deskew=deskew
        )
        meta.update(deskew_info)

    if whiten:
        work = normalize_illumination_and_whiten(work, target_bg=252.0, strength=whiten_strength)

    if autoscale:
        work, scale_info = estimate_text_scale_and_autoscale(
            work,
            target_char_px=target_char_px,
            min_long_side=min_long_side,
            max_long_side=max_long_side,
        )
        meta.update(scale_info)
    else:
        meta["orig_w"] = float(work.shape[1])
        meta["orig_h"] = float(work.shape[0])
        meta["new_w"] = float(work.shape[1])
        meta["new_h"] = float(work.shape[0])
        meta["scale"] = 1.0

    return work, meta
