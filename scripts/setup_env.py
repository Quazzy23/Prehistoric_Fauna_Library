import sys
sys.dont_write_bytecode = True

import os
import subprocess
import internal_config

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(SCRIPTS_DIR)
LOCAL_PATH = os.path.join(SCRIPTS_DIR, "local_settings.py")
T_SETTINGS = os.path.join(BASE_DIR, "templates", "local_settings_template.txt")
T_WORKSPACE = os.path.join(BASE_DIR, "templates", "workspace_template.json")


def run_setup():
    print("=" * 60)
    print("  PREHISTORIC FAUNA LIBRARY — ENVIRONMENT SETUP")
    print("=" * 60)

    # 1. ИНИЦИАЛИЗАЦИЯ LOCAL_SETTINGS.PY (если файла еще нет)
    if not os.path.exists(LOCAL_PATH):
        if os.path.exists(T_SETTINGS):
            try:
                with open(T_SETTINGS, "r", encoding="utf-8") as f:
                    content = f.read()
                with open(LOCAL_PATH, "w", encoding="utf-8") as f:
                    f.write(content)
                print("[+] Created local_settings.py from template.")
            except Exception as e:
                print(f"[ERROR] Settings copy failed: {e}")
        else:
            print(f"[ERROR] Template not found: {T_SETTINGS}")

    # 2. ИНТЕРАКТИВНАЯ НАСТРОЙКА ПАПКИ MODELS (ДИСК E: ИЛИ ЛОКАЛЬНО)
    models_path = os.path.join(BASE_DIR, "models")

    if not os.path.exists(models_path):
        print("\n[3D MODELS STORAGE SETUP]")
        print("Where should heavy 3D models be stored?")
        print("  - Enter full path to external drive (e.g. E:\\3D Objects\\Prehistoric_Fauna_Models)")
        print("  - Or press ENTER to store models directly inside the project folder")
        
        user_input = input("\nPath > ").strip().strip('"').strip("'")

        if user_input:
            ext_models = os.path.abspath(user_input)
            os.makedirs(ext_models, exist_ok=True)
            try:
                subprocess.run(f'cmd /c mklink /J "{models_path}" "{ext_models}"', shell=True, check=True)
                print(f"[+] Directory Junction created: models -> {ext_models}")
            except Exception as e:
                print(f"[ERROR] Failed to create Directory Junction: {e}")
                print("[!] Creating regular local folder instead...")
                os.makedirs(models_path, exist_ok=True)
        else:
            os.makedirs(models_path, exist_ok=True)
            print("[+] Created regular local models/ directory in project root.")
    else:
        print("[i] models directory / junction already exists.")

    # 3. ГЕНЕРАЦИЯ ФАЙЛА WORKSPACE
    workspace_path = os.path.join(BASE_DIR, "PFL_Project.code-workspace")
    os.makedirs(internal_config.LOGS_DIR, exist_ok=True)
    clean_logs_path = os.path.abspath(internal_config.LOGS_DIR).replace('\\', '/')

    if os.path.exists(T_WORKSPACE):
        try:
            with open(T_WORKSPACE, "r", encoding="utf-8") as f:
                ws_template = f.read()

            ws_content = ws_template.replace("{logs_path}", clean_logs_path)

            with open(workspace_path, "w", encoding="utf-8") as f:
                f.write(ws_content)
            print(f"[+] VS Code Workspace updated successfully.")
            print(f"    Logs path: {clean_logs_path}")
        except Exception as e:
            print(f"[ERROR] Workspace generation failed: {e}")

    print("\n" + "=" * 60)
    print("  SETUP COMPLETED SUCCESSFULLY!")
    print("=" * 60 + "\n")


if __name__ == "__main__":
    run_setup()