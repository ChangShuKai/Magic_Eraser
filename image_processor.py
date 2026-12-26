import cv2
import numpy as np

def order_points(pts):
    rect = np.zeros((4, 2), dtype="float32")
    s = pts.sum(axis=1)
    rect[0] = pts[np.argmin(s)]
    rect[2] = pts[np.argmax(s)]
    diff = np.diff(pts, axis=1)
    rect[1] = pts[np.argmin(diff)]
    rect[3] = pts[np.argmax(diff)]
    return rect

def perspective_correction(image):
    """
    安全自動歪斜與透視修正：
    僅在偵測到真實「紙張置於桌面」高對比四邊形時進行透視拉正（不誤裁題目表格），
    否則對微傾斜文字行進行 ±12° 自動旋轉拉正。
    """
    if image is None:
        return None
    try:
        from doc_preprocessor import smart_perspective_deskew
        warped, _ = smart_perspective_deskew(image, enable_perspective=True, enable_deskew=True)
        return warped
    except Exception:
        return image

def process_image(image, color_type='red', tolerance=50, fill_method='white'):
    """
    去除圖片中指定顏色的手寫筆記
    :param image: OpenCV BGR image (numpy array)
    :param color_type: 'red', 'blue', 或 'both'
    :param tolerance: 容差值 (0-100)，影響遮罩膨脹程度和範圍
    :param fill_method: 'white' (直接填白) 或 'inpaint' (周圍修補)
    :return: 處理後的 OpenCV BGR image
    """
    if image is None:
        return None

    # 轉換為 HSV 色彩空間
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    
    # 為了能徹底清除淡色筆跡與邊緣暈染，將飽和度與明度閾值進一步降低
    s_lower = 15
    v_lower = 15
    
    # 紅色與粉紅色的 HSV 範圍 (OpenCV的 H 範圍是 0-179)
    lower_red1 = np.array([0, s_lower, v_lower])
    upper_red1 = np.array([20, 255, 255])
    mask_red1 = cv2.inRange(hsv, lower_red1, upper_red1)

    lower_red2 = np.array([140, s_lower, v_lower])
    upper_red2 = np.array([180, 255, 255])
    mask_red2 = cv2.inRange(hsv, lower_red2, upper_red2)
    
    mask_red = mask_red1 + mask_red2

    # 藍色與淺藍色的 HSV 範圍
    lower_blue = np.array([80, s_lower, v_lower])
    upper_blue = np.array([140, 255, 255])
    mask_blue = cv2.inRange(hsv, lower_blue, upper_blue)

    if color_type == 'red':
        mask = mask_red
    elif color_type == 'blue':
        mask = mask_blue
    elif color_type == 'both':
        # "除了黑色都去除"：擷取所有色相 (Hue 0~179)
        # 只要飽和度(S)與明度(V)高於閾值，即視為彩色筆跡
        lower_all = np.array([0, s_lower, v_lower])
        upper_all = np.array([179, 255, 255])
        mask = cv2.inRange(hsv, lower_all, upper_all)
    else:
        return image.copy()

    # 建立保護遮罩：保護黑色/深灰色印刷字，避免掃描邊緣色差被當成筆跡
    # 黑字核心特徵：飽和度低 (S < 50) 且 明度非常低 (V < 150)
    # 我們只保護「真正的黑字核心」，這樣就不會誤保護到紅/藍筆跡的淡淡邊緣 (V通常>150)
    _, s, v = cv2.split(hsv)
    protect_core = cv2.bitwise_and(
        cv2.compare(s, 50, cv2.CMP_LT),
        cv2.compare(v, 150, cv2.CMP_LT)
    )
    # 將保護遮罩稍微膨脹 (3x3)，確保黑字邊緣被保護，但不過度影響附近筆跡
    protect_kernel = np.ones((3, 3), np.uint8)
    protect_mask = cv2.dilate(protect_core, protect_kernel, iterations=1)

    # 使用形態學操作 (膨脹) 來確保筆跡淡淡的邊緣也被完全包含在要刪除的遮罩內
    kernel_size = 5
    kernel = np.ones((kernel_size, kernel_size), np.uint8)
    mask = cv2.dilate(mask, kernel, iterations=2)
    
    # 從要去除的遮罩中，排除受保護的黑字區域
    mask = cv2.bitwise_and(mask, cv2.bitwise_not(protect_mask))

    result = image.copy()

    if fill_method == 'white':
        # 直接將遮罩區域塗白
        result[mask > 0] = (255, 255, 255)
    else:
        # 使用 inpainting 修補
        # 為避免大圖導致 cv2.inpaint 運算過久 (引發 Timeout/OOM)，先縮小再修補
        h, w = result.shape[:2]
        max_inpaint_dim = 800
        scale = max_inpaint_dim / max(h, w)
        if scale < 1.0:
            small_res = cv2.resize(result, (0, 0), fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            small_mask = cv2.resize(mask, (0, 0), fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
            small_inp = cv2.inpaint(small_res, small_mask, 3, cv2.INPAINT_TELEA)
            inp = cv2.resize(small_inp, (w, h), interpolation=cv2.INTER_CUBIC)
            # 僅取代遮罩區域
            result[mask > 0] = inp[mask > 0]
        else:
            inpaint_radius = 3
            result = cv2.inpaint(result, mask, inpaint_radius, cv2.INPAINT_TELEA)

    return result


def whiten_background(image):
    """
    多尺度照度平衡與背景白化（支援灰底考卷、手機拍照陰影與黃/藍燈色偏還原，同時保護大面積深色圖表）。
    """
    if image is None:
        return None
    try:
        from doc_preprocessor import normalize_illumination_and_whiten, polish_white_background
        norm = normalize_illumination_and_whiten(image, target_bg=252.0, strength=0.95)
        return polish_white_background(norm, white_floor=234.0, sat_thresh=26.0)
    except Exception:
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        h_orig, w_orig = gray.shape
        scale = min(1.0, 320.0 / max(h_orig, w_orig))
        gray_small = cv2.resize(gray, (max(16, int(w_orig * scale)), max(16, int(h_orig * scale))))
        k = max(15, (min(gray_small.shape) // 11) | 1)
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
        bg_gray_small = cv2.morphologyEx(gray_small, cv2.MORPH_CLOSE, kernel)
        bg_gray = cv2.resize(bg_gray_small, (w_orig, h_orig))
        bg_gray = np.maximum(bg_gray, 40)
        bg_3ch = cv2.merge([bg_gray, bg_gray, bg_gray])
        return cv2.divide(image, bg_3ch, scale=252)

def enhance_text(image):
    """
    可選：增強黑白對比，讓考卷看起來更乾淨
    """
    if image is None:
        return None
    # 轉灰階
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    # 自適應二值化 (可讓背景變白，文字變黑)
    # 這邊僅為示範，實際應用可能會讓圖片太像純掃描檔
    # 如果使用者只是要去除手寫，不一定要套用這個
    enhanced = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, 
                                     cv2.THRESH_BINARY, 21, 10)
    # 轉回 BGR 以便統一介面顯示
    enhanced_bgr = cv2.cvtColor(enhanced, cv2.COLOR_GRAY2BGR)
    return enhanced_bgr
