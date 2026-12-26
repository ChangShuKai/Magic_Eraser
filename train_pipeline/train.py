import argparse
import json
import math
import os
import random
import sys
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np
import torch
import torch.optim as optim
from torch.optim.lr_scheduler import CosineAnnealingLR, LinearLR, SequentialLR
from torch.utils.data import ConcatDataset, DataLoader, Dataset

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(BASE_DIR)
for p in (REPO_ROOT, BASE_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from data_synthesis import ExamRestorationSynthesizer, SyntheticExamDataset
from loss import MagicEraserLoss, ssim_rgb
from model import MagicEraserNet


class RealAlignedExamDataset(Dataset):
    """
    Loads curated (input, aligned_target, pseudo_mask) pairs from real_data/dataset_manifest.json.
    Applies multi-scale sampling + camera/gray-paper degradations on inputs while preserving
    clean pure-white targets.
    """

    def __init__(
        self,
        manifest_path: str,
        split: str = "train",
        patch_size: int = 512,
        length: int = 500,
        degrade_prob: float = 0.65,
        deterministic_seed: Optional[int] = None,
        max_pages: Optional[int] = None,
    ):
        self.patch_size = patch_size
        self.length = length
        self.degrade_prob = degrade_prob
        self.split = split
        self.deterministic_seed = deterministic_seed
        self.synth = ExamRestorationSynthesizer(patch_size=patch_size)

        self.pairs: List[Tuple[np.ndarray, np.ndarray, np.ndarray]] = []
        if os.path.exists(manifest_path):
            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)
            entries = manifest.get(split, [])
            for item in entries:
                if max_pages is not None and len(self.pairs) >= max_pages:
                    break
                if item.get("dirty_target_pct", 0.0) > 0.35:
                    continue
                inp_p = os.path.join(REPO_ROOT, item["input_path"])
                tgt_p = os.path.join(REPO_ROOT, item["target_path"])
                msk_p = os.path.join(REPO_ROOT, item["mask_path"])
                if os.path.exists(inp_p) and os.path.exists(tgt_p) and os.path.exists(msk_p):
                    inp = cv2.cvtColor(cv2.imread(inp_p, cv2.IMREAD_COLOR), cv2.COLOR_BGR2RGB)
                    tgt = cv2.cvtColor(cv2.imread(tgt_p, cv2.IMREAD_COLOR), cv2.COLOR_BGR2RGB)
                    msk = cv2.imread(msk_p, cv2.IMREAD_GRAYSCALE)
                    if inp is not None and tgt is not None and msk is not None:
                        self.pairs.append((inp, tgt, msk))
        print(f"[RealAlignedExamDataset:{split}] Loaded {len(self.pairs)} aligned image pairs.")

    def __len__(self) -> int:
        return self.length if self.pairs else 0

    def __getitem__(self, idx: int) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        if self.deterministic_seed is not None:
            py_state = random.getstate()
            np_state = np.random.get_state()
            random.seed(self.deterministic_seed + idx * 131)
            np.random.seed((self.deterministic_seed + idx * 131) % (2**32 - 1))
            res = self._sample_item()
            random.setstate(py_state)
            np.random.set_state(np_state)
            return res
        return self._sample_item()

    def _sample_item(self) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        inp_img, tgt_img, msk_img = random.choice(self.pairs)
        ph, pw = inp_img.shape[:2]
        ps = self.patch_size

        scale = random.uniform(0.65, 1.35) if self.split == "train" else 1.0
        src_sz = max(192, min(int(round(ps / scale)), min(ph, pw)))

        # Attention-based sampling: 70% centered near handwriting strokes, 30% printed/background
        prefer_hw = random.random() < 0.70
        best_crop = None
        for _ in range(10):
            x0 = random.randint(0, max(0, pw - src_sz))
            y0 = random.randint(0, max(0, ph - src_sz))
            m_crop = msk_img[y0 : y0 + src_sz, x0 : x0 + src_sz]
            if not prefer_hw or np.mean(m_crop > 127) > 0.008:
                best_crop = (x0, y0)
                break
        if best_crop is None:
            best_crop = (random.randint(0, max(0, pw - src_sz)), random.randint(0, max(0, ph - src_sz)))

        x0, y0 = best_crop
        inp_c = inp_img[y0 : y0 + src_sz, x0 : x0 + src_sz]
        tgt_c = tgt_img[y0 : y0 + src_sz, x0 : x0 + src_sz]
        msk_c = msk_img[y0 : y0 + src_sz, x0 : x0 + src_sz]

        if src_sz != ps:
            interp = cv2.INTER_AREA if src_sz > ps else cv2.INTER_CUBIC
            inp_c = cv2.resize(inp_c, (ps, ps), interpolation=interp)
            tgt_c = cv2.resize(tgt_c, (ps, ps), interpolation=interp)
            msk_c = cv2.resize(msk_c, (ps, ps), interpolation=cv2.INTER_NEAREST)

        if self.split == "train":
            k_rot = random.randint(0, 3)
            if k_rot:
                inp_c = np.rot90(inp_c, k_rot).copy()
                tgt_c = np.rot90(tgt_c, k_rot).copy()
                msk_c = np.rot90(msk_c, k_rot).copy()
            if random.random() < 0.5:
                inp_c = np.fliplr(inp_c).copy()
                tgt_c = np.fliplr(tgt_c).copy()
                msk_c = np.fliplr(msk_c).copy()

        if random.random() < self.degrade_prob:
            inp_c = self.synth.apply_real_world_degradation(inp_c, tgt_c)

        inp_t = torch.from_numpy(inp_c.transpose(2, 0, 1)).float() / 255.0
        tgt_t = torch.from_numpy(tgt_c.transpose(2, 0, 1)).float() / 255.0
        msk_t = torch.from_numpy((msk_c > 127).astype(np.float32)[None, ...])
        return inp_t, tgt_t, msk_t


def compute_psnr(pred: torch.Tensor, target: torch.Tensor) -> float:
    mse = torch.mean((pred.float() - target.float()) ** 2).item()
    return 10.0 * math.log10(1.0 / max(mse, 1e-10))


def save_val_preview(
    inputs: torch.Tensor,
    preds: torch.Tensor,
    masks: torch.Tensor,
    targets: torch.Tensor,
    out_path: str,
    max_rows: int = 4,
) -> None:
    rows = []
    n = min(max_rows, inputs.size(0))
    for i in range(n):
        inp_np = (inputs[i].clamp(0, 1).cpu().numpy().transpose(1, 2, 0) * 255.0).astype(np.uint8)
        prd_np = (preds[i].clamp(0, 1).cpu().numpy().transpose(1, 2, 0) * 255.0).astype(np.uint8)
        msk_np = (masks[i, 0].clamp(0, 1).cpu().numpy() * 255.0).astype(np.uint8)
        msk_rgb = np.stack([msk_np, msk_np, msk_np], axis=2)
        tgt_np = (targets[i].clamp(0, 1).cpu().numpy().transpose(1, 2, 0) * 255.0).astype(np.uint8)
        row = np.concatenate([inp_np, prd_np, msk_rgb, tgt_np], axis=1)
        rows.append(row)
    if rows:
        grid = np.concatenate(rows, axis=0)
        cv2.imwrite(out_path, cv2.cvtColor(grid, cv2.COLOR_RGB2BGR))


@torch.no_grad()
def evaluate(model: MagicEraserNet, loader: DataLoader, criterion: MagicEraserLoss, device: torch.device, preview_path: Optional[str] = None) -> Dict[str, float]:
    model.eval()
    totals = {"loss": 0.0, "psnr": 0.0, "ssim": 0.0, "iou": 0.0}
    count = 0
    saved_preview = False

    for inp, tgt, msk in loader:
        inp, tgt, msk = inp.to(device), tgt.to(device), msk.to(device)
        aux = model(inp, return_aux=True)
        losses = criterion(aux, tgt, msk)

        pred = aux["output"].clamp(0.0, 1.0)
        pred_mask_bin = (aux["mask"] > 0.5).float()
        tgt_mask_bin = (msk > 0.25).float()
        inter = (pred_mask_bin * tgt_mask_bin).sum().item()
        union = ((pred_mask_bin + tgt_mask_bin) > 0).float().sum().item()

        bs = inp.size(0)
        totals["loss"] += losses["total"].item() * bs
        totals["psnr"] += compute_psnr(pred, tgt) * bs
        totals["ssim"] += ssim_rgb(pred, tgt).item() * bs
        totals["iou"] += (inter / max(union, 1.0)) * bs
        count += bs

        if preview_path and not saved_preview:
            save_val_preview(inp, pred, aux["mask"], tgt, preview_path)
            saved_preview = True

    if count == 0:
        return totals
    return {k: v / count for k, v in totals.items()}


def run_training(
    variant: str = "flash",
    mode: str = "mixed",
    epochs: int = 80,
    batch_size: int = 4,
    grad_accum: int = 4,
    lr: float = 3e-4,
    patch_size: int = 512,
    samples_per_epoch: int = 800,
    val_samples: int = 48,
    num_workers: int = 2,
    vram_fraction: float = 0.85,
    resume: bool = True,
    max_steps_per_epoch: Optional[int] = None,
    checkpoint_dir: Optional[str] = None,
    export_onnx_on_finish: bool = False,
    max_real_pages: Optional[int] = None,
) -> Dict[str, float]:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    if device.type == "cuda" and 0.0 < vram_fraction < 1.0:
        torch.cuda.set_per_process_memory_fraction(vram_fraction, 0)
    if device.type == "cpu":
        torch.set_num_threads(min(4, os.cpu_count() or 2))

    ckpt_dir = checkpoint_dir or os.path.join(BASE_DIR, "checkpoints")
    os.makedirs(ckpt_dir, exist_ok=True)

    manifest_path = os.path.join(REPO_ROOT, "real_data", "dataset_manifest.json")
    real_clean_dir = os.path.join(REPO_ROOT, "real_data", "target")

    # Build datasets
    if mode == "real":
        train_ds = RealAlignedExamDataset(
            manifest_path, split="train", patch_size=patch_size, length=samples_per_epoch,
            degrade_prob=0.55, max_pages=max_real_pages,
        )
    elif mode == "synthetic":
        train_ds = SyntheticExamDataset(length=samples_per_epoch, patch_size=patch_size, real_clean_dir=real_clean_dir)
    else:  # mixed (recommended)
        synth_len = max(1, int(samples_per_epoch * 0.70))
        real_len = max(1, samples_per_epoch - synth_len)
        synth_ds = SyntheticExamDataset(length=synth_len, patch_size=patch_size, real_clean_dir=real_clean_dir)
        real_ds = RealAlignedExamDataset(
            manifest_path, split="train", patch_size=patch_size, length=real_len,
            degrade_prob=0.65, max_pages=max_real_pages,
        )
        train_ds = ConcatDataset([synth_ds, real_ds]) if len(real_ds) > 0 else synth_ds

    val_synth = SyntheticExamDataset(
        length=max(2, int(val_samples * 0.65)),
        patch_size=patch_size,
        real_clean_dir=real_clean_dir,
        deterministic_seed=202601,
    )
    val_real = RealAlignedExamDataset(
        manifest_path,
        split="val",
        patch_size=patch_size,
        length=max(2, val_samples - len(val_synth)),
        degrade_prob=0.60,
        deterministic_seed=202609,
        max_pages=max_real_pages,
    )
    val_ds = ConcatDataset([val_synth, val_real]) if len(val_real) > 0 else val_synth

    train_loader = DataLoader(
        train_ds,
        batch_size=batch_size,
        shuffle=True,
        num_workers=num_workers if device.type == "cuda" else 0,
        pin_memory=(device.type == "cuda"),
        drop_last=(len(train_ds) >= batch_size),
    )
    val_loader = DataLoader(val_ds, batch_size=batch_size, shuffle=False, num_workers=0)

    model = MagicEraserNet(variant=variant).to(device)
    criterion = MagicEraserLoss().to(device)
    optimizer = optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)

    warmup_epochs = min(3, max(1, epochs // 10))
    warmup_sched = LinearLR(optimizer, start_factor=0.2, total_iters=warmup_epochs)
    cosine_sched = CosineAnnealingLR(optimizer, T_max=max(1, epochs - warmup_epochs), eta_min=1e-6)
    scheduler = SequentialLR(optimizer, schedulers=[warmup_sched, cosine_sched], milestones=[warmup_epochs])

    use_amp = device.type == "cuda"
    scaler = torch.amp.GradScaler("cuda", enabled=use_amp)

    latest_path = os.path.join(ckpt_dir, f"latest_{variant}.pth")
    best_path = os.path.join(ckpt_dir, f"best_{variant}.pth")
    start_epoch = 0
    best_psnr = -1e9

    if resume and os.path.exists(latest_path):
        ckpt = torch.load(latest_path, map_location=device, weights_only=False)
        model.load_state_dict(ckpt["model_state_dict"])
        if "optimizer_state_dict" in ckpt:
            optimizer.load_state_dict(ckpt["optimizer_state_dict"])
        if "scheduler_state_dict" in ckpt:
            scheduler.load_state_dict(ckpt["scheduler_state_dict"])
        if "scaler_state_dict" in ckpt and use_amp:
            scaler.load_state_dict(ckpt["scaler_state_dict"])
        start_epoch = int(ckpt.get("epoch", 0))
        best_psnr = float(ckpt.get("best_psnr", -1e9))
        print(f"[Resume] Loaded {latest_path} at epoch {start_epoch} (best_psnr={best_psnr:.2f} dB)")

    print(
        f"[Train] variant={variant}, mode={mode}, device={device}, "
        f"epochs={start_epoch}->{start_epoch + epochs}, batch={batch_size}x{grad_accum}"
    )

    last_val = {}
    for epoch in range(start_epoch, start_epoch + epochs):
        model.train()
        optimizer.zero_grad(set_to_none=True)
        running_loss = 0.0
        steps_done = 0

        for step, (inp, tgt, msk) in enumerate(train_loader):
            if max_steps_per_epoch is not None and step >= max_steps_per_epoch:
                break
            inp = inp.to(device, non_blocking=True)
            tgt = tgt.to(device, non_blocking=True)
            msk = msk.to(device, non_blocking=True)

            with torch.amp.autocast("cuda", enabled=use_amp):
                aux = model(inp, return_aux=True)
                losses = criterion(aux, tgt, msk)
                loss_scaled = losses["total"] / float(grad_accum)

            scaler.scale(loss_scaled).backward()
            running_loss += losses["total"].item()
            steps_done += 1

            if (step + 1) % grad_accum == 0 or (step + 1) == len(train_loader):
                scaler.unscale_(optimizer)
                torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=1.0)
                scaler.step(optimizer)
                scaler.update()
                optimizer.zero_grad(set_to_none=True)

            if step % 20 == 0:
                print(
                    f"Epoch [{epoch + 1}/{start_epoch + epochs}] Step [{step}/{len(train_loader)}] "
                    f"Loss={losses['total'].item():.4f} (recon={losses['recon'].item():.4f}, "
                    f"paper={losses['paper'].item():.4f}, mask={losses['mask'].item():.4f})"
                )

        scheduler.step()
        avg_train_loss = running_loss / max(1, steps_done)

        preview_file = os.path.join(ckpt_dir, f"val_preview_latest_{variant}.png")
        val_stats = evaluate(model, val_loader, criterion, device, preview_path=preview_file)
        last_val = val_stats
        cur_lr = optimizer.param_groups[0]["lr"]

        print(
            f"[Epoch {epoch + 1}] train_loss={avg_train_loss:.4f} | "
            f"val_loss={val_stats['loss']:.4f}, val_PSNR={val_stats['psnr']:.2f}dB, "
            f"val_SSIM={val_stats['ssim']:.4f}, mask_IoU={val_stats['iou']:.3f}, lr={cur_lr:.2e}"
        )

        ckpt_payload = {
            "epoch": epoch + 1,
            "variant": variant,
            "model_state_dict": model.state_dict(),
            "optimizer_state_dict": optimizer.state_dict(),
            "scheduler_state_dict": scheduler.state_dict(),
            "scaler_state_dict": scaler.state_dict() if use_amp else None,
            "best_psnr": max(best_psnr, val_stats["psnr"]),
            "val_stats": val_stats,
        }
        torch.save(ckpt_payload, latest_path)

        if val_stats["psnr"] > best_psnr:
            best_psnr = val_stats["psnr"]
            torch.save(ckpt_payload, best_path)
            print(f"  -> New BEST checkpoint saved: {best_path} ({best_psnr:.2f} dB)")

    if export_onnx_on_finish:
        from export_onnx import export_to_onnx

        web_app_dir = os.path.join(REPO_ROOT, "web_app")
        fp32_out = os.path.join(web_app_dir, f"model_fp32_{variant}.onnx")
        int8_out = os.path.join(web_app_dir, f"model_quantized_{variant}.onnx")
        export_to_onnx(best_path if os.path.exists(best_path) else latest_path, fp32_out, variant=variant, quantized_model_path=int8_out)

    return {"best_psnr": best_psnr, **last_val}


def main():
    parser = argparse.ArgumentParser(description="Magic Eraser 2.0 統一訓練腳本")
    parser.add_argument("--variant", type=str, default="flash", choices=["flash", "pro"])
    parser.add_argument("--mode", type=str, default="mixed", choices=["mixed", "synthetic", "real"])
    parser.add_argument("--epochs", type=int, default=80)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--grad-accum", type=int, default=4)
    parser.add_argument("--lr", type=float, default=3e-4)
    parser.add_argument("--patch-size", type=int, default=512)
    parser.add_argument("--samples", type=int, default=800)
    parser.add_argument("--val-samples", type=int, default=48)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--vram-fraction", type=float, default=0.85)
    parser.add_argument("--no-resume", action="store_true")
    parser.add_argument("--export-onnx", action="store_true")
    args = parser.parse_args()

    run_training(
        variant=args.variant,
        mode=args.mode,
        epochs=args.epochs,
        batch_size=args.batch_size,
        grad_accum=args.grad_accum,
        lr=args.lr,
        patch_size=args.patch_size,
        samples_per_epoch=args.samples,
        val_samples=args.val_samples,
        num_workers=args.workers,
        vram_fraction=args.vram_fraction,
        resume=not args.no_resume,
        export_onnx_on_finish=args.export_onnx,
    )


if __name__ == "__main__":
    main()
