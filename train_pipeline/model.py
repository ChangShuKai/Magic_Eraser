from typing import Dict, Union

import torch
import torch.nn as nn
import torch.nn.functional as F


class DSResBlock(nn.Module):
    """Depthwise-separable inverted residual block with GroupNorm and Squeeze-Excitation."""

    def __init__(self, channels: int, expand_ratio: int = 2, se: bool = True):
        super().__init__()
        num_groups = min(8, channels)
        hidden = channels * expand_ratio

        self.dw = nn.Conv2d(channels, channels, kernel_size=3, padding=1, groups=channels, bias=False)
        self.norm1 = nn.GroupNorm(num_groups, channels)
        self.pw1 = nn.Conv2d(channels, hidden, kernel_size=1, bias=False)
        self.act = nn.SiLU(inplace=True)
        self.pw2 = nn.Conv2d(hidden, channels, kernel_size=1, bias=False)
        self.norm2 = nn.GroupNorm(num_groups, channels)

        self.se = None
        if se:
            mid = max(4, channels // 4)
            self.se = nn.Sequential(
                nn.AdaptiveAvgPool2d(1),
                nn.Conv2d(channels, mid, kernel_size=1),
                nn.SiLU(inplace=True),
                nn.Conv2d(mid, channels, kernel_size=1),
                nn.Sigmoid(),
            )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.act(self.norm1(self.dw(x)))
        h = self.norm2(self.pw2(self.act(self.pw1(h))))
        if self.se is not None:
            h = h * self.se(h)
        return x + h


class MagicEraserNet(nn.Module):
    """
    Magic Eraser 2.0 Dual-Head RGB Document Restoration & Handwriting Removal UNet.

    External input:  x [B, 3, H, W] RGB float in [0, 1] (H, W divisible by 16).
    Internal priors: Computes 4 zero-parameter physics color-opponent channels
                     (luma, chroma=max-min, R-G, B-0.5*(R+G)) -> 7 channels total.
    Outputs:
      - clean_paper = clamp(x * gain + bias, 0, 1)  [preserves 1x printed sharpness & whitens gray/shadow]
      - mask        = sigmoid(mask_logits)           [handwriting probability map]
      - inpaint     = sigmoid(inpaint_logits)        [reconstructed text/paper inside mask]
      - output      = mask * inpaint + (1 - mask) * clean_paper
    """

    VARIANTS = {
        "flash": {"base": 32, "depth_mult": 1},
        "pro": {"base": 48, "depth_mult": 2},
    }

    def __init__(self, variant: str = "flash"):
        super().__init__()
        if variant not in self.VARIANTS:
            raise ValueError(f"Unknown variant '{variant}'. Expected one of {list(self.VARIANTS.keys())}.")
        self.variant = variant
        cfg = self.VARIANTS[variant]
        base = cfg["base"]
        depth_mult = cfg["depth_mult"]

        c0 = base
        c1 = base
        c2 = ((int(base * 1.5) + 7) // 8) * 8
        c3 = base * 2
        c4 = base * 3

        # 1x full-resolution stem
        self.stem = nn.Sequential(
            nn.Conv2d(7, c0, kernel_size=3, padding=1, bias=False),
            nn.GroupNorm(8, c0),
            nn.SiLU(inplace=True),
            DSResBlock(c0),
        )

        # Multi-scale encoder (1/2 -> 1/4 -> 1/8 -> 1/16)
        self.down1 = nn.Conv2d(c0, c1, kernel_size=3, stride=2, padding=1, bias=False)
        self.enc1 = self._make_stage(c1, blocks=1 * depth_mult)

        self.down2 = nn.Conv2d(c1, c2, kernel_size=3, stride=2, padding=1, bias=False)
        self.enc2 = self._make_stage(c2, blocks=2)

        self.down3 = nn.Conv2d(c2, c3, kernel_size=3, stride=2, padding=1, bias=False)
        self.enc3 = self._make_stage(c3, blocks=2)

        self.down4 = nn.Conv2d(c3, c4, kernel_size=3, stride=2, padding=1, bias=False)
        self.bot = self._make_stage(c4, blocks=2 if depth_mult == 1 else 3)

        # Bilinear decoder with full skip hierarchy back to 1x stem
        self.up3 = nn.Upsample(scale_factor=2, mode="bilinear", align_corners=False)
        self.dec3 = self._make_dec(c4 + c3, c3, blocks=1 if depth_mult == 1 else 2)

        self.up2 = nn.Upsample(scale_factor=2, mode="bilinear", align_corners=False)
        self.dec2 = self._make_dec(c3 + c2, c2, blocks=1)

        self.up1 = nn.Upsample(scale_factor=2, mode="bilinear", align_corners=False)
        self.dec1 = self._make_dec(c2 + c1, c1, blocks=1)

        self.up0 = nn.Upsample(scale_factor=2, mode="bilinear", align_corners=False)
        self.dec0 = self._make_dec(c1 + c0, c0, blocks=1)

        # Head 1: Affine illumination/whitening head (gain, bias)
        self.paper_head = nn.Sequential(
            nn.Conv2d(c0, c0, kernel_size=3, padding=1),
            nn.SiLU(inplace=True),
            nn.Conv2d(c0, 6, kernel_size=1),
        )
        # Head 2: Handwriting segmentation mask head
        self.mask_head = nn.Sequential(
            nn.Conv2d(c0, max(16, c0 // 2), kernel_size=3, padding=1),
            nn.SiLU(inplace=True),
            nn.Conv2d(max(16, c0 // 2), 1, kernel_size=1),
        )
        # Head 3: Masked region restoration / inpaint head
        self.inpaint_head = nn.Sequential(
            nn.Conv2d(c0, c0, kernel_size=3, padding=1),
            nn.SiLU(inplace=True),
            nn.Conv2d(c0, 3, kernel_size=1),
        )

        self._init_heads()

    @staticmethod
    def _make_stage(channels: int, blocks: int) -> nn.Sequential:
        layers = [nn.GroupNorm(8, channels), nn.SiLU(inplace=True)]
        for _ in range(blocks):
            layers.append(DSResBlock(channels))
        return nn.Sequential(*layers)

    @staticmethod
    def _make_dec(in_ch: int, out_ch: int, blocks: int) -> nn.Sequential:
        layers = [
            nn.Conv2d(in_ch, out_ch, kernel_size=1, bias=False),
            nn.GroupNorm(8, out_ch),
            nn.SiLU(inplace=True),
        ]
        for _ in range(blocks):
            layers.append(DSResBlock(out_ch))
        return nn.Sequential(*layers)

    def _init_heads(self) -> None:
        # At step 0: gain ~= 1.0, bias ~= 0.0 -> clean_paper ~= x; mask ~= 0.047; inpaint ~= 0.88 (bright paper)
        nn.init.zeros_(self.paper_head[-1].weight)
        nn.init.zeros_(self.paper_head[-1].bias)
        nn.init.constant_(self.mask_head[-1].bias, -3.0)
        nn.init.constant_(self.inpaint_head[-1].bias, 2.0)

    def _extract_color_priors(self, x: torch.Tensor) -> torch.Tensor:
        r = x[:, 0:1]
        g = x[:, 1:2]
        b = x[:, 2:3]
        luma = 0.299 * r + 0.587 * g + 0.114 * b
        cmax = torch.maximum(torch.maximum(r, g), b)
        cmin = torch.minimum(torch.minimum(r, g), b)
        chroma = cmax - cmin
        rg_opp = r - g
        by_opp = b - 0.5 * (r + g)
        return torch.cat([x, luma, chroma, rg_opp, by_opp], dim=1)

    def forward(
        self, x: torch.Tensor, return_aux: bool = False
    ) -> Union[torch.Tensor, Dict[str, torch.Tensor]]:
        feat_in = self._extract_color_priors(x)

        s0 = self.stem(feat_in)
        e1 = self.enc1(self.down1(s0))
        e2 = self.enc2(self.down2(e1))
        e3 = self.enc3(self.down3(e2))
        b4 = self.bot(self.down4(e3))

        d3 = self.dec3(torch.cat([self.up3(b4), e3], dim=1))
        d2 = self.dec2(torch.cat([self.up2(d3), e2], dim=1))
        d1 = self.dec1(torch.cat([self.up1(d2), e1], dim=1))
        d0 = self.dec0(torch.cat([self.up0(d1), s0], dim=1))

        pb = self.paper_head(d0)
        # softplus(0) + 0.30685 ~= 1.0 identity initialization, up to strong shadow boost
        gain = F.softplus(pb[:, :3]) + 0.30685
        bias = torch.tanh(pb[:, 3:]) * 0.85
        clean_paper = torch.clamp(x * gain + bias, 0.0, 1.0)

        mask_logits = self.mask_head(d0)
        mask = torch.sigmoid(mask_logits)
        inpaint = torch.sigmoid(self.inpaint_head(d0))
        output = mask * inpaint + (1.0 - mask) * clean_paper

        if return_aux:
            return {
                "output": output,
                "mask": mask,
                "mask_logits": mask_logits,
                "clean_paper": clean_paper,
                "inpaint": inpaint,
            }
        return output


# Backward-compatible alias if external code imports MobileNetV3UNet
MobileNetV3UNet = MagicEraserNet


if __name__ == "__main__":
    for v in ("flash", "pro"):
        net = MagicEraserNet(variant=v)
        x = torch.randn(1, 3, 512, 512)
        aux = net(x, return_aux=True)
        n_params = sum(p.numel() for p in net.parameters()) / 1e6
        print(f"MagicEraserNet({v}): {n_params:.2f}M params, output={aux['output'].shape}, mask={aux['mask'].shape}")
