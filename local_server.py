import sys
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TRAIN_PIPELINE_DIR = os.path.join(BASE_DIR, 'train_pipeline')

for p in [BASE_DIR, TRAIN_PIPELINE_DIR, os.path.join(BASE_DIR, 'public')]:
    if p not in sys.path:
        sys.path.insert(0, p)

# 後端伺服器自動 cd train_pipeline
if os.path.exists(TRAIN_PIPELINE_DIR):
    os.chdir(TRAIN_PIPELINE_DIR)
    print(f"後端伺服器已自動切換目錄 (cd) 至: {os.getcwd()}")

from flask import Flask, request, jsonify, send_from_directory, send_file, Response
import cv2
import numpy as np
import io
import subprocess
import urllib.parse
import uuid
from image_processor import process_image, enhance_text, whiten_background, perspective_correction
from doc_preprocessor import (
    decode_image_bytes_exif,
    preprocess_for_inference,
    polish_white_background,
)
from infer_python import run_tiled_rgb_inference

import torch
import torchvision.transforms as T
import torch.nn.functional as F
from PIL import Image

import glob

AI_MODELS = {}

def get_latest_checkpoint_path(variant='pro'):
    checkpoint_dir = os.path.join(TRAIN_PIPELINE_DIR, "checkpoints")
    for candidate in (f"best_{variant}.pth", f"latest_{variant}.pth", "best_pro.pth", "best_flash.pth", "latest_pro.pth", "latest_flash.pth"):
        p = os.path.join(checkpoint_dir, candidate)
        if os.path.exists(p):
            return p
    pth_files = glob.glob(os.path.join(checkpoint_dir, "model_epoch_*.pth"))
    if not pth_files:
        return os.path.join(checkpoint_dir, f"best_{variant}.pth")
    def get_epoch_num(f):
        try:
            return int(os.path.basename(f).replace("model_epoch_", "").replace(".pth", ""))
        except Exception:
            return -1
    return max(pth_files, key=get_epoch_num)

def get_ai_model(model_name):
    global AI_MODELS
    norm = str(model_name).strip().lower().replace('_', '-').replace(' ', '-')
    variant = 'pro' if norm == 'klareo-1-pro' else 'flash'
    if variant in AI_MODELS:
        return AI_MODELS[variant]

    if TRAIN_PIPELINE_DIR not in sys.path:
        sys.path.append(TRAIN_PIPELINE_DIR)

    try:
        from model import MagicEraserNet
    except ImportError:
        return None

    device = 'cuda' if torch.cuda.is_available() else 'cpu'
    model_path = get_latest_checkpoint_path(variant=variant)
    if not os.path.exists(model_path):
        return None

    ckpt = torch.load(model_path, map_location=device, weights_only=False)
    ckpt_variant = ckpt.get("variant", variant) if isinstance(ckpt, dict) else variant
    state = ckpt["model_state_dict"] if isinstance(ckpt, dict) and "model_state_dict" in ckpt else ckpt

    # Detect legacy 1-channel checkpoint vs MagicEraserNet 2.0 checkpoint
    is_v2 = any(k.startswith("stem.") or k.startswith("paper_head.") for k in state.keys())
    if not is_v2:
        return None

    model = MagicEraserNet(variant=ckpt_variant)
    model.load_state_dict(state)
    model.to(device)
    model.eval()

    AI_MODELS[variant] = (model, device, model_path)
    return AI_MODELS[variant]

# 建立 Flask 應用程式，並將 public 設定為靜態檔案目錄 (絕對路徑確保目錄切換後依然正常)
app = Flask(__name__, static_folder=os.path.join(BASE_DIR, 'public'))

# 限制上傳檔案大小為 30MB
app.config['MAX_CONTENT_LENGTH'] = 30 * 1024 * 1024

# 安全標頭中介軟體
@app.after_request
def add_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    return response

def is_valid_image_bytes(data: bytes) -> bool:
    """檢查是否為合法的 JPG, PNG 或 WebP 影像魔術字節"""
    if not data or len(data) < 12:
        return False
    if data[:3] == b'\xff\xd8\xff':
        return True
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return True
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return True
    return False

@app.route('/')
def index():
    """回傳首頁 index.html"""
    return app.send_static_file('index.html')

@app.route('/<path:path>')
def static_files(path):
    """回傳其他靜態檔案 (如 app.js, css 等)"""
    return app.send_static_file(path)

@app.route('/api/process', methods=['POST'])
@app.route('/api-proxy/clean', methods=['POST'])
def process():
    """處理圖片上傳與轉換的 API"""
    is_protobuf = request.headers.get('Content-Type') == 'application/x-protobuf'

    if is_protobuf:
        import magic_eraser_pb2
        req_msg = magic_eraser_pb2.ProcessRequest()
        try:
            req_msg.ParseFromString(request.data)
        except Exception as e:
            return jsonify({'error': 'Invalid Protobuf data'}), 400
        
        in_memory_file = req_msg.image_data
        color_type = req_msg.color_type or 'both'
        fill_method = req_msg.fill_method or 'white'
        enhance = req_msg.enhance
        deskew = getattr(req_msg, 'deskew', True)
        whiten = getattr(req_msg, 'whiten', True)
        model_name = getattr(req_msg, 'model_name', 'klareo-1-flash')
    else:
        if 'image' not in request.files:
            return jsonify({'error': 'No image uploaded'}), 400
            
        file = request.files['image']
        color_type = request.form.get('color_type', 'both')
        fill_method = request.form.get('fill_method', 'white')
        enhance_str = request.form.get('enhance', 'false').lower()
        enhance = (enhance_str == 'true')
        deskew = request.form.get('deskew', 'true').lower() == 'true'
        whiten = request.form.get('whiten', 'true').lower() == 'true'
        model_name = request.form.get('model_name', 'klareo-1-flash')
        in_memory_file = file.read()

    # 魔術字節驗證：確保上傳內容為真實圖片
    if not is_valid_image_bytes(in_memory_file):
        return jsonify({'error': '不支援的檔案類型或檔案已損毀。僅接受 JPG, PNG, WebP。'}), 415

    # 提取前端傳送的文件名稱
    raw_filename = ""
    if 'X-File-Name' in request.headers:
        try:
            raw_filename = urllib.parse.unquote(request.headers.get('X-File-Name', ''))
        except Exception:
            raw_filename = request.headers.get('X-File-Name', '')

    if not raw_filename and not is_protobuf:
        if 'image' in request.files and request.files['image'].filename:
            raw_filename = request.files['image'].filename
        if not raw_filename:
            raw_filename = request.form.get('file_name', '')

    if not raw_filename and is_protobuf:
        raw_filename = getattr(req_msg, 'file_name', '')

    filename = os.path.basename(raw_filename).strip() if raw_filename else ""
    if not filename:
        filename = f"upload_{uuid.uuid4().hex[:8]}.png"
    name_root, ext = os.path.splitext(filename)
    if not ext or ext.lower() not in ['.jpg', '.jpeg', '.png', '.webp', '.bmp']:
        filename = f"{filename}.png"

    # 簡單的參數驗證
    if color_type not in ['red', 'blue', 'both']:
        return jsonify({'error': 'Invalid color_type'}), 400
    if fill_method not in ['white', 'inpaint']:
        return jsonify({'error': 'Invalid fill_method'}), 400

    norm_model = str(model_name).strip().lower().replace('_', '-').replace(' ', '-')
    if norm_model == 'klareo-1-pro':
        fill_method = 'inpaint'

    img = decode_image_bytes_exif(in_memory_file)
    if img is None:
        return jsonify({'error': 'Invalid image file'}), 400

    max_dim = 2240 if fill_method == 'inpaint' else 2048
    h, w = img.shape[:2]
    if h > max_dim or w > max_dim:
        scale = max_dim / max(h, w)
        img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)

    try:
        if fill_method == 'white':
            if deskew:
                img = perspective_correction(img)
            if whiten:
                img = whiten_background(img)
            img = process_image(img, color_type=color_type, tolerance=50, fill_method=fill_method)
            if enhance:
                img = enhance_text(img)

            is_success, im_buf_arr = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
            if not is_success:
                return jsonify({'error': 'Failed to encode processed image'}), 500
        else:
            model_info = get_ai_model(model_name)
            if model_info is None:
                return jsonify({'error': 'Magic Eraser 2.0 AI checkpoint not found. Please run train_pipeline/train.py first.'}), 500

            model, device, used_model_path = model_info
            pre_img, _ = preprocess_for_inference(
                img,
                deskew=deskew,
                perspective=deskew,
                whiten=whiten,
                autoscale=True,
                target_char_px=30.0,
                min_long_side=1024,
                max_long_side=2048,
                whiten_strength=0.88,
            )

            def predict_batch(batch_np):
                with torch.inference_mode():
                    t = torch.from_numpy(batch_np).to(device)
                    if device == 'cuda':
                        with torch.autocast(device_type="cuda", dtype=torch.float16):
                            out = model(t)
                    else:
                        out = model(t)
                    return out.float().cpu().numpy()

            out_bgr = run_tiled_rgb_inference(pre_img, predict_batch, patch_size=512, overlap=64, batch_size=4)
            out_bgr = polish_white_background(out_bgr, white_floor=226.0, sat_thresh=26.0)
            if enhance:
                out_bgr = enhance_text(out_bgr)

            is_success, im_buf_arr = cv2.imencode(".jpg", out_bgr, [cv2.IMWRITE_JPEG_QUALITY, 92])
            if not is_success:
                return jsonify({'error': 'Failed to encode processed image'}), 500

            used_model_name = os.path.basename(used_model_path)

        if is_protobuf:
            import magic_eraser_pb2
            if fill_method == 'white':
                res_msg = magic_eraser_pb2.ProcessResponse(success=True, image_data=im_buf_arr.tobytes())
            else:
                res_msg = magic_eraser_pb2.ProcessResponse(success=True, image_data=im_buf_arr.tobytes(), used_model_name=used_model_name)
            return Response(res_msg.SerializeToString(), mimetype='application/x-protobuf')
        else:
            byte_io = io.BytesIO(im_buf_arr.tobytes())
            byte_io.seek(0)
            response = send_file(byte_io, mimetype='image/jpeg')
            if fill_method != 'white':
                response.headers['X-Used-Model-Name'] = used_model_name
            return response
        
    except Exception as e:
        # M-4 修復：不洩漏內部錯誤細節
        import logging
        logging.error(f"Image processing error: {e}", exc_info=True)
        return jsonify({'error': '圖片處理失敗，請稍後再試。'}), 500

if __name__ == '__main__':
    # 啟動 Flask 伺服器
    # H-2 修復：僅綁定 localhost，避免暴露到外網
    # H-3 修復：debug 模式由環境變數控制，預設關閉
    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    print("啟動 Magic Eraser 伺服器...")
    print("請在瀏覽器開啟: http://127.0.0.1:5000")
    if debug_mode:
        print("⚠️  Debug 模式已啟用，請勿在生產環境使用！")
    app.run(host='127.0.0.1', port=5000, debug=debug_mode)
