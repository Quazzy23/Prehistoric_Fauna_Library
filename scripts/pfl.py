import sys
sys.dont_write_bytecode = True

import os
import json
import zlib
import struct
import shutil
import tempfile
import tkinter as tk
import customtkinter as ctk
from tkinter import messagebox, ttk, filedialog

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import internal_config
import local_settings
from production import storage_transport, asset_validator

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MODELS_ROOT = os.path.join(BASE_DIR, "models", internal_config.ACTIVE_MODE)
CATALOG_PATH = os.path.join(BASE_DIR, internal_config.MASTER_CATALOG)

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")


def make_circle_icon(hex_color, size=14):
    """Генерирует четкий цветной PNG-кружочек с прозрачным фоном без сторонних библиотек."""
    hex_color = hex_color.lstrip('#')
    r, g, b = int(hex_color[0:2], 16), int(hex_color[2:4], 16), int(hex_color[4:6], 16)
    cx = cy = (size - 1) / 2.0
    radius = size / 2.0 - 1.5

    raw_rows = bytearray()
    for y in range(size):
        raw_rows.append(0)
        for x in range(size):
            dist = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
            if dist <= radius - 0.5:
                alpha = 255
            elif dist >= radius + 0.5:
                alpha = 0
            else:
                alpha = int(max(0.0, min(1.0, radius + 0.5 - dist)) * 255)
            raw_rows.extend((r, g, b, alpha))

    def chunk(tag, data):
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), 9)
    png_bytes = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    return tk.PhotoImage(data=png_bytes)


class InputDialog(ctk.CTkToplevel):
    """Модальное окно ввода параметров"""
    def __init__(self, parent, title, label1, label2, init1="", init2=""):
        super().__init__(parent)
        self.title(title)
        self.geometry("420x260")
        self.resizable(False, False)
        self.grab_set()

        self.result = None
        self.configure(fg_color="#2b2b2b")

        self.update_idletasks()
        x = parent.winfo_x() + (parent.winfo_width() // 2) - (420 // 2)
        y = parent.winfo_y() + (parent.winfo_height() // 2) - (260 // 2)
        self.geometry(f"+{x}+{y}")

        ctk.CTkLabel(self, text=label1, font=("Segoe UI", 12, "bold"), text_color="#d4d4d4").pack(anchor="w", padx=20, pady=(20, 4))
        self.entry1 = ctk.CTkEntry(self, height=38, font=("Segoe UI", 12))
        self.entry1.pack(fill="x", padx=20, pady=(0, 10))
        if init1:
            self.entry1.insert(0, init1)

        ctk.CTkLabel(self, text=label2, font=("Segoe UI", 12, "bold"), text_color="#d4d4d4").pack(anchor="w", padx=20, pady=(0, 4))
        self.entry2 = ctk.CTkEntry(self, height=38, font=("Segoe UI", 12))
        self.entry2.pack(fill="x", padx=20, pady=(0, 15))
        if init2:
            self.entry2.insert(0, init2)

        btn = ctk.CTkButton(self, text="Confirm", fg_color="#1f6feb", hover_color="#388bfd", command=self.on_ok, height=40, font=("Segoe UI", 12, "bold"))
        btn.pack(fill="x", padx=20, pady=(0, 15))

    def on_ok(self):
        self.result = (self.entry1.get(), self.entry2.get())
        self.destroy()


class SkeletalSubmitDialog(ctk.CTkToplevel):
    """Модальное окно сдачи этапа skeletal: картинка + Base/Scale Specimen"""
    def __init__(self, parent, init_img="", init_base="", init_scale=""):
        super().__init__(parent)
        self.title("Submit Skeletal")
        self.geometry("480x350")
        self.resizable(False, False)
        self.grab_set()

        self.result = None
        self.image_path = init_img
        self.configure(fg_color="#2b2b2b")

        self.update_idletasks()
        x = parent.winfo_x() + (parent.winfo_width() // 2) - (480 // 2)
        y = parent.winfo_y() + (parent.winfo_height() // 2) - (350 // 2)
        self.geometry(f"+{x}+{y}")

        ctk.CTkLabel(self, text="Skeletal Reconstruction Image (.png / .jpg / .webp):", font=("Segoe UI", 12, "bold"), text_color="#d4d4d4").pack(anchor="w", padx=20, pady=(18, 4))

        file_row = ctk.CTkFrame(self, fg_color="transparent")
        file_row.pack(fill="x", padx=20, pady=(0, 12))
        file_row.grid_columnconfigure(0, weight=1)

        self.file_label = ctk.CTkEntry(file_row, height=36, font=("Segoe UI", 11))
        self.file_label.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        if init_img:
            self.file_label.insert(0, os.path.basename(init_img))
        self.file_label.configure(state="readonly")

        browse_btn = ctk.CTkButton(file_row, text="Browse...", width=95, height=36, fg_color="#3c3f41", hover_color="#505355", command=self.browse_file, font=("Segoe UI", 12, "bold"))
        browse_btn.grid(row=0, column=1)

        ctk.CTkLabel(self, text="Base Specimen (Anatomy source):", font=("Segoe UI", 12, "bold"), text_color="#d4d4d4").pack(anchor="w", padx=20, pady=(0, 4))
        self.entry_base = ctk.CTkEntry(self, height=38, font=("Segoe UI", 12))
        self.entry_base.pack(fill="x", padx=20, pady=(0, 10))
        if init_base:
            self.entry_base.insert(0, init_base)

        ctk.CTkLabel(self, text="Scale Specimen [Leave empty if same]:", font=("Segoe UI", 12, "bold"), text_color="#d4d4d4").pack(anchor="w", padx=20, pady=(0, 4))
        self.entry_scale = ctk.CTkEntry(self, height=38, font=("Segoe UI", 12))
        self.entry_scale.pack(fill="x", padx=20, pady=(0, 15))
        if init_scale:
            self.entry_scale.insert(0, init_scale)

        btn = ctk.CTkButton(self, text="Confirm & Validate", fg_color="#1f6feb", hover_color="#388bfd", command=self.on_ok, height=40, font=("Segoe UI", 12, "bold"))
        btn.pack(fill="x", padx=20, pady=(0, 15))

    def browse_file(self):
        path = filedialog.askopenfilename(
            parent=self,
            title="Select Skeletal Image",
            filetypes=[("Image files", "*.png *.jpg *.jpeg *.webp")]
        )
        if path:
            self.image_path = path
            self.file_label.configure(state="normal")
            self.file_label.delete(0, tk.END)
            self.file_label.insert(0, os.path.basename(path))
            self.file_label.configure(state="readonly")

    def on_ok(self):
        if not self.image_path or not os.path.isfile(self.image_path):
            messagebox.showwarning("Warning", "Please select an image file.", parent=self)
            return
        
        base_val = self.entry_base.get().strip()
        if not base_val:
            messagebox.showwarning("Warning", "Base Specimen (Anatomy source) cannot be empty!", parent=self)
            return

        scale_val = self.entry_scale.get().strip()
        if not scale_val:
            if messagebox.askyesno(
                "Auto-fill Notice",
                "Scale Specimen is empty.\nWould you like to automatically copy it from Base Specimen?",
                parent=self
            ):
                self.entry_scale.delete(0, tk.END)
                self.entry_scale.insert(0, base_val)
                return  # Оставляем окно открытым, чтобы пользователь увидел заполненное поле
            else:
                return  # Оставляем окно открытым для ручного ввода

        self.result = (self.image_path, base_val, scale_val)
        self.destroy()

class MeshValidationDialog(ctk.CTkToplevel):
    """Окно предполетной проверки меша (Pre-flight Validation)"""
    def __init__(self, parent, local_dir, asset_id, species_name):
        super().__init__(parent)
        self.parent = parent
        self.local_dir = local_dir
        self.asset_id = asset_id
        self.species_name = species_name

        self.title(f"Mesh Pre-flight Validation — {species_name}")
        self.geometry("750x640")
        self.resizable(False, False)
        self.grab_set()

        self.confirmed = False
        self.metrics = {"length": None, "mass": None, "volume": None}

        self.configure(fg_color="#232323")
        self.update_idletasks()
        x = parent.winfo_x() + (parent.winfo_width() // 2) - (750 // 2)
        y = parent.winfo_y() + (parent.winfo_height() // 2) - (640 // 2)
        self.geometry(f"+{x}+{y}")

        # Заголовок
        header_frame = ctk.CTkFrame(self, fg_color="transparent")
        header_frame.pack(fill="x", padx=20, pady=(15, 8))
        ctk.CTkLabel(header_frame, text=f"Mesh Checklist: {species_name}", font=("Segoe UI", 16, "bold"), text_color="#569cd6").pack(side="left")

        # Прокручиваемый контейнер чек-листа
        self.scroll_frame = ctk.CTkScrollableFrame(self, fg_color="#1a1a1a", corner_radius=8, height=450)
        self.scroll_frame.pack(fill="both", expand=True, padx=20, pady=5)

        # Нижняя панель действий
        bottom_frame = ctk.CTkFrame(self, fg_color="transparent")
        bottom_frame.pack(fill="x", padx=20, pady=15)

        self.btn_fix_all = ctk.CTkButton(
            bottom_frame, text="Fix All Warnings", fg_color="#3c3f41", hover_color="#505355",
            font=("Segoe UI", 12, "bold"), height=40, command=self.do_fix_all
        )
        self.btn_fix_all.pack(side="left")

        self.btn_submit = ctk.CTkButton(
            bottom_frame, text="Confirm & Submit Work", fg_color="#2ea043", hover_color="#238636",
            font=("Segoe UI", 12, "bold"), height=40, command=self.on_submit
        )
        self.btn_submit.pack(side="right")

        self.run_validation()

    def run_validation(self):
        # Очищаем старые строчки
        for widget in self.scroll_frame.winfo_children():
            widget.destroy()

        # Запуск инспекции
        self.report = asset_validator.inspect_mesh(self.local_dir, self.asset_id)
        self.metrics = self.report.get("metrics", {"length": None, "mass": None, "volume": None})
        has_blockers = self.report.get("has_blockers", False)
        items = self.report.get("items", [])
        has_fixable = any(it.get("can_fix", False) for it in items)

        icons = {"ok": "✅", "warning": "⚠️", "error": "❌"}

        for item in items:
            st = item["status"]
            icon = icons.get(st, "🔘")

            row_frame = ctk.CTkFrame(self.scroll_frame, fg_color="#252525", corner_radius=6, height=38)
            row_frame.pack(fill="x", pady=2, padx=4)
            row_frame.pack_propagate(False)

            # Левый край: иконка + имя + двоеточие + вердикт
            text_str = f"{icon}  {item['name']}: {item['verdict']}"
            lbl = ctk.CTkLabel(row_frame, text=text_str, font=("Consolas", 11), text_color="#f1f1f1" if st == "ok" else ("#f1c40f" if st == "warning" else "#e74c3c"), anchor="w")
            lbl.pack(side="left", padx=10)

            # Правый край: кнопка Fix (если доступно)
            if item.get("can_fix", False):
                act = item["action"]
                fix_btn = ctk.CTkButton(
                    row_frame, text="Fix", width=65, height=26,
                    fg_color="#1f6feb", hover_color="#388bfd", font=("Segoe UI", 11, "bold"),
                    command=lambda a=act: self.do_fix(a)
                )
                fix_btn.pack(side="right", padx=8)

        # Если есть хоть один блокирующий крестик — отправка заблокирована
        if has_blockers:
            self.btn_submit.configure(state="disabled", fg_color="#454545")
        else:
            self.btn_submit.configure(state="normal", fg_color="#2ea043")

        if has_fixable:
            self.btn_fix_all.configure(state="normal", fg_color="#3c3f41", hover_color="#505355")
        else:
            self.btn_fix_all.configure(state="disabled", fg_color="#454545")

    def do_fix(self, action_name):
        ok, msg = asset_validator.fix_mesh_issue(self.local_dir, self.asset_id, action_name)
        if not ok:
            messagebox.showerror("Fix Error", msg, parent=self)
        self.run_validation()

    def do_fix_all(self):
        ok, msg = asset_validator.fix_mesh_issue(self.local_dir, self.asset_id, "fix_all")
        if not ok:
            messagebox.showerror("Fix Error", msg, parent=self)
        self.run_validation()

    def on_submit(self):
        ok, msg = asset_validator.fix_mesh_issue(self.local_dir, self.asset_id, "standardize")
        if not ok:
            messagebox.showerror("Standardization Error", msg, parent=self)
            return
        self.confirmed = True
        self.destroy()

class TextureValidationDialog(ctk.CTkToplevel):
    """Окно предполетной проверки текстур и грума (stage: texture)"""
    def __init__(self, parent, local_dir, asset_id, species_name):
        super().__init__(parent)
        self.parent = parent
        self.local_dir = local_dir
        self.asset_id = asset_id
        self.species_name = species_name

        self.title(f"Texture Pre-flight Validation — {species_name}")
        self.geometry("760x640")
        self.resizable(False, False)
        self.grab_set()

        self.confirmed = False

        self.configure(fg_color="#232323")
        self.update_idletasks()
        x = parent.winfo_x() + (parent.winfo_width() // 2) - (760 // 2)
        y = parent.winfo_y() + (parent.winfo_height() // 2) - (640 // 2)
        self.geometry(f"+{x}+{y}")

        header_frame = ctk.CTkFrame(self, fg_color="transparent")
        header_frame.pack(fill="x", padx=20, pady=(15, 8))
        ctk.CTkLabel(header_frame, text=f"Texture Checklist: {species_name}", font=("Segoe UI", 16, "bold"), text_color="#569cd6").pack(side="left")

        self.scroll_frame = ctk.CTkScrollableFrame(self, fg_color="#1a1a1a", corner_radius=8, height=450)
        self.scroll_frame.pack(fill="both", expand=True, padx=20, pady=5)

        bottom_frame = ctk.CTkFrame(self, fg_color="transparent")
        bottom_frame.pack(fill="x", padx=20, pady=15)

        self.btn_fix_all = ctk.CTkButton(
            bottom_frame, text="Fix All Warnings", fg_color="#3c3f41", hover_color="#505355",
            font=("Segoe UI", 12, "bold"), height=40, command=self.do_fix_all
        )
        self.btn_fix_all.pack(side="left")

        self.btn_submit = ctk.CTkButton(
            bottom_frame, text="Confirm & Submit Work", fg_color="#2ea043", hover_color="#238636",
            font=("Segoe UI", 12, "bold"), height=40, command=self.on_submit
        )
        self.btn_submit.pack(side="right")

        self.run_validation()

    def run_validation(self):
        for widget in self.scroll_frame.winfo_children():
            widget.destroy()

        self.report = asset_validator.inspect_texture(self.local_dir, self.asset_id)
        has_blockers = self.report.get("has_blockers", False)
        icons = {"ok": "✅", "warning": "⚠️", "error": "❌"}

        for item in self.report.get("items", []):
            st = item["status"]
            icon = icons.get(st, "🔘")

            row_frame = ctk.CTkFrame(self.scroll_frame, fg_color="#252525", corner_radius=6, height=38)
            row_frame.pack(fill="x", pady=2, padx=4)
            row_frame.pack_propagate(False)

            text_str = f"{icon}  {item['name']}: {item['verdict']}"
            lbl = ctk.CTkLabel(
                row_frame, text=text_str, font=("Consolas", 11),
                text_color="#f1f1f1" if st == "ok" else ("#f1c40f" if st == "warning" else "#e74c3c"),
                anchor="w"
            )
            lbl.pack(side="left", padx=10)

            if item.get("can_fix", False):
                act = item["action"]
                b_text = item.get("btn_text", "Fix")
                b_color = "#9e6a03" if b_text == "Assign" else "#1f6feb"
                b_hover = "#bb8009" if b_text == "Assign" else "#388bfd"
                fix_btn = ctk.CTkButton(
                    row_frame, text=b_text, width=72, height=26,
                    fg_color=b_color, hover_color=b_hover, font=("Segoe UI", 11, "bold"),
                    command=lambda a=act: self.do_fix(a)
                )
                fix_btn.pack(side="right", padx=8)

        if has_blockers:
            self.btn_submit.configure(state="disabled", fg_color="#454545")
        else:
            self.btn_submit.configure(state="normal", fg_color="#2ea043")

    def do_fix(self, action_name):
        ok, msg = asset_validator.fix_texture_issue(self.local_dir, self.asset_id, action_name)
        if not ok:
            messagebox.showerror("Fix Error", msg, parent=self)
        self.run_validation()

    def do_fix_all(self):
        # Важно: fix_all НЕ запускает assign_groom
        ok, msg = asset_validator.fix_texture_issue(self.local_dir, self.asset_id, "fix_all")
        if not ok:
            messagebox.showerror("Fix Error", msg, parent=self)
        self.run_validation()

    def on_submit(self):
        ok, msg = asset_validator.standardize_texture(self.local_dir, self.asset_id)
        if not ok:
            messagebox.showerror("Standardization Error", msg, parent=self)
            return
        self.confirmed = True
        self.destroy()

class PFLApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title(f"PFL Asset Manager (DAM) — User: {local_settings.USER_NAME}")
        self.geometry("1200x750")
        self.minsize(1000, 650)

        self.catalog = self.load_catalog()
        self.selected_item = None
        has_mine = any(
            not item.get("is_archived", False)
            and str(item.get("claimed_by", "")).lower() == local_settings.USER_NAME.lower()
            for item in self.catalog
        )
        self.current_filter = "mine" if has_mine else "free"
        self.current_stage = "all stages"
        self._search_after_id = None

        # Иконки статусов (держим ссылки в self, чтобы не удалились сборщиком мусора)
        self.dot_images = {
            "free": make_circle_icon("#2ecc71"),
            "busy": make_circle_icon("#f1c40f"),
            "review": make_circle_icon("#3498db"),
            "finished": make_circle_icon("#95a5a6"),
        }

        self.configure_dark_theme()
        self.create_layout()
        self.refresh_list()
        self.log(f"Connected as @{local_settings.USER_NAME}. Loaded {len(self.catalog)} species.")

    def configure_dark_theme(self):
        self.style = ttk.Style()
        self.style.theme_use("clam")

        # Убираем белую рамку вокруг Treeview полностью
        self.style.layout("Treeview", [('Treeview.treearea', {'sticky': 'nswe'})])

        self.style.configure(
            "Treeview",
            background="#232323",
            foreground="#e6e6e6",
            fieldbackground="#232323",
            borderwidth=0,
            relief="flat",
            rowheight=32,
            font=("Segoe UI", 11),
        )
        self.style.configure(
            "Treeview.Heading",
            background="#2d2d30",
            foreground="#cccccc",
            borderwidth=0,
            relief="flat",
            padding=(8, 6),
            font=("Segoe UI", 11, "bold"),
        )
        self.style.map(
            "Treeview.Heading",
            background=[('active', '#38383c')],
        )
        self.style.map(
            "Treeview",
            background=[('selected', '#1f6feb')],
            foreground=[('selected', '#ffffff')],
        )

    def load_catalog(self):
        if not os.path.exists(CATALOG_PATH):
            return []
        try:
            with open(CATALOG_PATH, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            messagebox.showerror("Error", f"Failed to load catalog: {e}")
            return []

    def save_catalog(self):
        try:
            internal_config.write_catalog(CATALOG_PATH, self.catalog)
            return True
        except Exception as e:
            messagebox.showerror("Error", f"Failed to save catalog: {e}")
            return False

    def create_layout(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)  # Верхняя зона забирает всё пространство
        self.grid_rowconfigure(1, weight=0)  # Нижний лог компактный

        # --- ЛЕВАЯ ПАНЕЛЬ (СПИСОК И ПОИСК) ---
        left_frame = ctk.CTkFrame(self, corner_radius=10)
        left_frame.grid(row=0, column=0, sticky="nsew", padx=12, pady=(12, 8))
        left_frame.grid_rowconfigure(2, weight=1)
        left_frame.grid_columnconfigure(0, weight=1)

        self.filter_seg = ctk.CTkSegmentedButton(
            left_frame,
            values=["Mine", "Free", "Busy", "Review", "Finished", "All"],
            command=self.on_filter_change,
            font=("Segoe UI", 12, "bold"),
            height=36
        )
        self.filter_seg.grid(row=0, column=0, sticky="ew", padx=12, pady=12)
        self.filter_seg.set(self.current_filter.capitalize())

        search_container = ctk.CTkFrame(left_frame, fg_color="transparent")
        search_container.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 8))
        search_container.grid_columnconfigure(0, weight=1)

        self.search_entry = ctk.CTkEntry(search_container, placeholder_text="Search species...", height=38, font=("Segoe UI", 13))
        self.search_entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.search_entry.bind("<KeyRelease>", self.on_search_key)

        clear_btn = ctk.CTkButton(
            search_container, text="✕", width=38, height=38,
            fg_color="#3c3f41", hover_color="#505355", font=("Segoe UI", 14, "bold"),
            command=lambda: (self.search_entry.delete(0, tk.END), self.refresh_list())
        )
        clear_btn.grid(row=0, column=1)

        self.stage_menu = ctk.CTkOptionMenu(
            search_container,
            values=["all stages", "skeletal", "mesh", "texture", "rig", "finished"],
            command=self.on_stage_change,
            width=125,
            height=38,
            fg_color="#3c3f41",
            button_color="#4b4f52",
            button_hover_color="#5c6164",
            dropdown_fg_color="#2b2b2b",
            dropdown_hover_color="#1f6feb",
            font=("Segoe UI", 12, "bold")
        )
        self.stage_menu.grid(row=0, column=2, padx=(6, 0))
        self.stage_menu.set("all stages")

        # Таблица в бесшовном контейнере с темным CTkScrollbar
        tree_container = ctk.CTkFrame(left_frame, fg_color="#232323", corner_radius=8)
        tree_container.grid(row=2, column=0, sticky="nsew", padx=12, pady=(0, 12))
        tree_container.grid_rowconfigure(0, weight=1)
        tree_container.grid_columnconfigure(0, weight=1)

        self.tree = ttk.Treeview(tree_container, columns=("status", "stage", "user"), selectmode="browse")
        self.tree.heading("#0", text="Species", anchor="w")
        self.tree.heading("status", text="Status", anchor="center")
        self.tree.heading("stage", text="Stage", anchor="center")
        self.tree.heading("user", text="User", anchor="center")

        self.tree.column("#0", width=210, anchor="w")
        self.tree.column("status", width=100, anchor="center")
        self.tree.column("stage", width=95, anchor="center")
        self.tree.column("user", width=100, anchor="center")

        tree_scroll = ctk.CTkScrollbar(tree_container, command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)

        self.tree.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=6)
        tree_scroll.grid(row=0, column=1, sticky="ns", padx=4, pady=6)
        self.tree.bind("<<TreeviewSelect>>", self.on_tree_select)

        # --- ПРАВАЯ ПАНЕЛЬ (КАРТОЧКА И КНОПКИ) ---
        right_frame = ctk.CTkFrame(self, corner_radius=10)
        right_frame.grid(row=0, column=1, sticky="nsew", padx=(0, 12), pady=(12, 8))
        right_frame.grid_rowconfigure(1, weight=1)
        right_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(right_frame, text="Asset Details", font=("Segoe UI", 16, "bold"), text_color="#569cd6").grid(row=0, column=0, sticky="w", padx=16, pady=12)

        self.details_box = ctk.CTkTextbox(right_frame, font=("Consolas", 13), fg_color="#1e1e1e", text_color="#ffffff", corner_radius=8)
        self.details_box.grid(row=1, column=0, sticky="nsew", padx=16, pady=(0, 10))
        self.details_box.configure(state="disabled")

        actions_frame = ctk.CTkFrame(right_frame, fg_color="transparent")
        actions_frame.grid(row=2, column=0, sticky="ew", padx=16, pady=(0, 12))
        actions_frame.grid_columnconfigure((0, 1, 2, 3, 4, 5), weight=1)

        is_curator = local_settings.USER_NAME in getattr(local_settings, 'CURATORS', [])

        self.btn_claim = ctk.CTkButton(actions_frame, text="Claim Asset", fg_color="#2ea043", hover_color="#238636", command=self.action_claim, height=44, font=("Segoe UI", 12, "bold"))
        self.btn_claim.grid(row=0, column=0, columnspan=2, sticky="ew", padx=5, pady=5)

        self.btn_release = ctk.CTkButton(actions_frame, text="Release Asset", fg_color="#555555", hover_color="#6e7681", command=self.action_release, height=44, font=("Segoe UI", 12, "bold"))
        self.btn_release.grid(row=0, column=2, columnspan=2, sticky="ew", padx=5, pady=5)

        self.btn_submit = ctk.CTkButton(actions_frame, text="Submit Work", fg_color="#1f6feb", hover_color="#388bfd", command=self.action_submit, height=44, font=("Segoe UI", 12, "bold"))
        self.btn_submit.grid(row=0, column=4, columnspan=2, sticky="ew", padx=5, pady=5)

        if is_curator:
            self.btn_inspect = ctk.CTkButton(actions_frame, text="Pull (Inspect)", fg_color="#3c3f41", hover_color="#505355", command=self.action_inspect, height=44, font=("Segoe UI", 12, "bold"))
            self.btn_inspect.grid(row=1, column=0, columnspan=2, sticky="ew", padx=5, pady=5)

            self.btn_approve = ctk.CTkButton(actions_frame, text="Approve", fg_color="#9e6a03", hover_color="#bb8009", text_color="white", command=self.action_approve, height=44, font=("Segoe UI", 12, "bold"))
            self.btn_approve.grid(row=1, column=2, columnspan=2, sticky="ew", padx=5, pady=5)

            self.btn_reject = ctk.CTkButton(actions_frame, text="Reject", fg_color="#da3633", hover_color="#f85149", command=self.action_reject, height=44, font=("Segoe UI", 12, "bold"))
            self.btn_reject.grid(row=1, column=4, columnspan=2, sticky="ew", padx=5, pady=5)

        # --- НИЖНЯЯ КОМПАКТНАЯ ПАНЕЛЬ ЛОГОВ ---
        log_frame = ctk.CTkFrame(self, corner_radius=10)
        log_frame.grid(row=1, column=0, columnspan=2, sticky="ew", padx=12, pady=(0, 12))
        log_frame.grid_columnconfigure(0, weight=1)

        self.log_box = ctk.CTkTextbox(log_frame, height=85, font=("Consolas", 11), fg_color="#181818", text_color="#4af626", corner_radius=6)
        self.log_box.grid(row=0, column=0, sticky="ew", padx=8, pady=8)
        self.log_box.configure(state="disabled")

    def log(self, msg):
        print(msg)  # Дублируем в консоль (VS Code)
        sys.stdout.flush()

        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"{msg}\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def on_search_key(self, event=None):
        if self._search_after_id:
            self.after_cancel(self._search_after_id)
        self._search_after_id = self.after(100, self.refresh_list)

    def on_filter_change(self, value):
        self.current_filter = value.lower().replace(" ", "_")
        self.refresh_list()

    def on_stage_change(self, value):
        self.current_stage = value.lower()
        self.refresh_list()

    def refresh_list(self):
        self.tree.delete(*self.tree.get_children())

        search_val = self.search_entry.get().lower().strip()
        selected_id = self.selected_item['asset_id'] if self.selected_item else None
        iid_to_select = None

        for item in self.catalog:
            if item.get("is_archived", False):
                continue
            stat = item["m_status"].lower()

            if self.current_filter == "mine":
                if item['claimed_by'].lower() != local_settings.USER_NAME.lower():
                    continue
            elif self.current_filter != "all" and stat != self.current_filter:
                continue

            stage_val = item["stage"].lower()
            if self.current_stage != "all stages" and stage_val != self.current_stage:
                continue

            name = f"{item['genus'].capitalize()} {item['species']}"

            if search_val and search_val not in name.lower():
                continue

            stage = item["stage"].lower()
            user = f"@{item['claimed_by']}" if item["claimed_by"] else "@-"
            dot_img = self.dot_images.get(stat)

            row_iid = self.tree.insert(
                "", tk.END,
                text=f"  {name}",
                image=dot_img if dot_img else "",
                values=(stat, stage, user),
                tags=(item['asset_id'],)
            )
            if selected_id and item['asset_id'] == selected_id:
                iid_to_select = row_iid

        if iid_to_select:
            self.tree.selection_set(iid_to_select)

    def on_tree_select(self, event):
        selected = self.tree.selection()
        if not selected:
            return

        item_id = self.tree.item(selected[0], "tags")[0]
        item = next((s for s in self.catalog if s['asset_id'] == item_id), None)
        if item:
            self.select_item(item)

    def select_item(self, item):
        self.selected_item = item

        def fmt_credit(val):
            if not val:
                return "@-"
            if " [" in val:
                author, cur = val.split(" [", 1)
                return f"@{author} [@{cur}"
            return f"@{val}"

        claimed = item['claimed_by'] if item.get('claimed_by') else "-"
        info = (
            f"Species:     {item['genus'].capitalize()} {item['species']}\n"
            f"Asset ID:    {item['asset_id']}\n"
            f"Status:      {item['m_status'].lower()}\n"
            f"Stage:       {item['stage'].lower()}\n"
            f"Claimed By:  @{claimed}\n"
            f"\n"
            f"Base Spec:   {item.get('base_specimen') or '-'}\n"
            f"Scale Spec:  {item.get('scale_specimen') or '-'}\n"
            f"Length:      {str(item.get('length')) + ' m' if item.get('length') else '-'}\n"
            f"Volume:      {str(item.get('volume')) + ' m3' if item.get('volume') else '-'}\n"
            f"Mass:        {str(item.get('mass')) + ' kg' if item.get('mass') else '-'}\n"
            f"\n"
            f"Skeletal By: {fmt_credit(item.get('skeletal_by'))}\n"
            f"Mesh By:     {fmt_credit(item.get('mesh_by'))}\n"
            f"Texture By:  {fmt_credit(item.get('texture_by'))}\n"
            f"Rig By:      {fmt_credit(item.get('rig_by'))}\n"
        )
        self.details_box.configure(state="normal")
        self.details_box.delete("0.0", "end")
        self.details_box.insert("0.0", info)
        self.details_box.configure(state="disabled")

    def action_claim(self):
        if not self.selected_item:
            messagebox.showwarning("Warning", "Please select an asset from the list first.")
            return

        if self.selected_item['m_status'].lower() != 'free':
            messagebox.showwarning("Warning", "This asset is not available to claim.")
            return

        name = f"{self.selected_item['genus'].capitalize()} {self.selected_item['species']}"
        if not messagebox.askyesno("Confirm Claim", f"Claim stage '{self.selected_item['stage'].lower()}' for {name}?"):
            return

        self.selected_item['m_status'] = "busy"
        self.selected_item['claimed_by'] = local_settings.USER_NAME
        self.save_catalog()

        genus = self.selected_item['genus'].capitalize()
        full_name = f"{genus} {self.selected_item['species']}"
        target_dir = os.path.join(MODELS_ROOT, genus, full_name)

        if self.selected_item['stage'].lower() == "skeletal":
            self.log(f"[+] Claimed '{name}'. Skeletal stage: no local workspace created.")
            self.refresh_list()
            self.select_item(self.selected_item)
            return

        ok, msg = storage_transport.pull_asset(self.selected_item['asset_id'], genus, target_dir)
        if not ok:
            messagebox.showwarning("Pull Warning", msg)
        self.log(f"[+] Claimed '{name}'. {msg} -> models/{internal_config.ACTIVE_MODE}/{genus}/{full_name}/")
        self.refresh_list()
        self.select_item(self.selected_item)

    def action_release(self):
        if not self.selected_item:
            messagebox.showwarning("Warning", "Please select an asset first.")
            return

        if self.selected_item['claimed_by'].lower() != local_settings.USER_NAME.lower() or self.selected_item['m_status'].lower() != 'busy':
            messagebox.showwarning("Warning", "You can only release assets that you have currently claimed (busy).")
            return

        genus = self.selected_item['genus'].capitalize()
        full_name = f"{genus} {self.selected_item['species']}"
        target_dir = os.path.join(MODELS_ROOT, genus, full_name)

        if not messagebox.askyesno(
            "Confirm Release",
            f"Release '{full_name}' back to free?\nLocal folder 'models/{internal_config.ACTIVE_MODE}/{genus}/{full_name}' will be removed."
        ):
            return

        if os.path.exists(target_dir):
            try:
                shutil.rmtree(target_dir)
                genus_dir = os.path.dirname(target_dir)
                if os.path.exists(genus_dir) and not os.listdir(genus_dir):
                    os.rmdir(genus_dir)
            except Exception as e:
                messagebox.showerror("Error", f"Failed to remove local folder: {e}")
                return

        self.selected_item['m_status'] = "free"
        self.selected_item['claimed_by'] = ""
        self.save_catalog()
        self.log(f"[*] Released '{full_name}' to free and removed local workspace folder.")
        self.refresh_list()
        self.select_item(self.selected_item)

    def action_submit(self):
        if not self.selected_item:
            messagebox.showwarning("Warning", "Please select an asset first.")
            return

        if self.selected_item['claimed_by'].lower() != local_settings.USER_NAME.lower() or self.selected_item['m_status'].lower() != 'busy':
            messagebox.showwarning("Warning", "You can only submit assets that you have currently claimed.")
            return

        stage = self.selected_item['stage'].lower()
        name = f"{self.selected_item['genus'].capitalize()} {self.selected_item['species']}"
        genus = self.selected_item['genus'].capitalize()
        full_name = f"{genus} {self.selected_item['species']}"
        local_dir = os.path.join(MODELS_ROOT, genus, full_name)
        pack_dir = local_dir
        staging_dir = None

        if stage == "skeletal":
            staging_dir = os.path.join(tempfile.gettempdir(), "PFL_skeletal_stage", self.selected_item['asset_id'])
            skeletal_dir = os.path.join(staging_dir, "skeletal")
            existing_img = ""
            std_path = os.path.join(skeletal_dir, f"{self.selected_item['asset_id']}_skeletal.webp")
            if os.path.isfile(std_path):
                existing_img = std_path

            dialog = SkeletalSubmitDialog(
                self,
                init_img=existing_img,
                init_base=self.selected_item.get('base_specimen', ''),
                init_scale=self.selected_item.get('scale_specimen', '')
            )
            self.wait_window(dialog)
            if not dialog.result:
                return

            src_img, base_spec, scale_spec = dialog.result
            ok, val_msg = asset_validator.validate_skeletal(src_img, skeletal_dir, self.selected_item['asset_id'])
            if not ok:
                messagebox.showerror("Validation Error", val_msg)
                self.log(f"[ERROR] Validation failed for '{name}': {val_msg}")
                return

            self.log(f"[i] {val_msg}")
            self.selected_item['base_specimen'] = base_spec.strip()
            self.selected_item['scale_specimen'] = scale_spec.strip() if scale_spec.strip() else base_spec.strip()
            pack_dir = staging_dir

        elif stage == "mesh":
            val_dialog = MeshValidationDialog(self, local_dir, self.selected_item['asset_id'], name)
            self.wait_window(val_dialog)
            if not val_dialog.confirmed:
                return

            # Автоматически забираем проверенные метрики из .blend
            extracted_length = val_dialog.metrics.get("length")
            extracted_mass = val_dialog.metrics.get("mass")
            extracted_volume = val_dialog.metrics.get("volume")

            if extracted_length is not None:
                self.selected_item['length'] = extracted_length
            if extracted_mass is not None:
                self.selected_item['mass'] = extracted_mass
            if extracted_volume is not None:
                self.selected_item['volume'] = extracted_volume

            self.log(f"[i] Extracted from .blend: Length {extracted_length} m, Mass {extracted_mass} kg, Volume {extracted_volume} m3")

        elif stage == "texture":
            tex_dialog = TextureValidationDialog(self, local_dir, self.selected_item['asset_id'], name)
            self.wait_window(tex_dialog)
            if not tex_dialog.confirmed:
                return
            self.log(f"[i] Textures validated & standardized to WebP for '{name}'.")

        elif stage == "rig":
            if not messagebox.askyesno("Confirm Rig", f"Submit finished rig for '{name}' for review?"):
                return

        if not messagebox.askyesno("Confirm Submit", f"Submit stage '{stage}' for '{name}' for review?"):
            return

        include_textures = stage in ("texture", "rig")
        ok, msg = storage_transport.push_asset(
            self.selected_item['asset_id'], genus, pack_dir, include_textures=include_textures
        )
        if not ok:
            messagebox.showerror("Submit Failed", msg)
            self.log(f"[ERROR] Push failed for '{name}': {msg}")
            return

        if stage == "skeletal" and staging_dir:
            shutil.rmtree(staging_dir, ignore_errors=True)

        self.selected_item[f"{stage}_by"] = local_settings.USER_NAME
        self.selected_item['m_status'] = "review"
        self.save_catalog()
        self.log(f"[+] Submitted '{name}' for review. {msg}")
        self.refresh_list()
        self.select_item(self.selected_item)

    def action_inspect(self):
        if local_settings.USER_NAME not in getattr(local_settings, 'CURATORS', []):
            messagebox.showerror("Access Denied", f"@{local_settings.USER_NAME} is not a registered curator.")
            return

        if not self.selected_item or self.selected_item['m_status'].lower() != 'review':
            messagebox.showwarning("Warning", "Select an asset currently in 'review' status.")
            return

        genus = self.selected_item['genus'].capitalize()
        full_name = f"{genus} {self.selected_item['species']}"
        stage = self.selected_item['stage'].lower()
        target_dir = os.path.join(MODELS_ROOT, genus, full_name)

        ok, msg = storage_transport.pull_asset(self.selected_item['asset_id'], genus, target_dir)
        if not ok:
            messagebox.showerror("Pull Error", msg)
            self.log(f"[ERROR] Inspect pull failed: {msg}")
            return

        self.log(f"[+] Pulled '{full_name}' for curator review.")
        skel_file = os.path.join(target_dir, "skeletal", f"{self.selected_item['asset_id']}_skeletal.webp")
        try:
            if stage == "skeletal" and os.path.isfile(skel_file):
                os.startfile(skel_file)
            else:
                os.startfile(target_dir)
        except Exception as e:
            self.log(f"[WARNING] Could not auto-open file/folder: {e}")

    def action_approve(self):
        if local_settings.USER_NAME not in getattr(local_settings, 'CURATORS', []):
            messagebox.showerror("Access Denied", f"@{local_settings.USER_NAME} is not a registered curator.")
            return

        if not self.selected_item or self.selected_item['m_status'].lower() != 'review':
            messagebox.showwarning("Warning", "Select an asset that is currently waiting in 'review' status.")
            return

        name = f"{self.selected_item['genus'].capitalize()} {self.selected_item['species']}"
        stage = self.selected_item['stage'].lower()

        if not messagebox.askyesno("Approve Stage", f"Approve stage '{stage}' for '{name}'?"):
            return

        stages_flow = ["skeletal", "mesh", "texture", "rig", "finished"]
        try:
            next_idx = stages_flow.index(stage) + 1
            next_stage = stages_flow[next_idx]
        except Exception:
            next_stage = "finished"

        credit_key = f"{stage}_by"
        author_val = self.selected_item.get(credit_key, "")
        if author_val and "[" not in author_val:
            self.selected_item[credit_key] = f"{author_val} [{local_settings.USER_NAME}]"

        if next_stage == "finished":
            hashes = storage_transport.get_stored_hashes(
                self.selected_item['asset_id'], self.selected_item['genus'].capitalize()
            )
            self.selected_item['asset_hash'] = hashes["asset_hash"]
            self.selected_item['preview_hash'] = hashes["preview_hash"]
            self.selected_item['m_status'] = "finished"
            self.selected_item['stage'] = "finished"
            self.selected_item['is_published'] = True
            self.log(f"[+] '{name}' is fully completed and published.")
            self.log(
                f"[i] Hashes: asset {hashes['asset_hash'][:12] or '-'} / "
                f"preview {hashes['preview_hash'][:12] or '-'}"
            )
            if not hashes["asset_hash"] or not hashes["preview_hash"]:
                self.log("[WARNING] Stored archive/preview missing, hash left empty.")
        else:
            self.selected_item['m_status'] = "free"
            self.selected_item['stage'] = next_stage
            self.log(f"[+] Approved stage '{stage}' for '{name}' by @{local_settings.USER_NAME}. Moved to {next_stage}.")

        self.selected_item['claimed_by'] = ""
        self.save_catalog()
        self.refresh_list()
        self.select_item(self.selected_item)

    def action_reject(self):
        if local_settings.USER_NAME not in getattr(local_settings, 'CURATORS', []):
            messagebox.showerror("Access Denied", f"@{local_settings.USER_NAME} is not a registered curator.")
            return

        if not self.selected_item or self.selected_item['m_status'].lower() != 'review':
            messagebox.showwarning("Warning", "Select an asset that is currently waiting in 'review' status.")
            return

        name = f"{self.selected_item['genus'].capitalize()} {self.selected_item['species']}"
        author = self.selected_item.get('claimed_by') or "-"
        if not messagebox.askyesno("Reject Stage", f"Reject and return '{name}' back to @{author} for fixes?"):
            return

        self.selected_item['m_status'] = "busy"
        self.save_catalog()
        self.refresh_list()
        self.select_item(self.selected_item)
        self.log(f"[!] '{name}' rejected and returned to @{author} (status: busy).")


if __name__ == "__main__":
    app = PFLApp()
    app.mainloop()