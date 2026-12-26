import os
import urllib.request
from PIL import Image, ImageDraw, ImageFont
import numpy as np


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(BASE_DIR, "assets", "fonts")


FONTS = [
    {
        "name": "NotoSansTC-Regular (印刷黑體)",
        "url": "https://github.com/notofonts/noto-cjk/raw/main/Sans/OTF/TraditionalChinese/NotoSansCJKtc-Regular.otf",
        "filename": os.path.join(FONT_DIR, "NotoSansTC-Regular.otf"),
        "role": "print",
    },
    {
        "name": "NotoSerifTC-Regular (印刷明體)",
        "url": "https://github.com/notofonts/noto-cjk/raw/main/Serif/OTF/TraditionalChinese/NotoSerifCJKtc-Regular.otf",
        "filename": os.path.join(FONT_DIR, "NotoSerifTC-Regular.otf"),
        "role": "print",
    },
    {
        "name": "ChenYuluoyan-Thin-Monospaced (辰宇落雁體 - 手寫)",
        "url": "https://github.com/Chenyu-otf/chenyuluoyan_thin/raw/main/ChenYuluoyan-Thin-Monospaced.ttf",
        "filename": os.path.join(FONT_DIR, "ChenYuluoyan-Thin-Monospaced.ttf"),
        "role": "handwriting",
    },
    {
        "name": "Iansui-Regular (芫荽體 - 硬筆手寫)",
        "url": "https://github.com/ButTaiwan/iansui/raw/main/fonts/ttf/Iansui-Regular.ttf",
        "filename": os.path.join(FONT_DIR, "Iansui-Regular.ttf"),
        "role": "handwriting",
    },
    {
        "name": "LXGWWenKaiTC-Regular (霞鶩文楷繁中 - 手寫楷體)",
        "url": "https://github.com/lxgw/lxgwwenkaitc/raw/main/fonts/TTF/LXGWWenKaiTC-Regular.ttf",
        "filename": os.path.join(FONT_DIR, "LXGWWenKaiTC-Regular.ttf"),
        "role": "handwriting",
    },
]


def verify_cjk_font(font_path: str) -> bool:
    """Verify font file is valid and renders Traditional Chinese glyphs (not tofu boxes)."""
    if not os.path.exists(font_path) or os.path.getsize(font_path) < 100_000:
        return False
    try:
        font = ImageFont.truetype(font_path, 36)
        img_zh = Image.new("L", (160, 64), 255)
        draw_zh = ImageDraw.Draw(img_zh)
        draw_zh.text((10, 10), "測驗題目", fill=0, font=font)
        arr_zh = np.array(img_zh)

        img_tofu = Image.new("L", (160, 64), 255)
        draw_tofu = ImageDraw.Draw(img_tofu)
        draw_tofu.text((10, 10), "\uffff\ufffe\ufffd\ufffc", fill=0, font=font)
        arr_tofu = np.array(img_tofu)

        ink_pixels = int((arr_zh < 200).sum())
        if ink_pixels < 80:
            return False
        if np.array_equal(arr_zh, arr_tofu):
            return False
        return True
    except Exception:
        return False


def download_file(url: str, save_path: str) -> None:
    print(f"Downloading {url} -> {save_path} ...")
    req = urllib.request.Request(url, headers={"User-Agent": "MagicEraser-AssetFetcher/2.0"})
    tmp_path = save_path + ".part"
    with urllib.request.urlopen(req, timeout=60) as resp, open(tmp_path, "wb") as out:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            out.write(chunk)
    os.replace(tmp_path, save_path)


def main(include_optional: bool = True) -> bool:
    os.makedirs(FONT_DIR, exist_ok=True)
    ok_hw = 0
    ok_print = 0

    for entry in FONTS:
        path = entry["filename"]
        if not include_optional and entry["filename"].endswith("LXGWWenKaiTC-Regular.ttf"):
            continue
        if verify_cjk_font(path):
            print(f"[OK] {entry['name']} already verified.")
        else:
            if os.path.exists(path):
                print(f"[WARN] Corrupted font removed: {path}")
                os.remove(path)
            try:
                download_file(entry["url"], path)
                if not verify_cjk_font(path):
                    raise ValueError("Downloaded file failed CJK glyph verification")
                print(f"[OK] Downloaded & verified {entry['name']}")
            except Exception as e:
                print(f"[FAIL] {entry['name']}: {e}")
                if os.path.exists(path):
                    os.remove(path)
                continue

        if entry["role"] == "handwriting":
            ok_hw += 1
        else:
            ok_print += 1

    print(f"\nFont summary: {ok_print} print fonts, {ok_hw} handwriting fonts verified.")
    if ok_hw == 0:
        raise RuntimeError("No valid handwriting fonts found! Cannot generate realistic training text.")
    return True


if __name__ == "__main__":
    main(include_optional=False)
