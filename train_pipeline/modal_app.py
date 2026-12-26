import glob
import io
import os

import modal
import torch
from fastapi import FastAPI, File, Form, Header, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.dirname(BASE_DIR)


def _find_best_checkpoint() -> str:
    ckpt_dir = os.path.join(BASE_DIR, "checkpoints")
    if os.path.isdir(ckpt_dir):
        for cand in ("best_pro.pth", "best_flash.pth", "latest_pro.pth", "latest_flash.pth"):
            p = os.path.join(ckpt_dir, cand)
            if os.path.exists(p):
                return p
        pth_files = glob.glob(os.path.join(ckpt_dir, "model_epoch_*.pth"))
        if pth_files:
            def _ep(f):
                try:
                    return int(os.path.basename(f).replace("model_epoch_", "").replace(".pth", ""))
                except Exception:
                    return -1
            return max(pth_files, key=_ep)
    return ""


latest_pth = _find_best_checkpoint()
if latest_pth:
    print(f"Modal deploying with checkpoint: {latest_pth}")

app = modal.App("exam-cleaner")

image = (
    modal.Image.debian_slim()
    .pip_install(
        "torch",
        "torchvision",
        "pillow",
        "fastapi[standard]",
        "opencv-python-headless",
        "numpy",
        "python-multipart",
        "httpx",
    )
)

for local_src, remote_dst in [
    (latest_pth, "/root/model.pth"),
    (os.path.join(BASE_DIR, "model.py"), "/root/model.py"),
    (os.path.join(BASE_DIR, "infer_python.py"), "/root/infer_python.py"),
    (os.path.join(PARENT_DIR, "doc_preprocessor.py"), "/root/doc_preprocessor.py"),
    (os.path.join(PARENT_DIR, "image_processor.py"), "/root/image_processor.py"),
]:
    if local_src and os.path.exists(local_src):
        image = image.add_local_file(local_src, remote_path=remote_dst)


web_app = FastAPI()
web_app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.cls(
    gpu="L4",
    image=image,
    max_containers=100,
    timeout=60,
    min_containers=1,
)
@modal.concurrent(max_inputs=15)
class CleanerService:
    @modal.enter()
    def load_model(self):
        import sys

        if "/root" not in sys.path:
            sys.path.insert(0, "/root")

        from model import MagicEraserNet

        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.model = None
        self.is_v2 = False

        if os.path.exists("/root/model.pth"):
            ckpt = torch.load("/root/model.pth", map_location=self.device, weights_only=False)
            state = ckpt["model_state_dict"] if isinstance(ckpt, dict) and "model_state_dict" in ckpt else ckpt
            variant = ckpt.get("variant", "pro") if isinstance(ckpt, dict) else "pro"
            if any(k.startswith("stem.") or k.startswith("paper_head.") for k in state.keys()):
                self.model = MagicEraserNet(variant=variant)
                self.model.load_state_dict(state)
                self.model.to(self.device).eval()
                self.is_v2 = True

    @modal.fastapi_endpoint(method="POST")
    async def clean_image(
        self,
        image: UploadFile = File(...),
        color_type: str = Form("both"),
        fill_method: str = Form("white"),
        enhance: str = Form("false"),
        deskew: str = Form("true"),
        whiten: str = Form("true"),
        authorization: str = Header(None),
    ):
        if not authorization or not authorization.startswith("Bearer "):
            return Response(
                content=b'{"error": "Unauthorized. Please log in."}',
                status_code=401,
                media_type="application/json",
            )

        token = authorization.split(" ")[1]
        import httpx

        SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
        SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")
        if not SUPABASE_URL or not SUPABASE_ANON_KEY:
            return Response(
                content=b'{"error": "Server auth configuration missing."}',
                status_code=500,
                media_type="application/json",
            )

        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{SUPABASE_URL}/auth/v1/user",
                headers={"Authorization": f"Bearer {token}", "apikey": SUPABASE_ANON_KEY},
            )
            if resp.status_code != 200:
                return Response(
                    content=b'{"error": "Invalid token or session expired."}',
                    status_code=401,
                    media_type="application/json",
                )

            user_data = resp.json()
            user_id = user_data.get("id")
            if not user_id:
                return Response(
                    content=b'{"error": "Invalid user data."}',
                    status_code=401,
                    media_type="application/json",
                )

            profile_resp = await client.get(
                f"{SUPABASE_URL}/rest/v1/profiles?select=is_vip&id=eq.{user_id}",
                headers={"Authorization": f"Bearer {token}", "apikey": SUPABASE_ANON_KEY},
            )
            is_vip = False
            if profile_resp.status_code == 200:
                profiles = profile_resp.json()
                if len(profiles) > 0:
                    is_vip = profiles[0].get("is_vip", False)

            if not is_vip:
                import time

                current_hour = int(time.time() // 3600)
                usage_key = f"{user_id}_{current_hour}"
                rate_limit_dict = modal.Dict.from_name("exam-cleaner-usage", create_if_missing=True)
                try:
                    count = rate_limit_dict.get(usage_key, 0)
                except Exception:
                    count = 0

                if count >= 30:
                    return Response(
                        content=b'{"error": "Rate limit exceeded. Free users are limited to 30 images per hour. Please upgrade to SVIP for unlimited access."}',
                        status_code=429,
                        media_type="application/json",
                    )
                rate_limit_dict[usage_key] = count + 1

        if not is_vip:
            if fill_method == "inpaint":
                return Response(
                    content='{"error": "AI 智慧修補 (Inpaint) 是 SVIP 專屬功能，請升級後再使用。"}'.encode("utf-8"),
                    status_code=403,
                    media_type="application/json",
                )
            if enhance.lower() == "true":
                return Response(
                    content='{"error": "增強黑白對比是 SVIP 專屬功能，請升級後再使用。"}'.encode("utf-8"),
                    status_code=403,
                    media_type="application/json",
                )

        img_bytes = await image.read()
        if len(img_bytes) < 12 or not (
            img_bytes[:3] == b"\xff\xd8\xff"
            or img_bytes[:8] == b"\x89PNG\r\n\x1a\n"
            or (img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP")
        ):
            return Response(
                content='{"error": "不支援的檔案類型或檔案已損毀。僅接受 JPG, PNG, WebP。"}'.encode("utf-8"),
                status_code=415,
                media_type="application/json",
            )

        import sys

        if "/root" not in sys.path:
            sys.path.append("/root")
        import cv2
        import numpy as np
        from doc_preprocessor import decode_image_bytes_exif, preprocess_for_inference, polish_white_background
        from image_processor import enhance_text, perspective_correction, process_image, whiten_background
        from infer_python import run_tiled_rgb_inference

        img_cv = decode_image_bytes_exif(img_bytes)
        if img_cv is None:
            return Response(
                content=b'{"error": "Invalid image format."}',
                status_code=400,
                media_type="application/json",
            )

        max_dim = 2240
        h, w = img_cv.shape[:2]
        if h > max_dim or w > max_dim:
            scale = max_dim / max(h, w)
            img_cv = cv2.resize(img_cv, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)

        use_deskew = deskew.lower() == "true"
        use_whiten = whiten.lower() == "true"
        use_enhance = enhance.lower() == "true"

        if fill_method == "white" or not self.is_v2:
            if use_deskew:
                img_cv = perspective_correction(img_cv)
            if use_whiten:
                img_cv = whiten_background(img_cv)
            img_cv = process_image(img_cv, color_type=color_type, tolerance=50, fill_method="white")
            if use_enhance:
                img_cv = enhance_text(img_cv)
            _, im_buf_arr = cv2.imencode(".jpg", img_cv, [cv2.IMWRITE_JPEG_QUALITY, 92])
            return Response(content=im_buf_arr.tobytes(), media_type="image/jpeg")

        pre_img, _ = preprocess_for_inference(
            img_cv,
            deskew=use_deskew,
            perspective=use_deskew,
            whiten=use_whiten,
            autoscale=True,
            target_char_px=30.0,
            min_long_side=1024,
            max_long_side=2048,
            whiten_strength=0.88,
        )

        def predict_batch(batch_np):
            with torch.inference_mode():
                t = torch.from_numpy(batch_np).to(self.device)
                if self.device == "cuda":
                    with torch.autocast(device_type="cuda", dtype=torch.float16):
                        out = self.model(t)
                else:
                    out = self.model(t)
                return out.float().cpu().numpy()

        out_bgr = run_tiled_rgb_inference(pre_img, predict_batch, patch_size=512, overlap=64, batch_size=8)
        out_bgr = polish_white_background(out_bgr, white_floor=226.0, sat_thresh=26.0)
        if use_enhance:
            out_bgr = enhance_text(out_bgr)

        _, im_buf_arr = cv2.imencode(".jpg", out_bgr, [cv2.IMWRITE_JPEG_QUALITY, 92])
        return Response(content=im_buf_arr.tobytes(), media_type="image/jpeg")
