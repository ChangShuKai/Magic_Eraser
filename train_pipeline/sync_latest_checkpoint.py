import glob
import os
import subprocess


def sync_checkpoint():
    """
    確認並將 train_pipeline/checkpoints/ 裡最新的 Magic Eraser 2.0 權重 (best_*.pth / latest_*.pth)
    加入 Git 追蹤，同時安全清理任何遺留的舊版 model_epoch_*.pth 中間檔（保留最佳與最新）。
    """
    base_dir = os.path.dirname(os.path.abspath(__file__))
    ckpt_dir = os.path.join(base_dir, "checkpoints")

    if not os.path.exists(ckpt_dir):
        print("[sync_checkpoint] checkpoints 目錄不存在。")
        return

    v2_files = []
    for pattern in ("best_*.pth", "latest_*.pth"):
        v2_files.extend(sorted(glob.glob(os.path.join(ckpt_dir, pattern))))

    legacy_files = sorted(glob.glob(os.path.join(ckpt_dir, "model_epoch_*.pth")))
    if v2_files and legacy_files:
        for lf in legacy_files:
            try:
                os.remove(lf)
                print(f"[sync_checkpoint] 已清理舊版遺留權重: {os.path.basename(lf)}")
            except Exception as e:
                print(f"[sync_checkpoint] 清理失敗 {lf}: {e}")

    repo_root = os.path.dirname(base_dir)
    to_track = v2_files if v2_files else legacy_files
    if not to_track:
        print("[sync_checkpoint] 無可同步的權重檔。")
        return

    try:
        for p in to_track:
            rel_p = os.path.relpath(p, repo_root).replace("\\", "/")
            subprocess.run(["git", "add", rel_p], cwd=repo_root, check=True)
            print(f"[sync_checkpoint] 已同步追蹤: {rel_p}")
    except Exception as e:
        print(f"[sync_checkpoint] Git 同步提示: {e}")


if __name__ == "__main__":
    sync_checkpoint()
