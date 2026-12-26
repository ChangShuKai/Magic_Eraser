import argparse
import glob
import os
import sys
from typing import Optional, Tuple

import cv2
import numpy as np

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(BASE_DIR)
for p in (REPO_ROOT, BASE_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from doc_preprocessor import (
    load_image_exif,
    polish_white_background,
    preprocess_for_inference,
)


def make_blend_window(patch_size: int, overlap: int) -> np.ndarray:
    """Create a vectorized 2D tent/Hanning-style blending weight window in (patch_size, patch_size, 1)."""
    if overlap <= 0:
        return np.ones((patch_size, patch_size, 1), dtype=np.float32)
    ramp = max(1, overlap // 2)
    idx = np.arange(patch_size, dtype=np.float32)
    w1d = np.minimum(idx + 1.0, patch_size - idx) / float(ramp)
    w1d = np.clip(w1d, 0.05, 1.0)
    w2d = np.minimum(w1d[:, None], w1d[None, :])
    return w2d[:, :, None].astype(np.float32)


def _compute_tile_coords(h: int, w: int, patch_size: int, overlap: int):
    stride = max(64, patch_size - overlap)
    ys = list(range(0, max(1, h - patch_size + 1), stride))
    if not ys or ys[-1] + patch_size < h:
        ys.append(max(0, h - patch_size))
    xs = list(range(0, max(1, w - patch_size + 1), stride))
    if not xs or xs[-1] + patch_size < w:
        xs.append(max(0, w - patch_size))
    return [(y, x) for y in ys for x in xs]


def run_tiled_rgb_inference(
    img_bgr: np.ndarray,
    predict_batch_fn,
    patch_size: int = 512,
    overlap: int = 64,
    batch_size: int = 4,
) -> np.ndarray:
    """
    Run vectorized overlapping-tile RGB inference on arbitrary image sizes.
    predict_batch_fn takes float32 NCHW RGB [0, 1] array -> returns float32 NCHW RGB [0, 1].
    """
    orig_h, orig_w = img_bgr.shape[:2]
    pad_h = max(0, patch_size - orig_h)
    pad_w = max(0, patch_size - orig_w)
    if pad_h > 0 or pad_w > 0:
        work_bgr = cv2.copyMakeBorder(img_bgr, 0, pad_h, 0, pad_w, cv2.BORDER_REFLECT_101)
    else:
        work_bgr = img_bgr

    img_rgb = cv2.cvtColor(work_bgr, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    h, w = img_rgb.shape[:2]
    coords = _compute_tile_coords(h, w, patch_size, overlap)
    win = make_blend_window(patch_size, overlap)

    out_acc = np.zeros((h, w, 3), dtype=np.float32)
    w_acc = np.zeros((h, w, 1), dtype=np.float32)

    for i in range(0, len(coords), batch_size):
        chunk = coords[i : i + batch_size]
        batch_np = np.stack(
            [img_rgb[y : y + patch_size, x : x + patch_size].transpose(2, 0, 1) for (y, x) in chunk],
            axis=0,
        ).astype(np.float32)
        pred_batch = predict_batch_fn(batch_np)
        for b_idx, (y, x) in enumerate(chunk):
            pred_hwc = np.clip(pred_batch[b_idx].transpose(1, 2, 0), 0.0, 1.0)
            out_acc[y : y + patch_size, x : x + patch_size] += pred_hwc * win
            w_acc[y : y + patch_size, x : x + patch_size] += win

    merged = out_acc / np.maximum(w_acc, 1e-6)
    if pad_h > 0 or pad_w > 0:
        merged = merged[:orig_h, :orig_w]
    out_u8_rgb = np.clip(merged * 255.0, 0, 255).astype(np.uint8)
    return cv2.cvtColor(out_u8_rgb, cv2.COLOR_RGB2BGR)


def load_pytorch_predictor(model_path: str, variant: str = "flash"):
    import torch
    from model import MagicEraserNet

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    ckpt = torch.load(model_path, map_location=device, weights_only=False) if os.path.exists(model_path) else None
    if isinstance(ckpt, dict) and "variant" in ckpt:
        variant = ckpt["variant"]
    model = MagicEraserNet(variant=variant).to(device)
    if ckpt is not None:
        state = ckpt["model_state_dict"] if isinstance(ckpt, dict) and "model_state_dict" in ckpt else ckpt
        model.load_state_dict(state)
        print(f"[PyTorch] Loaded {model_path} (variant={variant}, device={device})")
    else:
        print(f"[WARN] Checkpoint not found at {model_path}; using untrained weights.")
    model.eval()

    def predict_batch(batch_np: np.ndarray) -> np.ndarray:
        with torch.inference_mode():
            t = torch.from_numpy(batch_np).to(device)
            if device.type == "cuda":
                with torch.autocast(device_type="cuda", dtype=torch.float16):
                    out = model(t)
            else:
                out = model(t)
            return out.float().cpu().numpy()

    return predict_batch


def load_onnx_predictor(onnx_path: str):
    import onnxruntime as ort

    so = ort.SessionOptions()
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    cpu_count = os.cpu_count() or 2
    so.intra_op_num_threads = min(4, cpu_count)
    so.inter_op_num_threads = 1
    session = ort.InferenceSession(onnx_path, so, providers=["CPUExecutionProvider"])
    input_name = session.get_inputs()[0].name
    print(f"[ONNX] Loaded {onnx_path}")

    def predict_batch(batch_np: np.ndarray) -> np.ndarray:
        return session.run(None, {input_name: batch_np})[0]

    return predict_batch


def infer_image(
    image_path: str,
    model_path: str,
    output_path: Optional[str] = None,
    variant: str = "flash",
    patch_size: int = 512,
    overlap: int = 64,
    batch_size: int = 4,
    deskew: bool = True,
    perspective: bool = True,
    whiten: bool = True,
    autoscale: bool = True,
    polish_white: bool = True,
    restore_size: bool = False,
) -> str:
    img_bgr = load_image_exif(image_path)
    if img_bgr is None:
        raise ValueError(f"Could not read image: {image_path}")

    orig_h, orig_w = img_bgr.shape[:2]
    pre_bgr, meta = preprocess_for_inference(
        img_bgr,
        deskew=deskew,
        perspective=perspective,
        whiten=whiten,
        autoscale=autoscale,
        target_char_px=30.0,
        min_long_side=1024,
        max_long_side=2048,
        whiten_strength=0.88,
    )
    print(f"[Preprocess] {orig_w}x{orig_h} -> {pre_bgr.shape[1]}x{pre_bgr.shape[0]} (meta={meta})")

    if model_path.lower().endswith(".onnx"):
        predictor = load_onnx_predictor(model_path)
    else:
        predictor = load_pytorch_predictor(model_path, variant=variant)

    cleaned_bgr = run_tiled_rgb_inference(
        pre_bgr, predictor, patch_size=patch_size, overlap=overlap, batch_size=batch_size
    )

    if polish_white:
        cleaned_bgr = polish_white_background(cleaned_bgr, white_floor=226.0, sat_thresh=26.0)

    if restore_size and (cleaned_bgr.shape[1] != orig_w or cleaned_bgr.shape[0] != orig_h):
        interp = cv2.INTER_AREA if cleaned_bgr.shape[1] > orig_w else cv2.INTER_CUBIC
        cleaned_bgr = cv2.resize(cleaned_bgr, (orig_w, orig_h), interpolation=interp)

    if output_path is None:
        name, ext = os.path.splitext(image_path)
        output_path = f"{name}_ai_cleaned{ext or '.png'}"

    ext = os.path.splitext(output_path)[1] or ".png"
    ok, buf = cv2.imencode(ext, cleaned_bgr)
    if not ok:
        raise RuntimeError(f"Failed to encode output image for {output_path}")
    buf.tofile(output_path)
    print(f"[Done] Saved cleaned output to {output_path}")
    return output_path


def find_default_model() -> str:
    ckpt_dir = os.path.join(BASE_DIR, "checkpoints")
    for candidate in ("best_pro.pth", "best_flash.pth", "latest_pro.pth", "latest_flash.pth"):
        p = os.path.join(ckpt_dir, candidate)
        if os.path.exists(p):
            return p
    onnx_dir = os.path.join(REPO_ROOT, "web_app")
    for candidate in ("model_fp32_pro.onnx", "model_fp32_flash.onnx"):
        p = os.path.join(onnx_dir, candidate)
        if os.path.exists(p):
            return p
    return os.path.join(ckpt_dir, "best_flash.pth")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Magic Eraser 2.0 推論腳本 (支援拍照/灰底/自動縮放/RGB 雙頭修復)")
    parser.add_argument("-i", "--image", type=str, required=True, help="輸入圖片路徑")
    parser.add_argument("-m", "--model", type=str, default=find_default_model(), help=".pth 或 .onnx 模型路徑")
    parser.add_argument("-o", "--output", type=str, default=None, help="輸出圖片路徑")
    parser.add_argument("--variant", type=str, default="flash", choices=["flash", "pro"])
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--no-deskew", action="store_true")
    parser.add_argument("--no-whiten", action="store_true")
    parser.add_argument("--no-autoscale", action="store_true")
    parser.add_argument("--restore-size", action="store_true")
    args = parser.parse_args()

    infer_image(
        image_path=args.image,
        model_path=args.model,
        output_path=args.output,
        variant=args.variant,
        batch_size=args.batch_size,
        deskew=not args.no_deskew,
        perspective=not args.no_deskew,
        whiten=not args.no_whiten,
        autoscale=not args.no_autoscale,
        restore_size=args.restore_size,
    )
