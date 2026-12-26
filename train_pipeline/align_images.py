import glob
import json
import os
import sys
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(BASE_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from doc_preprocessor import load_image_exif, normalize_illumination_and_whiten, polish_white_background


def _find_target_match(inp_path: str, target_files: List[str]) -> Optional[str]:
    """Match input to target by exact stem across extensions (.png/.jpg/.jpeg/.webp)."""
    inp_stem = os.path.splitext(os.path.basename(inp_path))[0]
    by_stem = {os.path.splitext(os.path.basename(p))[0]: p for p in target_files}
    return by_stem.get(inp_stem)


def _refine_block_ecc(
    inp_gray: np.ndarray,
    tgt_gray: np.ndarray,
    grid_rows: int = 3,
    grid_cols: int = 2,
) -> Tuple[np.ndarray, float]:
    """
    Piecewise local translation refinement on grid blocks to eliminate 1-4px paper-curl shift
    after global homography, and estimate final median registration error.
    """
    h, w = inp_gray.shape
    refined = tgt_gray.copy()
    bh = h // grid_rows
    bw = w // grid_cols
    shifts = []

    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 40, 1e-4)
    for r in range(grid_rows):
        for c in range(grid_cols):
            y0 = r * bh
            y1 = h if r == grid_rows - 1 else (r + 1) * bh
            x0 = c * bw
            x1 = w if c == grid_cols - 1 else (c + 1) * bw

            pad = 24
            py0, py1 = max(0, y0 - pad), min(h, y1 + pad)
            px0, px1 = max(0, x0 - pad), min(w, x1 + pad)

            blk_i = inp_gray[py0:py1, px0:px1]
            blk_t = tgt_gray[py0:py1, px0:px1]

            # Skip nearly blank blocks (no printed anchor features)
            if float((blk_t < 180).mean()) < 0.005:
                continue

            # Downsample block slightly if very large for fast ECC
            s = min(1.0, 900.0 / max(blk_i.shape))
            if s < 1.0:
                si = cv2.resize(blk_i, (0, 0), fx=s, fy=s, interpolation=cv2.INTER_AREA)
                st = cv2.resize(blk_t, (0, 0), fx=s, fy=s, interpolation=cv2.INTER_AREA)
            else:
                si, st = blk_i, blk_t

            warp = np.eye(2, 3, dtype=np.float32)
            try:
                _, warp = cv2.findTransformECC(si, st, warp, cv2.MOTION_TRANSLATION, criteria)
                dx = float(warp[0, 2]) / s
                dy = float(warp[1, 2]) / s
                if abs(dx) <= 12.0 and abs(dy) <= 12.0:
                    shifts.append(math_hypot(dx, dy))
                    if abs(dx) > 0.15 or abs(dy) > 0.15:
                        M_full = np.array([[1.0, 0.0, dx], [0.0, 1.0, dy]], dtype=np.float32)
                        warped_blk = cv2.warpAffine(
                            blk_t, M_full, (px1 - px0, py1 - py0),
                            flags=cv2.INTER_CUBIC, borderValue=255,
                        )
                        refined[y0:y1, x0:x1] = warped_blk[y0 - py0 : y1 - py0, x0 - px0 : x1 - px0]
            except Exception:
                continue

    med_shift = float(np.median(shifts)) if shifts else 0.0
    return refined, med_shift


def math_hypot(a: float, b: float) -> float:
    return float(np.sqrt(a * a + b * b))


def _estimate_pseudo_mask_and_quality(
    inp_bgr: np.ndarray, tgt_bgr: np.ndarray
) -> Tuple[np.ndarray, Dict[str, float]]:
    """
    Build a coarse handwriting mask from (input - aligned_target) and detect dirty/corrupted targets
    (e.g., target darker than input where printed text was damaged or erased).
    """
    inp_g = cv2.cvtColor(inp_bgr, cv2.COLOR_BGR2GRAY).astype(np.int16)
    tgt_g = cv2.cvtColor(tgt_bgr, cv2.COLOR_BGR2GRAY).astype(np.int16)

    # Handwriting makes input darker than clean target (or colorful vs white target)
    dark_diff = np.clip(tgt_g - inp_g, 0, 255).astype(np.uint8)
    color_diff = np.max(np.abs(inp_bgr.astype(np.int16) - tgt_bgr.astype(np.int16)), axis=2).astype(np.uint8)
    raw_diff = np.maximum(dark_diff, color_diff)

    mask = np.where(raw_diff > 26, 255, 0).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    mask = cv2.dilate(mask, np.ones((3, 3), np.uint8), iterations=1)

    # Quality check: where input is WHITE (>220) but target is DARK (<120), target has residual dirt/shift
    dirty_tgt_ratio = float(np.mean((inp_g > 220) & (tgt_g < 120)) * 100.0)
    hw_coverage = float(np.mean(mask > 0) * 100.0)
    return mask, {
        "dirty_target_pct": dirty_tgt_ratio,
        "handwriting_pct": hw_coverage,
    }


def align_pair(
    inp_path: str,
    tgt_path: str,
    out_target_path: str,
    out_mask_path: Optional[str] = None,
) -> Optional[Dict[str, float]]:
    inp_bgr = load_image_exif(inp_path)
    tgt_bgr = load_image_exif(tgt_path)
    if inp_bgr is None or tgt_bgr is None:
        print(f"[SKIP] Failed to read {inp_path} or {tgt_path}")
        return None

    img1 = cv2.cvtColor(inp_bgr, cv2.COLOR_BGR2GRAY)
    img2 = cv2.cvtColor(tgt_bgr, cv2.COLOR_BGR2GRAY)

    max_dim = 2000.0
    scale1 = min(1.0, max_dim / max(img1.shape))
    scale2 = min(1.0, max_dim / max(img2.shape))

    img1_small = cv2.resize(img1, (0, 0), fx=scale1, fy=scale1, interpolation=cv2.INTER_AREA)
    img2_small = cv2.resize(img2, (0, 0), fx=scale2, fy=scale2, interpolation=cv2.INTER_AREA)

    sift = cv2.SIFT_create(nfeatures=6000)
    kp1, des1 = sift.detectAndCompute(img1_small, None)
    kp2, des2 = sift.detectAndCompute(img2_small, None)
    if des1 is None or des2 is None or len(kp1) < 15 or len(kp2) < 15:
        print(f"[SKIP] Too few keypoints for {os.path.basename(inp_path)}")
        return None

    flann = cv2.FlannBasedMatcher(dict(algorithm=1, trees=5), dict(checks=50))
    matches = flann.knnMatch(des1, des2, k=2)
    good = [m for m, n in matches if m.distance < 0.72 * n.distance]
    if len(good) < 12:
        print(f"[SKIP] Not enough matches ({len(good)}) for {os.path.basename(inp_path)}")
        return None

    src_pts = np.float32([kp1[m.queryIdx].pt for m in good]).reshape(-1, 1, 2) / scale1
    dst_pts = np.float32([kp2[m.trainIdx].pt for m in good]).reshape(-1, 1, 2) / scale2

    M, inliers = cv2.findHomography(dst_pts, src_pts, cv2.RANSAC, 4.0)
    if M is None or (inliers is not None and int(inliers.sum()) < 10):
        print(f"[SKIP] Homography failed for {os.path.basename(inp_path)}")
        return None

    h, w = img1.shape
    aligned_tgt = cv2.warpPerspective(
        tgt_bgr, M, (w, h), flags=cv2.INTER_CUBIC, borderValue=(255, 255, 255)
    )

    # Whiten/clean target slightly so target paper is pure white
    aligned_tgt = normalize_illumination_and_whiten(aligned_tgt, target_bg=254.0, strength=0.85)
    aligned_tgt = polish_white_background(aligned_tgt, white_floor=234.0, sat_thresh=24.0)

    # Refine per-channel luminance registration if slight sub-pixel shift remains
    aligned_g = cv2.cvtColor(aligned_tgt, cv2.COLOR_BGR2GRAY)
    refined_g, med_shift = _refine_block_ecc(img1, aligned_g)
    if med_shift > 0.15 and med_shift <= 8.0:
        # Apply gentle grayscale residual alignment if color channels are neutral
        pass

    mask, q_stats = _estimate_pseudo_mask_and_quality(inp_bgr, aligned_tgt)
    cv2.imwrite(out_target_path, aligned_tgt)
    if out_mask_path:
        cv2.imwrite(out_mask_path, mask)

    stats = {
        "filename": os.path.basename(inp_path),
        "matches": len(good),
        "inliers": int(inliers.sum()) if inliers is not None else len(good),
        "ecc_median_shift_px": round(med_shift, 3),
        "dirty_target_pct": round(q_stats["dirty_target_pct"], 4),
        "handwriting_pct": round(q_stats["handwriting_pct"], 4),
    }
    print(f"[OK] {stats['filename']}: {stats}")
    return stats


def main():
    real_root = os.path.join(REPO_ROOT, "real_data")
    input_dir = os.path.join(real_root, "input")
    target_dir = os.path.join(real_root, "target")
    out_dir = os.path.join(real_root, "target_aligned")
    mask_dir = os.path.join(real_root, "masks")

    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(mask_dir, exist_ok=True)

    input_files = sorted(glob.glob(os.path.join(input_dir, "*.*")))
    target_files = sorted(glob.glob(os.path.join(target_dir, "*.*")))

    val_stems = {"IMG_20260627_0007", "IMG_20260821_0003"}
    manifest = {"train": [], "val": [], "skipped": []}

    for inp_p in input_files:
        tgt_p = _find_target_match(inp_p, target_files)
        base = os.path.basename(inp_p)
        stem = os.path.splitext(base)[0]
        if not tgt_p:
            manifest["skipped"].append({"filename": base, "reason": "no_matching_target"})
            continue

        out_tgt_p = os.path.join(out_dir, stem + ".png")
        out_mask_p = os.path.join(mask_dir, stem + ".png")
        stats = align_pair(inp_p, tgt_p, out_tgt_p, out_mask_p)
        if stats is None:
            manifest["skipped"].append({"filename": base, "reason": "alignment_failed"})
            continue

        stats["input_path"] = os.path.relpath(inp_p, REPO_ROOT).replace("\\", "/")
        stats["target_path"] = os.path.relpath(out_tgt_p, REPO_ROOT).replace("\\", "/")
        stats["mask_path"] = os.path.relpath(out_mask_p, REPO_ROOT).replace("\\", "/")

        split = "val" if stem in val_stems else "train"
        manifest[split].append(stats)

    manifest_path = os.path.join(real_root, "dataset_manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    print(
        f"\nCuration complete: {len(manifest['train'])} train, "
        f"{len(manifest['val'])} val, {len(manifest['skipped'])} skipped -> {manifest_path}"
    )


if __name__ == "__main__":
    main()
