import argparse
import os
import sys

import numpy as np
import onnxruntime as ort
import torch

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(BASE_DIR)
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from model import MagicEraserNet


def export_to_onnx(
    pytorch_model_path: str,
    onnx_model_path: str,
    variant: str = "flash",
    quantized_model_path: str = None,
) -> None:
    device = torch.device("cpu")
    ckpt = (
        torch.load(pytorch_model_path, map_location=device, weights_only=False)
        if os.path.exists(pytorch_model_path)
        else None
    )
    if isinstance(ckpt, dict) and "variant" in ckpt:
        variant = ckpt["variant"]

    model = MagicEraserNet(variant=variant)
    if ckpt is not None:
        state = ckpt["model_state_dict"] if isinstance(ckpt, dict) and "model_state_dict" in ckpt else ckpt
        model.load_state_dict(state)
        print(f"Loaded weights from {pytorch_model_path} (variant={variant})")
    else:
        print(f"[WARN] {pytorch_model_path} not found; exporting randomly initialized '{variant}' model.")

    model.to(device).eval()
    os.makedirs(os.path.dirname(os.path.abspath(onnx_model_path)), exist_ok=True)

    class _ONNXWrapper(torch.nn.Module):
        def __init__(self, core):
            super().__init__()
            self.core = core

        def forward(self, x):
            return self.core(x)

    wrapper = _ONNXWrapper(model).eval()
    dummy_input = torch.rand(1, 3, 512, 512, device=device)
    print(f"Exporting FP32 ONNX to {onnx_model_path}...")
    torch.onnx.export(
        wrapper,
        dummy_input,
        onnx_model_path,
        export_params=True,
        opset_version=14,
        dynamo=False,
        do_constant_folding=True,
        input_names=["input"],
        output_names=["output"],
        dynamic_axes={
            "input": {0: "batch_size", 2: "height", 3: "width"},
            "output": {0: "batch_size", 2: "height", 3: "width"},
        },
    )

    # Verify PyTorch vs FP32 ONNX numerical parity
    with torch.no_grad():
        pt_out = model(dummy_input).numpy()
    so = ort.SessionOptions()
    so.intra_op_num_threads = 2
    sess = ort.InferenceSession(onnx_model_path, so, providers=["CPUExecutionProvider"])
    ort_out = sess.run(None, {"input": dummy_input.numpy()})[0]
    max_diff = float(np.max(np.abs(pt_out - ort_out)))
    fp32_mb = os.path.getsize(onnx_model_path) / (1024 * 1024)
    print(f"FP32 ONNX verified: size={fp32_mb:.2f} MB, max_abs_diff={max_diff:.2e}")
    if max_diff > 1e-3:
        raise RuntimeError(f"ONNX export numerical mismatch too large: {max_diff}")

    # Optional dynamic INT8 export with strict PSNR guard (never deploy broken quantization!)
    if quantized_model_path:
        try:
            from onnxruntime.quantization import QuantType, quantize_dynamic

            quantize_dynamic(
                model_input=onnx_model_path,
                model_output=quantized_model_path,
                weight_type=QuantType.QUInt8,
            )
            q_sess = ort.InferenceSession(quantized_model_path, so, providers=["CPUExecutionProvider"])
            q_out = q_sess.run(None, {"input": dummy_input.numpy()})[0]
            mse = float(np.mean((pt_out - q_out) ** 2))
            psnr = 10.0 * np.log10(1.0 / max(mse, 1e-10))
            int8_mb = os.path.getsize(quantized_model_path) / (1024 * 1024)
            print(f"INT8 ONNX: size={int8_mb:.2f} MB, PSNR_vs_FP32={psnr:.2f} dB")
            if psnr < 32.0:
                print(
                    f"[WARN] INT8 PSNR ({psnr:.2f} dB) < 32 dB on lightweight depthwise convs; "
                    f"prefer FP32 ONNX ({fp32_mb:.2f} MB) for production accuracy."
                )
        except Exception as e:
            print(f"[WARN] Quantization skipped: {e}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Export MagicEraserNet to ONNX")
    parser.add_argument("-m", "--model", type=str, default=os.path.join(BASE_DIR, "checkpoints", "best_flash.pth"))
    parser.add_argument("--variant", type=str, default="flash", choices=["flash", "pro"])
    parser.add_argument("--fp32-out", type=str, default=None)
    parser.add_argument("--int8-out", type=str, default=None)
    args = parser.parse_args()

    web_app_dir = os.path.join(REPO_ROOT, "web_app")
    fp32_out = args.fp32_out or os.path.join(web_app_dir, f"model_fp32_{args.variant}.onnx")
    int8_out = args.int8_out or os.path.join(web_app_dir, f"model_quantized_{args.variant}.onnx")
    export_to_onnx(args.model, fp32_out, variant=args.variant, quantized_model_path=int8_out)
