from typing import Dict

import torch
import torch.nn as nn
import torch.nn.functional as F


def _gaussian_window(window_size: int, sigma: float, channels: int, device: torch.device, dtype: torch.dtype) -> torch.Tensor:
    coords = torch.arange(window_size, device=device, dtype=dtype) - (window_size // 2)
    g = torch.exp(-(coords ** 2) / (2.0 * sigma ** 2))
    g = g / g.sum()
    w2d = g.unsqueeze(1) * g.unsqueeze(0)
    return w2d.unsqueeze(0).unsqueeze(0).expand(channels, 1, window_size, window_size).contiguous()


def ssim_rgb(img1: torch.Tensor, img2: torch.Tensor, window_size: int = 11) -> torch.Tensor:
    img1 = img1.float()
    img2 = img2.float()
    channels = img1.size(1)
    win = _gaussian_window(window_size, 1.5, channels, img1.device, img1.dtype)
    pad = window_size // 2

    mu1 = F.conv2d(img1, win, padding=pad, groups=channels)
    mu2 = F.conv2d(img2, win, padding=pad, groups=channels)

    mu1_sq = mu1.pow(2)
    mu2_sq = mu2.pow(2)
    mu1_mu2 = mu1 * mu2

    sigma1_sq = F.conv2d(img1 * img1, win, padding=pad, groups=channels) - mu1_sq
    sigma2_sq = F.conv2d(img2 * img2, win, padding=pad, groups=channels) - mu2_sq
    sigma12 = F.conv2d(img1 * img2, win, padding=pad, groups=channels) - mu1_mu2

    c1 = 0.01 ** 2
    c2 = 0.03 ** 2
    num = (2.0 * mu1_mu2 + c1) * (2.0 * sigma12 + c2)
    den = (mu1_sq + mu2_sq + c1) * (sigma1_sq + sigma2_sq + c2)
    return (num / (den + 1e-8)).mean()


def charbonnier_loss(pred: torch.Tensor, target: torch.Tensor, weights: torch.Tensor = None, eps: float = 1e-3) -> torch.Tensor:
    diff = torch.sqrt((pred - target) ** 2 + eps ** 2) - eps
    if weights is not None:
        return (diff * weights).sum() / (weights.sum() * pred.size(1) + 1e-6)
    return diff.mean()


def dice_loss_from_probs(probs: torch.Tensor, target: torch.Tensor, smooth: float = 1.0) -> torch.Tensor:
    probs_f = probs.float().view(probs.size(0), -1)
    target_f = (target.float() > 0.25).float().view(target.size(0), -1)
    inter = (probs_f * target_f).sum(dim=1)
    union = probs_f.sum(dim=1) + target_f.sum(dim=1)
    dice = (2.0 * inter + smooth) / (union + smooth)
    return (1.0 - dice).mean()


def focal_bce_with_logits(
    logits: torch.Tensor,
    target: torch.Tensor,
    gamma: float = 1.5,
    pos_weight: float = 4.0,
) -> torch.Tensor:
    logits_f = logits.float()
    target_bin = (target.float() > 0.25).float()
    bce = F.binary_cross_entropy_with_logits(logits_f, target_bin, reduction="none")
    probs = torch.sigmoid(logits_f)
    pt = torch.where(target_bin > 0.5, probs, 1.0 - probs)
    focal_w = (1.0 - pt).pow(gamma)
    cls_w = torch.where(target_bin > 0.5, pos_weight, 1.0)
    return (bce * focal_w * cls_w).mean()


def gradient_loss(pred: torch.Tensor, target: torch.Tensor, weights: torch.Tensor = None) -> torch.Tensor:
    pred_l = 0.299 * pred[:, 0:1] + 0.587 * pred[:, 1:2] + 0.114 * pred[:, 2:3]
    tgt_l = 0.299 * target[:, 0:1] + 0.587 * target[:, 1:2] + 0.114 * target[:, 2:3]

    dx_p = pred_l[:, :, :, 1:] - pred_l[:, :, :, :-1]
    dx_t = tgt_l[:, :, :, 1:] - tgt_l[:, :, :, :-1]
    dy_p = pred_l[:, :, 1:, :] - pred_l[:, :, :-1, :]
    dy_t = tgt_l[:, :, 1:, :] - tgt_l[:, :, :-1, :]

    if weights is not None:
        wx = weights[:, :, :, 1:]
        wy = weights[:, :, 1:, :]
        lx = (torch.abs(dx_p - dx_t) * wx).sum() / (wx.sum() + 1e-6)
        ly = (torch.abs(dy_p - dy_t) * wy).sum() / (wy.sum() + 1e-6)
        return lx + ly
    return F.l1_loss(dx_p, dx_t) + F.l1_loss(dy_p, dy_t)


class MagicEraserLoss(nn.Module):
    """
    Multi-objective AMP-safe loss for Dual-Head Document Restoration:
      1. Weighted Charbonnier reconstruction (emphasizes handwriting + printed overlap zones 7x)
      2. Paper branch clean whitening consistency on non-handwriting regions
      3. Handwriting mask supervision (Focal-BCE + Dice)
      4. Gradient / edge sharpness loss
      5. RGB SSIM structural similarity loss
    """

    def __init__(
        self,
        lambda_recon: float = 1.5,
        lambda_paper: float = 0.8,
        lambda_mask: float = 0.6,
        lambda_grad: float = 0.6,
        lambda_ssim: float = 0.5,
    ):
        super().__init__()
        self.lambda_recon = lambda_recon
        self.lambda_paper = lambda_paper
        self.lambda_mask = lambda_mask
        self.lambda_grad = lambda_grad
        self.lambda_ssim = lambda_ssim

    def forward(
        self,
        outputs: Dict[str, torch.Tensor],
        target_rgb: torch.Tensor,
        target_mask: torch.Tensor,
        has_mask: torch.Tensor = None,
    ) -> Dict[str, torch.Tensor]:
        pred_rgb = outputs["output"]
        pred_mask = outputs["mask"]
        mask_logits = outputs["mask_logits"]
        clean_paper = outputs["clean_paper"]

        # Dilate target mask slightly so printed-text / ink intersection boundaries receive full focus
        dilated_mask = F.max_pool2d(target_mask, kernel_size=5, stride=1, padding=2)
        pixel_weights = 1.0 + 6.0 * dilated_mask

        loss_recon = charbonnier_loss(pred_rgb, target_rgb, weights=pixel_weights)
        loss_grad = gradient_loss(pred_rgb, target_rgb, weights=pixel_weights)
        loss_ssim = 1.0 - ssim_rgb(pred_rgb, target_rgb)

        # Supervise clean_paper branch specifically on non-handwriting background & printed text
        bg_only = torch.clamp(1.0 - dilated_mask, 0.0, 1.0)
        loss_paper = charbonnier_loss(clean_paper, target_rgb, weights=bg_only + 0.05)

        if has_mask is None:
            loss_mask = 0.55 * focal_bce_with_logits(mask_logits, target_mask) + 0.45 * dice_loss_from_probs(pred_mask, target_mask)
        else:
            valid = has_mask.view(-1, 1, 1, 1).float()
            if valid.sum() > 0:
                bce_part = focal_bce_with_logits(mask_logits * valid, target_mask * valid)
                dice_part = dice_loss_from_probs(pred_mask * valid, target_mask * valid)
                loss_mask = 0.55 * bce_part + 0.45 * dice_part
            else:
                loss_mask = pred_rgb.sum() * 0.0

        total = (
            self.lambda_recon * loss_recon
            + self.lambda_paper * loss_paper
            + self.lambda_mask * loss_mask
            + self.lambda_grad * loss_grad
            + self.lambda_ssim * loss_ssim
        )

        return {
            "total": total,
            "recon": loss_recon.detach(),
            "paper": loss_paper.detach(),
            "mask": loss_mask.detach(),
            "grad": loss_grad.detach(),
            "ssim": loss_ssim.detach(),
        }


CompositeLoss = MagicEraserLoss
