import sys
sys.dont_write_bytecode = True

import os
import tarfile
import shutil
import config

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

# ПОКА ИСПОЛЬЗУЕМ ЛОКАЛЬНЫЙ МАКЕТ (Имитация удаленного хранилища)
# Позже здесь будет подключение к Hugging Face API
MOCK_STORAGE_DIR = os.path.join(BASE_DIR, "storage_mock", config.RESEARCH_MODE)


def get_asset_paths(asset_id, genus):
    """Возвращает пути к архиву и превью в хранилище."""
    storage_genus_dir = os.path.join(MOCK_STORAGE_DIR, genus)
    tar_path = os.path.join(storage_genus_dir, f"{asset_id}.tar.xz")
    webp_path = os.path.join(storage_genus_dir, f"{asset_id}.webp")
    return storage_genus_dir, tar_path, webp_path


def push_asset(asset_id, genus, local_model_dir):
    """
    Пакует whitelist папки модели в .tar.xz и отправляет в хранилище (макет или HF).
    Whitelist: *.blend (без бэкапов .blend1..5), textures/*, skeletal/*
    """
    _, tar_path, webp_path = get_asset_paths(asset_id, genus)
    os.makedirs(os.path.dirname(tar_path), exist_ok=True)

    # 1. Упаковка папки в .tar.xz (алгоритм LZMA2, встроен в Python)
    try:
        with tarfile.open(tar_path, "w:xz") as tar:
            for root, dirs, files in os.walk(local_model_dir):
                for file in files:
                    file_path = os.path.join(root, file)
                    rel_path = os.path.relpath(file_path, local_model_dir)
                    
                    # Проверяем whitelist
                    ext = os.path.splitext(file)[1].lower()
                    # Исключаем бэкапы Blender (.blend1, .blend2 и т.д.)
                    is_valid_blend = ext.startswith('.blend') and not ext[6:].isdigit()
                    is_texture = 'textures' in rel_path.split(os.sep)
                    is_skeletal = 'skeletal' in rel_path.split(os.sep)

                    if is_valid_blend or is_texture or is_skeletal:
                        tar.add(file_path, arcname=rel_path)
        print(f"[+] Asset packed and pushed to storage: {os.path.basename(tar_path)}")
    except Exception as e:
        print(f"[ERROR] Failed to pack asset: {e}")
        return False

    # 2. Поиск и сохранение превью (.webp или конвертация из jpg/png, если есть)
    # Ищем любое превью в папке вида
    for f in os.listdir(local_model_dir):
        if f.lower().endswith(('.webp', '.png', '.jpg', '.jpeg')):
            src_img = os.path.join(local_model_dir, f)
            shutil.copy(src_img, webp_path)
            break

    return True


def pull_asset(asset_id, genus, target_local_dir):
    """
    Скачивает (копирует из макета) архив .tar.xz и распаковывает в рабочую папку модели.
    """
    _, tar_path, _ = get_asset_paths(asset_id, genus)

    if not os.path.exists(tar_path):
        # Если в хранилище еще ничего нет (новый вид) — просто создаем пустые папки
        for sub in ["skeletal", "textures", "sources"]:
            os.makedirs(os.path.join(target_local_dir, sub), exist_ok=True)
        return True

    try:
        os.makedirs(target_local_dir, exist_ok=True)
        with tarfile.open(tar_path, "r:xz") as tar:
            tar.extractall(target_local_dir)
        print(f"[+] Asset pulled and unpacked from storage.")
        return True
    except Exception as e:
        print(f"[ERROR] Failed to pull/unpack asset: {e}")
        return False