import sys
sys.dont_write_bytecode = True

import os
import tarfile
import config

try:
    from PIL import Image
except ImportError:
    Image = None

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
MOCK_STORAGE_DIR = os.path.join(BASE_DIR, "storage_mock", config.RESEARCH_MODE)


def get_asset_paths(asset_id, genus):
    """Возвращает пути к архиву .tar.zst и превью .webp в хранилище."""
    storage_genus_dir = os.path.join(MOCK_STORAGE_DIR, genus)
    tar_path = os.path.join(storage_genus_dir, f"{asset_id}.tar.zst")
    webp_path = os.path.join(storage_genus_dir, f"{asset_id}.webp")
    return storage_genus_dir, tar_path, webp_path


def _add_whitelist_to_tar(tar, local_model_dir):
    for root, _, files in os.walk(local_model_dir):
        for file in files:
            file_path = os.path.join(root, file)
            rel_path = os.path.relpath(file_path, local_model_dir)
            parts = rel_path.split(os.sep)

            is_valid_blend = file.lower().endswith(".blend")
            is_texture = "textures" in parts
            is_skeletal = "skeletal" in parts

            if is_valid_blend or is_texture or is_skeletal:
                tar.add(file_path, arcname=rel_path)


def _write_tar_zst(tar_path, local_model_dir):
    try:
        with tarfile.open(tar_path, "w:zst") as tar:
            _add_whitelist_to_tar(tar, local_model_dir)
    except tarfile.CompressionError:
        import zstandard as zstd # type: ignore
        cctx = zstd.ZstdCompressor(level=10)
        with open(tar_path, "wb") as fh:
            with cctx.stream_writer(fh) as compressor:
                with tarfile.open(fileobj=compressor, mode="w|") as tar:
                    _add_whitelist_to_tar(tar, local_model_dir)


def _read_tar_zst(tar_path, target_dir):
    try:
        with tarfile.open(tar_path, "r:zst") as tar:
            tar.extractall(target_dir)
    except tarfile.CompressionError:
        import zstandard as zstd # type: ignore
        dctx = zstd.ZstdDecompressor()
        with open(tar_path, "rb") as fh:
            with dctx.stream_reader(fh) as reader:
                with tarfile.open(fileobj=reader, mode="r|") as tar:
                    tar.extractall(target_dir)


def export_preview_webp(local_model_dir, webp_out_path):
    """Если в корне папки вида есть картинка превью — сохраняет её как легкий 640x640 WebP."""
    if not os.path.isdir(local_model_dir) or Image is None:
        return
    for f in os.listdir(local_model_dir):
        if f.lower().endswith((".webp", ".png", ".jpg", ".jpeg")):
            src = os.path.join(local_model_dir, f)
            try:
                with Image.open(src) as im:
                    if im.mode not in ("RGB", "RGBA"):
                        im = im.convert("RGB")
                    im.thumbnail((640, 640))
                    im.save(webp_out_path, format="WEBP", quality=85)
            except Exception as e:
                print(f"[WARNING] Preview export skipped: {e}")
            break


def push_asset(asset_id, genus, local_model_dir):
    """Пакует whitelist (*.blend, textures/*, skeletal/*) в .tar.zst и пушит в хранилище."""
    if not os.path.exists(local_model_dir):
        return False, f"Local model directory not found: {local_model_dir}"

    _, tar_path, webp_path = get_asset_paths(asset_id, genus)
    os.makedirs(os.path.dirname(tar_path), exist_ok=True)
    tmp_tar = f"{tar_path}.tmp"

    try:
        _write_tar_zst(tmp_tar, local_model_dir)
        size_kb = os.path.getsize(tmp_tar) / 1024
        os.replace(tmp_tar, tar_path)
    except Exception as e:
        if os.path.exists(tmp_tar):
            os.remove(tmp_tar)
        return False, f"Failed to pack .tar.zst: {e}"

    export_preview_webp(local_model_dir, webp_path)
    return True, f"Pushed {os.path.basename(tar_path)} ({size_kb:.0f} KB)"


def pull_asset(asset_id, genus, target_local_dir):
    """Скачивает и распаковывает .tar.zst в рабочую папку модели (или создает пустые подпапки)."""
    _, tar_path, _ = get_asset_paths(asset_id, genus)

    if not os.path.exists(tar_path):
        for sub in ("skeletal", "textures", "sources"):
            os.makedirs(os.path.join(target_local_dir, sub), exist_ok=True)
        return True, "Workspace folders created"

    try:
        os.makedirs(target_local_dir, exist_ok=True)
        for sub in ("skeletal", "textures", "sources"):
            os.makedirs(os.path.join(target_local_dir, sub), exist_ok=True)
        _read_tar_zst(tar_path, target_local_dir)
        return True, "Asset pulled and unpacked"
    except Exception as e:
        return False, f"Failed to unpack .tar.zst: {e}"