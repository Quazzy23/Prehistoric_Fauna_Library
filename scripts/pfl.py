import sys
sys.dont_write_bytecode = True

import os
import json
import tkinter as tk
import customtkinter as ctk
from tkinter import messagebox, ttk

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import config
import local_settings
from production import storage_transport

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MODELS_ROOT = os.path.join(BASE_DIR, "models", config.RESEARCH_MODE)
CATALOG_PATH = os.path.join(BASE_DIR, config.MASTER_CATALOG)

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")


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
        if init1: self.entry1.insert(0, init1)

        ctk.CTkLabel(self, text=label2, font=("Segoe UI", 12, "bold"), text_color="#d4d4d4").pack(anchor="w", padx=20, pady=(0, 4))
        self.entry2 = ctk.CTkEntry(self, height=38, font=("Segoe UI", 12))
        self.entry2.pack(fill="x", padx=20, pady=(0, 15))
        if init2: self.entry2.insert(0, init2)

        btn = ctk.CTkButton(self, text="Confirm", fg_color="#1f6feb", hover_color="#388bfd", command=self.on_ok, height=40, font=("Segoe UI", 12, "bold"))
        btn.pack(fill="x", padx=20, pady=(0, 15))

    def on_ok(self):
        self.result = (self.entry1.get(), self.entry2.get())
        self.destroy()


class PFLApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title(f"PFL Asset Manager (DAM) — User: {local_settings.USER_NAME}")
        self.geometry("1200x750")
        self.minsize(1000, 650)

        self.catalog = self.load_catalog()
        self.selected_item = None
        self.current_filter = "all"

        self.configure_dark_theme()
        self.create_layout()
        self.refresh_list()
        self.log(f"Connected as @{local_settings.USER_NAME}. Loaded {len(self.catalog)} species.")

    def configure_dark_theme(self):
        self.style = ttk.Style()
        self.style.theme_use("clam")
        
        # Высокопроизводительная таблица (никаких лагов на 2000+ записях)
        self.style.configure("Treeview", 
                             background="#2d2d2d", 
                             foreground="#d4d4d4", 
                             fieldbackground="#2d2d2d", 
                             borderwidth=0, 
                             rowheight=30,
                             font=("Consolas", 11))
        self.style.configure("Treeview.Heading", 
                             background="#333333", 
                             foreground="#ffffff", 
                             font=("Segoe UI", 11, "bold"), 
                             relief="flat")
        self.style.map("Treeview", 
                       background=[('selected', '#1f6feb')], 
                       foreground=[('selected', '#ffffff')])

        # Темный скроллбар
        self.style.configure("Vertical.TScrollbar", 
                             background="#3a3a3a", 
                             troughcolor="#2d2d2d", 
                             bordercolor="#2d2d2d", 
                             arrowcolor="#d4d4d4")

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
            with open(CATALOG_PATH, 'w', encoding='utf-8') as jf:
                jf.write("[\n")
                for i, entry in enumerate(self.catalog):
                    line = json.dumps(entry, ensure_ascii=False)
                    comma = "," if i < len(self.catalog) - 1 else ""
                    jf.write(f"    {line}{comma}\n")
                jf.write("]")
            return True
        except Exception as e:
            messagebox.showerror("Error", f"Failed to save catalog: {e}")
            return False

    def create_layout(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=4)
        self.grid_rowconfigure(1, weight=1)

        # --- ЛЕВАЯ ПАНЕЛЬ (СПИСОК И ПОИСК) ---
        left_frame = ctk.CTkFrame(self, corner_radius=10)
        left_frame.grid(row=0, column=0, sticky="nsew", padx=12, pady=12)
        left_frame.grid_rowconfigure(2, weight=1)
        left_frame.grid_columnconfigure(0, weight=1)

        # Фильтры
        self.filter_seg = ctk.CTkSegmentedButton(
            left_frame, 
            values=["All", "Mine", "Free", "Busy", "Review", "Finished", "Needs Fix"], 
            command=self.on_filter_change,
            font=("Segoe UI", 12, "bold"),
            height=36
        )
        self.filter_seg.grid(row=0, column=0, sticky="ew", padx=12, pady=12)
        self.filter_seg.set("All")

        # Поиск с кнопкой сброса
        search_container = ctk.CTkFrame(left_frame, fg_color="transparent")
        search_container.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 8))
        search_container.grid_columnconfigure(0, weight=1)

        self.search_entry = ctk.CTkEntry(search_container, placeholder_text="🔍 Search species...", height=40, font=("Segoe UI", 13))
        self.search_entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.search_entry.bind("<KeyRelease>", lambda e: self.refresh_list())

        clear_btn = ctk.CTkButton(
            search_container, text="✕", width=40, height=40, 
            fg_color="#3c3f41", hover_color="#505355", font=("Segoe UI", 14, "bold"),
            command=lambda: (self.search_entry.delete(0, tk.END), self.refresh_list())
        )
        clear_btn.grid(row=0, column=1)

        # Таблица на Treeview (мгновенная отрисовка)
        tree_container = ctk.CTkFrame(left_frame, fg_color="#2d2d2d", corner_radius=6)
        tree_container.grid(row=2, column=0, sticky="nsew", padx=6, pady=4)
        tree_container.grid_rowconfigure(0, weight=1)
        tree_container.grid_columnconfigure(0, weight=1)

        self.tree = ttk.Treeview(tree_container, columns=("status", "stage", "user"), selectmode="browse")
        self.tree.heading("#0", text="Species")
        self.tree.heading("status", text="Status")
        self.tree.heading("stage", text="Stage")
        self.tree.heading("user", text="User")
        
        self.tree.column("#0", width=190, anchor="w")
        self.tree.column("status", width=110, anchor="center")
        self.tree.column("stage", width=85, anchor="center")
        self.tree.column("user", width=90, anchor="center")

        tree_scroll = ttk.Scrollbar(tree_container, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)

        self.tree.grid(row=0, column=0, sticky="nsew", padx=2, pady=2)
        tree_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self.on_tree_select)

        # --- ПРАВАЯ ПАНЕЛЬ (КАРТОЧКА И КНОПКИ) ---
        right_frame = ctk.CTkFrame(self, corner_radius=10)
        right_frame.grid(row=0, column=1, sticky="nsew", padx=(0, 12), pady=12)
        right_frame.grid_rowconfigure(1, weight=1)
        right_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(right_frame, text="Asset Details", font=("Segoe UI", 16, "bold"), text_color="#569cd6").grid(row=0, column=0, sticky="w", padx=16, pady=12)

        self.details_box = ctk.CTkTextbox(right_frame, font=("Consolas", 13), fg_color="#141414", text_color="#ffffff", corner_radius=8)
        self.details_box.grid(row=1, column=0, sticky="nsew", padx=16, pady=(0, 10))
        self.details_box.configure(state="disabled")

        # Кнопки действий
        actions_frame = ctk.CTkFrame(right_frame, fg_color="transparent")
        actions_frame.grid(row=2, column=0, sticky="ew", padx=16, pady=12)
        actions_frame.grid_columnconfigure((0, 1), weight=1)

        self.btn_claim = ctk.CTkButton(actions_frame, text="Claim Asset", fg_color="#2ea043", hover_color="#238636", command=self.action_claim, height=45, font=("Segoe UI", 12, "bold"))
        self.btn_claim.grid(row=0, column=0, sticky="ew", padx=6, pady=6)

        self.btn_submit = ctk.CTkButton(actions_frame, text="Submit Work", fg_color="#1f6feb", hover_color="#388bfd", command=self.action_submit, height=45, font=("Segoe UI", 12, "bold"))
        self.btn_submit.grid(row=0, column=1, sticky="ew", padx=6, pady=6)

        self.btn_approve = ctk.CTkButton(actions_frame, text="Approve (✓)", fg_color="#9e6a03", hover_color="#bb8009", text_color="white", command=self.action_approve, height=45, font=("Segoe UI", 12, "bold"))
        self.btn_approve.grid(row=1, column=0, sticky="ew", padx=6, pady=6)

        self.btn_reject = ctk.CTkButton(actions_frame, text="Reject (✗)", fg_color="#da3633", hover_color="#f85149", command=self.action_reject, height=45, font=("Segoe UI", 12, "bold"))
        self.btn_reject.grid(row=1, column=1, sticky="ew", padx=6, pady=6)

        # --- НИЖНЯЯ ПАНЕЛЬ ЛОГОВ ---
        log_frame = ctk.CTkFrame(self, corner_radius=10)
        log_frame.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=12, pady=(0, 12))
        log_frame.grid_rowconfigure(0, weight=1)
        log_frame.grid_columnconfigure(0, weight=1)

        self.log_box = ctk.CTkTextbox(log_frame, font=("Consolas", 11), fg_color="#141414", text_color="#4af626", corner_radius=6)
        self.log_box.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)
        self.log_box.configure(state="disabled")

    def log(self, msg):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"{msg}\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def on_filter_change(self, value):
        self.current_filter = value.lower().replace(" ", "_")
        self.refresh_list()

    def refresh_list(self):
        for row in self.tree.get_children():
            self.tree.delete(row)

        search_val = self.search_entry.get().lower()
        
        # Цветные кружочки (эмодзи) вместе со статусами
        status_icons = {
            "free": "🟢 FREE",
            "busy": "🟡 BUSY",
            "review": "🔵 REVIEW",
            "finished": "⚪ FINISHED",
            "needs_fix": "🔴 NEEDS FIX"
        }

        for item in self.catalog:
            if item.get("is_archived", False):
                continue
            stat = item["m_status"].lower()
            
            if self.current_filter == "mine":
                if item['claimed_by'].lower() != local_settings.USER_NAME.lower():
                    continue
            elif self.current_filter != "all" and stat != self.current_filter:
                continue

            name = f"{item['genus'].capitalize()} {item['species']}"
            if search_val and search_val not in name.lower():
                continue

            stage = item["stage"].upper()
            user = f"@{item['claimed_by']}" if item["claimed_by"] else "—"
            display_status = status_icons.get(stat, stat.upper())

            self.tree.insert("", tk.END, text=name, values=(display_status, stage, user), tags=(item['asset_id'],))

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

        info = (
            f"SPECIES:     {item['genus'].capitalize()} {item['species']}\n"
            f"Asset ID:    {item['asset_id']}\n"
            f"Status:      {item['m_status'].upper()}\n"
            f"Stage:       {item['stage'].upper()}\n"
            f"Claimed By:  @{item['claimed_by'] if item['claimed_by'] else 'None'}\n"
            f"----------------------------------------\n"
            f"Base Spec:   {item.get('base_specimen') or '-'}\n"
            f"Scale Spec:  {item.get('scale_specimen') or '-'}\n"
            f"Length:      {str(item.get('length')) + ' m' if item.get('length') else '-'}\n"
            f"Mass:        {str(item.get('mass')) + ' kg' if item.get('mass') else '-'}\n"
            f"----------------------------------------\n"
            f"Skeletal By: @{item.get('skeletal_by') or '-'}\n"
            f"Mesh By:     @{item.get('mesh_by') or '-'}\n"
            f"Texture By:  @{item.get('texture_by') or '-'}\n"
            f"Rig By:      @{item.get('rig_by') or '-'}\n"
        )
        self.details_box.configure(state="normal")
        self.details_box.delete("0.0", "end")
        self.details_box.insert("0.0", info)
        self.details_box.configure(state="disabled")

    def action_claim(self):
        if not self.selected_item:
            messagebox.showwarning("Warning", "Please select an asset from the list first.")
            return

        if self.selected_item['m_status'].lower() not in ['free', 'needs_fix']:
            messagebox.showwarning("Warning", "This asset is not available to claim.")
            return

        name = f"{self.selected_item['genus'].capitalize()} {self.selected_item['species']}"
        if not messagebox.askyesno("Confirm Claim", f"Claim stage '{self.selected_item['stage'].upper()}' for {name}?"):
            return

        self.selected_item['m_status'] = "busy"
        self.selected_item['claimed_by'] = local_settings.USER_NAME
        self.save_catalog()

        genus = self.selected_item['genus'].capitalize()
        full_name = f"{genus} {self.selected_item['species']}"
        target_dir = os.path.join(MODELS_ROOT, genus, full_name)

        storage_transport.pull_asset(self.selected_item['asset_id'], genus, target_dir)
        self.log(f"[+] Claimed '{name}' successfully. Workspace ready at models/{genus}/{full_name}/")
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

        if stage == "skeletal":
            dialog = InputDialog(
                self, "Scientific Data (Skeletal Stage)",
                "Base Specimen (Anatomy source):",
                "Scale Specimen [Leave empty if same]:",
                self.selected_item.get('base_specimen', ''),
                self.selected_item.get('scale_specimen', '')
            )
            self.wait_window(dialog)
            if not dialog.result: return
            base_spec, scale_spec = dialog.result
            self.selected_item['base_specimen'] = base_spec.strip()
            self.selected_item['scale_specimen'] = scale_spec.strip() if scale_spec.strip() else base_spec.strip()

        elif stage in ["mesh", "texture", "rig"]:
            dialog = InputDialog(
                self, f"Research Metrics ({stage.upper()} Stage)",
                "Length in meters:",
                "Mass in kg:",
                str(self.selected_item.get('length') or ''),
                str(self.selected_item.get('mass') or '')
            )
            self.wait_window(dialog)
            if not dialog.result: return
            length_val, mass_val = dialog.result
            try: self.selected_item['length'] = float(length_val) if length_val.strip() else None
            except ValueError: pass
            try: self.selected_item['mass'] = float(mass_val) if mass_val.strip() else None
            except ValueError: pass

        if not messagebox.askyesno("Confirm Submit", f"Submit stage '{stage.upper()}' for '{name}' for review?"):
            return

        self.selected_item[f"{stage}_by"] = local_settings.USER_NAME
        self.selected_item['m_status'] = "review"
        self.save_catalog()

        genus = self.selected_item['genus'].capitalize()
        full_name = f"{genus} {self.selected_item['species']}"
        local_dir = os.path.join(MODELS_ROOT, genus, full_name)

        storage_transport.push_asset(self.selected_item['asset_id'], genus, local_dir)
        self.log(f"[+] Submitted '{name}' for review. Asset packed & pushed.")
        self.refresh_list()
        self.select_item(self.selected_item)

    def action_approve(self):
        if local_settings.USER_NAME not in getattr(local_settings, 'CURATORS', []):
            messagebox.showerror("Access Denied", f"@{local_settings.USER_NAME} is not a registered curator.")
            return

        if not self.selected_item or self.selected_item['m_status'].lower() != 'review':
            messagebox.showwarning("Warning", "Select an asset that is currently waiting in 'review' status.")
            return

        name = f"{self.selected_item['genus'].capitalize()} {self.selected_item['species']}"
        stage = self.selected_item['stage'].lower()

        if not messagebox.askyesno("Approve Stage", f"Approve stage '{stage.upper()}' for '{name}'?"):
            return

        stages_flow = ["skeletal", "mesh", "texture", "rig", "finished"]
        try:
            next_idx = stages_flow.index(stage) + 1
            next_stage = stages_flow[next_idx]
        except Exception:
            next_stage = "finished"

        if next_stage == "finished":
            self.selected_item['m_status'] = "finished"
            self.selected_item['stage'] = "finished"
            self.selected_item['is_published'] = True
            self.log(f"[+] '{name}' is fully completed and published! REX✨")
        else:
            self.selected_item['m_status'] = "free"
            self.selected_item['stage'] = next_stage
            self.log(f"[+] Approved stage '{stage.upper()}' for '{name}'. Moved to {next_stage.upper()}.")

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
        if not messagebox.askyesno("Reject Stage", f"Reject and return '{name}' to author for fixes?"):
            return

        self.selected_item['m_status'] = "needs_fix"
        self.save_catalog()
        self.refresh_list()
        self.select_item(self.selected_item)
        self.log(f"[!] '{name}' returned to author with status NEEDS_FIX.")


if __name__ == "__main__":
    app = PFLApp()
    app.mainloop()