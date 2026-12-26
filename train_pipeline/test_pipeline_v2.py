import io
import json
import os
import shutil
import sys
import tempfile

import cv2
import numpy as np
import pytest
import torch
from PIL import Image

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(BASE_DIR)
for p in (REPO_ROOT, BASE_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from doc_preprocessor import (
    decode_image_bytes_exif,
    estimate_text_scale_and_autoscale,
    normalize_illumination_and_whiten,
    polish_white_background,
    preprocess_for_inference,
    smart_perspective_deskew,
)
from image_processor import perspective_correction, process_image, whiten_background
from data_synthesis import ExamRestorationSynthesizer, SyntheticExamDataset
from export_onnx import export_to_onnx
from infer_python import infer_image
from loss import MagicEraserLoss
from model import MagicEraserNet
from train import RealAlignedExamDataset, run_training


def test_exif_orientation_correction():
    # Create a wide 120x60 RGB image and encode with EXIF Orientation=6 (90 deg CW rotate needed -> 60x120)
    arr = np.full((60, 120, 3), 240, dtype=np.uint8)
    arr[:, :30] = (20, 20, 220)  # colored stripe on left
    pil = Image.fromarray(arr)
    exif = pil.getexif()
    exif[0x0112] = 6  # Rotate 270 CW / 90 CW display
    buf = io.BytesIO()
    pil.save(buf, format="JPEG", exif=exif.tobytes())
    decoded = decode_image_bytes_exif(buf.getvalue())
    assert decoded is not None
    assert decoded.shape[:2] == (120, 60)


def test_safe_perspective_and_diagram_preservation():
    # 1. Real scan with printed tables must NOT be falsely cropped
    scan_table = cv2.imread(os.path.join(REPO_ROOT, "real_data", "input", "IMG_20260627_0001.png"))
    if scan_table is not None:
        warped, meta = smart_perspective_deskew(scan_table)
        assert meta["perspective_warped"] == 0.0
        assert warped.shape[0] > scan_table.shape[0] * 0.9

    # 2. Real scan with large solid dark bulb diagrams must keep dark interiors intact after whitening
    scan_bulb = cv2.imread(os.path.join(REPO_ROOT, "real_data", "input", "IMG_20260627_0007.png"))
    if scan_bulb is not None:
        w_out = whiten_background(scan_bulb)
        assert float(np.percentile(w_out, 90)) >= 250.0
        # Bulb interiors around y=1400..1750 remain dark (< 50), not washed out gray
        roi = cv2.cvtColor(w_out[1300:1800, 700:2600], cv2.COLOR_BGR2GRAY)
        assert float(np.percentile(roi, 5)) < 45.0


def test_ugly_phone_photo_preprocessing_and_autoscale():
    # Build synthetic low-res shadowed yellow phone photo on a dark desk
    clean = np.full((800, 600, 3), 255, dtype=np.uint8)
    for y in range(60, 740, 48):
        cv2.putText(clean, "1. (A) x + y = 12  (B) 2x - 3 = 7", (30, y), cv2.FONT_HERSHEY_SIMPLEX, 0.72, (20, 20, 20), 2)
    # Red & blue handwriting
    cv2.line(clean, (40, 110), (140, 160), (20, 20, 220), 3)
    cv2.circle(clean, (200, 200), 22, (210, 40, 20), 3)

    # Darken + diagonal shadow + yellow tungsten tint
    yy, xx = np.mgrid[0:800, 0:600].astype(np.float32)
    shadow = 0.45 + 0.45 * (xx / 600.0)
    tint = np.array([0.70, 0.84, 0.94], dtype=np.float32).reshape(1, 1, 3)
    ugly = np.clip(clean.astype(np.float32) * shadow[..., None] * tint, 0, 255).astype(np.uint8)

    # Embed tilted onto dark desk
    desk = np.full((1000, 800, 3), (40, 50, 65), dtype=np.uint8)
    src = np.float32([[0, 0], [600, 0], [600, 800], [0, 800]])
    dst = np.float32([[90, 80], [690, 120], [720, 910], [70, 880]])
    M = cv2.getPerspectiveTransform(src, dst)
    warped = cv2.warpPerspective(ugly, M, (800, 1000))
    msk = cv2.warpPerspective(np.full((800, 600), 255, dtype=np.uint8), M, (800, 1000))
    photo = np.where(msk[..., None] > 128, warped, desk)

    pre, meta = preprocess_for_inference(photo, min_long_side=1024, max_long_side=2048)
    pre_white = polish_white_background(pre)
    assert meta["perspective_warped"] == 1.0
    assert pre_white.shape[0] >= 1024 or pre_white.shape[1] >= 1024
    # Background must now be clean bright white even on originally shadowed side
    assert float(np.percentile(pre_white, 85)) >= 245.0


def test_synthesis_and_real_manifest():
    synth = ExamRestorationSynthesizer(
        patch_size=256, real_clean_dir=os.path.join(REPO_ROOT, "real_data", "target")
    )
    assert len(synth.hw_fonts) >= 2, "Expected at least 2 verified handwriting fonts"

    ds = SyntheticExamDataset(length=4, patch_size=256, real_clean_dir=os.path.join(REPO_ROOT, "real_data", "target"))
    inp, tgt, msk = ds[0]
    assert inp.shape == (3, 256, 256)
    assert tgt.shape == (3, 256, 256)
    assert msk.shape == (1, 256, 256)
    assert 0.0 <= inp.min() and inp.max() <= 1.0
    assert float(torch.quantile(tgt, 0.90)) >= 0.95  # Clean white target paper

    manifest_path = os.path.join(REPO_ROOT, "real_data", "dataset_manifest.json")
    assert os.path.exists(manifest_path)
    with open(manifest_path, "r", encoding="utf-8") as f:
        m = json.load(f)
    train_names = {x["filename"] for x in m["train"]}
    val_names = {x["filename"] for x in m["val"]}
    assert len(train_names) >= 10
    assert len(val_names) >= 2
    assert train_names.isdisjoint(val_names)

    real_ds = RealAlignedExamDataset(manifest_path, split="train", patch_size=256, length=4, max_pages=2)
    ri, rt, rm = real_ds[0]
    assert ri.shape == (3, 256, 256)
    assert rt.shape == (3, 256, 256)
    assert rm.shape == (1, 256, 256)


@pytest.mark.parametrize("variant", ["flash", "pro"])
def test_model_and_loss_forward_backward(variant):
    model = MagicEraserNet(variant=variant)
    criterion = MagicEraserLoss()
    x = torch.rand(2, 3, 256, 256)
    tgt = torch.rand(2, 3, 256, 256)
    msk = (torch.rand(2, 1, 256, 256) > 0.85).float()

    aux = model(x, return_aux=True)
    assert aux["output"].shape == (2, 3, 256, 256)
    assert aux["mask"].shape == (2, 1, 256, 256)
    losses = criterion(aux, tgt, msk)
    assert torch.isfinite(losses["total"])
    losses["total"].backward()

    # Eval single-tensor return
    model.eval()
    with torch.no_grad():
        out = model(x)
    assert out.shape == (2, 3, 256, 256)


def test_end_to_end_train_onnx_infer_and_flask_api(tmp_path):
    ckpt_dir = str(tmp_path / "ckpts")
    stats = run_training(
        variant="flash",
        mode="mixed",
        epochs=2,
        batch_size=2,
        grad_accum=2,
        lr=5e-4,
        patch_size=256,
        samples_per_epoch=8,
        val_samples=4,
        num_workers=0,
        resume=False,
        max_steps_per_epoch=4,
        checkpoint_dir=ckpt_dir,
        export_onnx_on_finish=False,
        max_real_pages=2,
    )
    best_pth = os.path.join(ckpt_dir, "best_flash.pth")
    latest_pth = os.path.join(ckpt_dir, "latest_flash.pth")
    preview_png = os.path.join(ckpt_dir, "val_preview_latest_flash.png")
    assert os.path.exists(best_pth)
    assert os.path.exists(latest_pth)
    assert os.path.exists(preview_png)
    assert np.isfinite(stats["best_psnr"])

    fp32_onnx = str(tmp_path / "model_fp32_flash.onnx")
    int8_onnx = str(tmp_path / "model_quantized_flash.onnx")
    export_to_onnx(best_pth, fp32_onnx, variant="flash", quantized_model_path=int8_onnx)
    assert os.path.exists(fp32_onnx)

    # Create gray-shadowed test photo and run infer_image using exported ONNX
    photo = np.full((600, 500, 3), 175, dtype=np.uint8)
    cv2.putText(photo, "Exam Q1: 2 + 2 = 4", (30, 140), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (15, 15, 15), 2)
    cv2.line(photo, (40, 200), (200, 220), (15, 15, 220), 4)
    in_path = str(tmp_path / "gray_photo.png")
    out_path = str(tmp_path / "gray_cleaned.png")
    cv2.imwrite(in_path, photo)

    infer_image(in_path, fp32_onnx, output_path=out_path, variant="flash", patch_size=512, overlap=64, batch_size=2)
    assert os.path.exists(out_path)
    cleaned = cv2.imread(out_path)
    assert cleaned is not None
    assert float(np.percentile(cleaned, 90)) >= 245.0

    # Test Flask API endpoint (api/index.py) white mode + 3ch ONNX mode
    sys.path.insert(0, os.path.join(REPO_ROOT, "api"))
    import index as api_index

    client = api_index.app.test_client()
    _, jpg_bytes = cv2.imencode(".jpg", photo)
    probe_name = "_pytest_api_probe.jpg"

    try:
        # 1. White mode
        resp_w = client.post(
            "/api/index",
            data={"image": (io.BytesIO(jpg_bytes.tobytes()), probe_name), "fill_method": "white", "color_type": "both"},
            content_type="multipart/form-data",
        )
        assert resp_w.status_code == 200
        assert resp_w.mimetype == "image/jpeg"

        # 2. AI 3ch ONNX mode (inject temporary session into ORT_SESSIONS)
        import onnxruntime as ort
        sess = ort.InferenceSession(fp32_onnx, providers=["CPUExecutionProvider"])
        api_index.ORT_SESSIONS["klareo-1-flash"] = (sess, fp32_onnx, 3)
        resp_ai = client.post(
            "/api/index",
            data={
                "image": (io.BytesIO(jpg_bytes.tobytes()), probe_name),
                "fill_method": "inpaint",
                "model_name": "klareo-1-flash",
            },
            content_type="multipart/form-data",
        )
        assert resp_ai.status_code == 200
        assert resp_ai.mimetype == "image/jpeg"
        ai_arr = cv2.imdecode(np.frombuffer(resp_ai.data, np.uint8), cv2.IMREAD_COLOR)
        assert ai_arr is not None
        assert float(np.percentile(ai_arr, 90)) >= 240.0
    finally:
        for fn in (probe_name, "_pytest_api_probe_ai_cleaned.jpg"):
            fp = os.path.join(BASE_DIR, fn)
            if os.path.exists(fp):
                os.remove(fp)


def test_training_convergence_and_protobuf_and_local_server(tmp_path):
    # 1. Verify actual rapid convergence on gray/shadowed handwritten exam patches
    torch.manual_seed(42)
    synth = ExamRestorationSynthesizer(patch_size=256)
    batch_inp, batch_tgt, batch_msk = [], [], []
    for _ in range(2):
        inp, tgt, msk = synth.generate_sample()
        batch_inp.append(torch.from_numpy(inp.transpose(2, 0, 1)).float() / 255.0)
        batch_tgt.append(torch.from_numpy(tgt.transpose(2, 0, 1)).float() / 255.0)
        batch_msk.append(torch.from_numpy(msk[None, ...]).float())
    x = torch.stack(batch_inp)
    y = torch.stack(batch_tgt)
    m = torch.stack(batch_msk)

    net = MagicEraserNet(variant="flash").train()
    crit = MagicEraserLoss()
    opt = torch.optim.AdamW(net.parameters(), lr=2e-3)

    losses_hist = []
    for step in range(18):
        opt.zero_grad()
        aux = net(x, return_aux=True)
        ld = crit(aux, y, m)
        ld["total"].backward()
        opt.step()
        losses_hist.append(ld["total"].item())

    assert losses_hist[-1] < losses_hist[0] * 0.65, f"Loss did not converge: {losses_hist[0]:.4f} -> {losses_hist[-1]:.4f}"

    # 2. Verify Protobuf request/response contract in api/index.py & local_server.py
    import magic_eraser_pb2
    sys.path.insert(0, os.path.join(REPO_ROOT, "api"))
    import index as api_index
    import local_server

    photo = np.full((512, 512, 3), 180, dtype=np.uint8)
    cv2.putText(photo, "Test 123", (30, 120), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (15, 15, 15), 2)
    _, jpg = cv2.imencode(".jpg", photo)

    req_pb = magic_eraser_pb2.ProcessRequest(
        image_data=jpg.tobytes(),
        color_type="both",
        fill_method="white",
        enhance=False,
        deskew=True,
        whiten=True,
        model_name="klareo-1-flash",
    )

    api_client = api_index.app.test_client()
    r_pb = api_client.post(
        "/api/index",
        data=req_pb.SerializeToString(),
        headers={"Content-Type": "application/x-protobuf", "X-File-Name": "_pytest_pb.jpg"},
    )
    assert r_pb.status_code == 200
    res_pb = magic_eraser_pb2.ProcessResponse()
    res_pb.ParseFromString(r_pb.data)
    assert res_pb.success is True
    assert len(res_pb.image_data) > 100

    # Local server AI mode with injected trained net
    ckpt_tmp = str(tmp_path / "best_flash.pth")
    torch.save({"variant": "flash", "model_state_dict": net.state_dict()}, ckpt_tmp)
    local_server.AI_MODELS["flash"] = (net.eval(), "cpu", ckpt_tmp)
    local_client = local_server.app.test_client()
    r_loc = local_client.post(
        "/api/process",
        data={
            "image": (io.BytesIO(jpg.tobytes()), "_pytest_loc.jpg"),
            "fill_method": "inpaint",
            "model_name": "klareo-1-flash",
        },
        content_type="multipart/form-data",
    )
    assert r_loc.status_code == 200
    assert r_loc.mimetype == "image/jpeg"

    pb_dbg = os.path.join(BASE_DIR, "_pytest_pb.jpg")
    if os.path.exists(pb_dbg):
        os.remove(pb_dbg)

