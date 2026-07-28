"""
================================================================================
 USB DEVICE INVENTORY & ACTIVITY LOGGER
 Single-file build -> ready for PyInstaller --onefile
================================================================================

Lists connected USB/removable drives (label, filesystem, storage used/free)
and logs a "who plugged in what, when" audit trail - who was logged in on
the machine, the drive letter/volume label, and the underlying USB device's
model/serial number where it can be determined. Useful for keeping track of
what gets plugged into shared hospital PCs.

Styled to match Credentials Vault / HIMS Optimizer (light theme, corporate
navy blue accent, flat/squared widgets, Segoe UI, dark navy sidebar).

REQUIRES
    pip install customtkinter pillow

FILES NEEDED IN THE SAME FOLDER AS THIS SCRIPT
    usb_inventory.py
    app_icon.ico            <- reuse the same icon as the other HIMS tools

LOG FILE
    usb_activity_log.csv is created next to the script (or next to the .exe
    when frozen) and grows over time - one row per connect/disconnect event.

BUILD A ONEFILE .EXE
    pyinstaller --onefile --noconsole --icon=app_icon.ico ^
        --add-data "app_icon.ico;." --name "USB_Inventory_Logger" usb_inventory.py

    (No --uac-admin here - reading drive/device info does not require
    Administrator rights, so the tool runs under a normal hospital user
    account without a UAC prompt.)
================================================================================
"""

import csv
import ctypes
import getpass
import json
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime

import customtkinter as ctk
import tkinter as tk
from tkinter import messagebox, filedialog

try:
    from PIL import Image
    HAS_PIL = True
except Exception:
    HAS_PIL = False

# ============================================================================
# THEME (matches Credentials Vault / HIMS Optimizer)
# ============================================================================

COL_BG = "#F1F3F6"
COL_CARD = "#FFFFFF"
COL_PANEL = "#E9EDF3"
COL_SIDEBAR = "#152A47"
COL_SIDEBAR_TEXT = "#E8ECF3"
COL_SIDEBAR_SUB = "#8CA0BF"
COL_ACCENT = "#1E4E8C"
COL_ACCENT_HOVER = "#163B6B"
COL_TEXT = "#1A1D24"
COL_SUBTEXT = "#5B6472"
COL_DANGER = "#B02A2A"
COL_DANGER_HOVER = "#8E2222"
COL_SUCCESS = "#1B7A4D"
COL_BORDER = "#CBD2DE"

ctk.set_appearance_mode("light")
ctk.set_default_color_theme("blue")

for _widget_theme in ctk.ThemeManager.theme.values():
    if isinstance(_widget_theme, dict) and "corner_radius" in _widget_theme:
        _widget_theme["corner_radius"] = 2

FONT_TITLE = ("Segoe UI", 20, "bold")
FONT_SUB = ("Segoe UI", 13)
FONT_BODY = ("Segoe UI", 13)
FONT_SMALL = ("Segoe UI", 11)
FONT_BRAND = ("Segoe UI", 17, "bold")

APP_ICON_ICO = "app_icon.ico"
POLL_SECONDS = 2


# ============================================================================
# PATHS (PyInstaller-safe)
# ============================================================================

def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(relative):
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, relative)
    return os.path.join(app_dir(), relative)


LOG_FILE = os.path.join(app_dir(), "usb_activity_log.csv")
LOG_HEADERS = [
    "Timestamp", "Event", "Windows User", "Hostname",
    "Drive Letter", "Volume Label", "Filesystem",
    "Capacity", "Device Model", "Serial Number",
]

# Windows subprocess flag/startupinfo so no console window ever flashes
if os.name == "nt":
    _NO_WINDOW_FLAGS = subprocess.CREATE_NO_WINDOW
    _NO_WINDOW_STARTUPINFO = subprocess.STARTUPINFO()
    _NO_WINDOW_STARTUPINFO.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    _NO_WINDOW_STARTUPINFO.wShowWindow = subprocess.SW_HIDE
else:
    _NO_WINDOW_FLAGS = 0
    _NO_WINDOW_STARTUPINFO = None


# ============================================================================
# WMI / DRIVE HELPERS (via PowerShell CIM, JSON output - no admin required)
# ============================================================================

def _run_powershell_json(ps_command):
    """Run a PowerShell command that ends in ConvertTo-Json and return the
    parsed result as a list of dicts (normalizes the single-object case)."""
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_command],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            creationflags=_NO_WINDOW_FLAGS, startupinfo=_NO_WINDOW_STARTUPINFO,
            timeout=10,
        )
        raw = result.stdout.strip()
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            return [data]
        return data
    except Exception:
        return []


def get_removable_drives():
    """Currently connected removable logical drives (DriveType=2)."""
    ps = (
        "Get-CimInstance Win32_LogicalDisk -Filter \"DriveType=2\" | "
        "Select-Object DeviceID,VolumeName,FileSystem,FreeSpace,Size | ConvertTo-Json"
    )
    rows = _run_powershell_json(ps)
    drives = []
    for r in rows:
        drives.append({
            "letter": r.get("DeviceID", "?"),
            "label": r.get("VolumeName") or "(no label)",
            "fs": r.get("FileSystem") or "?",
            "free": int(r.get("FreeSpace") or 0),
            "total": int(r.get("Size") or 0),
        })
    return drives


def get_usb_physical_devices():
    """Currently connected USB physical disk devices (model/serial/status)."""
    ps = (
        "Get-CimInstance Win32_DiskDrive -Filter \"InterfaceType='USB'\" | "
        "Select-Object Caption,Model,SerialNumber,Size,Status | ConvertTo-Json"
    )
    rows = _run_powershell_json(ps)
    devices = []
    for r in rows:
        devices.append({
            "caption": r.get("Caption") or r.get("Model") or "USB Device",
            "serial": (r.get("SerialNumber") or "unknown").strip(),
            "size": int(r.get("Size") or 0),
            "status": r.get("Status") or "Unknown",
        })
    return devices


def human_size(num_bytes):
    if not num_bytes:
        return "0 B"
    step = 1024.0
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if num_bytes < step:
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= step
    return f"{num_bytes:.1f} PB"


# ============================================================================
# LOGGING (CSV audit trail)
# ============================================================================

def ensure_log_file():
    if not os.path.exists(LOG_FILE):
        with open(LOG_FILE, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(LOG_HEADERS)


def append_log_row(row):
    ensure_log_file()
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(row)


def read_existing_log(max_rows=200):
    if not os.path.exists(LOG_FILE):
        return []
    try:
        with open(LOG_FILE, "r", newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        return rows[1:][-max_rows:]  # skip header, keep most recent
    except Exception:
        return []


# ============================================================================
# APP
# ============================================================================

class USBInventoryApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("USB Device Inventory & Activity Logger")
        self.geometry("900x620")
        self.minsize(780, 560)
        self.configure(fg_color=COL_BG)

        self._set_window_icon()

        self.monitoring = False
        self._stop_event = threading.Event()
        self._previous_letters = set()
        self.drive_row_widgets = {}

        self.user_name = getpass.getuser()
        self.host_name = socket.gethostname()

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_sidebar()
        self._build_content()

        self._load_existing_log()
        self.refresh_drives()

        # start monitoring automatically
        self.toggle_monitoring(start=True)

    # ---- Icon ----
    def _set_window_icon(self):
        icon_path = resource_path(APP_ICON_ICO)
        if os.path.exists(icon_path):
            try:
                self.iconbitmap(icon_path)
            except Exception:
                pass
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "HIMS.USBInventoryLogger"
            )
        except Exception:
            pass

    def _sidebar_logo_image(self):
        icon_path = resource_path(APP_ICON_ICO)
        if HAS_PIL and os.path.exists(icon_path):
            try:
                pil_img = Image.open(icon_path).convert("RGBA")
                return ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=(56, 56))
            except Exception:
                return None
        return None

    # ---- Sidebar ----
    def _build_sidebar(self):
        sidebar = ctk.CTkFrame(self, fg_color=COL_SIDEBAR, corner_radius=0, width=230)
        sidebar.grid(row=0, column=0, sticky="nswe")
        sidebar.grid_propagate(False)

        top = ctk.CTkFrame(sidebar, fg_color="transparent")
        top.pack(fill="x", padx=24, pady=(32, 0))

        logo_img = self._sidebar_logo_image()
        if logo_img is not None:
            ctk.CTkLabel(top, image=logo_img, text="").pack(anchor="w")
        else:
            ctk.CTkLabel(top, text="HIMS", font=("Segoe UI", 22, "bold"),
                         text_color=COL_SIDEBAR_TEXT).pack(anchor="w")

        ctk.CTkLabel(sidebar, text="USB Inventory", font=FONT_BRAND,
                     text_color=COL_SIDEBAR_TEXT, justify="left").pack(
            anchor="w", padx=24, pady=(16, 2))
        ctk.CTkLabel(sidebar, text="Device Monitor & Audit Log", font=FONT_SMALL,
                     text_color=COL_SIDEBAR_SUB, justify="left").pack(
            anchor="w", padx=24, pady=(0, 24))

        divider = ctk.CTkFrame(sidebar, fg_color="#2A4062", height=1)
        divider.pack(fill="x", padx=24, pady=(0, 20))

        ctk.CTkLabel(sidebar, text="THIS MACHINE", font=("Segoe UI", 10, "bold"),
                     text_color=COL_SIDEBAR_SUB).pack(anchor="w", padx=24)
        ctk.CTkLabel(sidebar, text=f"User: {self.user_name}", font=FONT_SMALL,
                     text_color=COL_SIDEBAR_TEXT, wraplength=180, justify="left").pack(
            anchor="w", padx=24, pady=(6, 0))
        ctk.CTkLabel(sidebar, text=f"Host: {self.host_name}", font=FONT_SMALL,
                     text_color=COL_SIDEBAR_TEXT, wraplength=180, justify="left").pack(
            anchor="w", padx=24, pady=(2, 0))

        ctk.CTkLabel(sidebar, text="MONITORING", font=("Segoe UI", 10, "bold"),
                     text_color=COL_SIDEBAR_SUB).pack(anchor="w", padx=24, pady=(24, 0))
        row = ctk.CTkFrame(sidebar, fg_color="transparent")
        row.pack(anchor="w", padx=24, pady=(6, 0))
        self.mon_dot = ctk.CTkLabel(row, text="●", font=("Segoe UI", 12), text_color="#E0665C")
        self.mon_dot.pack(side="left")
        self.mon_lbl = ctk.CTkLabel(row, text="Stopped", font=FONT_SMALL,
                                     text_color=COL_SIDEBAR_TEXT)
        self.mon_lbl.pack(side="left", padx=(6, 0))

        self.monitor_btn = ctk.CTkButton(sidebar, text="Start Monitoring", fg_color=COL_ACCENT,
                                          hover_color=COL_ACCENT_HOVER, font=FONT_SMALL,
                                          height=32, command=lambda: self.toggle_monitoring())
        self.monitor_btn.pack(anchor="w", padx=24, pady=(12, 0), fill="x")

        ctk.CTkLabel(sidebar, text="HIMS - Developed By Dether/Zaheer Lagos",
                     font=FONT_SMALL, text_color=COL_SIDEBAR_SUB,
                     justify="left").pack(side="bottom", anchor="w", padx=24, pady=24)

    # ---- Content ----
    def _build_content(self):
        content = ctk.CTkFrame(self, fg_color=COL_BG, corner_radius=0)
        content.grid(row=0, column=1, sticky="nswe", padx=24, pady=24)
        content.grid_rowconfigure(1, weight=0)
        content.grid_rowconfigure(2, weight=1)
        content.grid_columnconfigure(0, weight=1)

        header = ctk.CTkFrame(content, fg_color="transparent")
        header.grid(row=0, column=0, sticky="we", pady=(0, 16))
        ctk.CTkLabel(header, text="Connected USB / Removable Drives", font=FONT_TITLE,
                     text_color=COL_TEXT).pack(anchor="w")
        ctk.CTkLabel(header,
                     text="Live storage and health for removable media plugged into this machine.",
                     font=FONT_SUB, text_color=COL_SUBTEXT).pack(anchor="w", pady=(2, 0))

        # drives card
        self.drives_card = ctk.CTkFrame(content, fg_color=COL_CARD, corner_radius=2,
                                         border_width=1, border_color=COL_BORDER)
        self.drives_card.grid(row=1, column=0, sticky="we", pady=(0, 16))

        self.drives_list_frame = ctk.CTkFrame(self.drives_card, fg_color="transparent")
        self.drives_list_frame.pack(fill="x", padx=18, pady=14)

        self.no_drives_lbl = ctk.CTkLabel(self.drives_list_frame,
                                           text="No removable drives currently connected.",
                                           font=FONT_BODY, text_color=COL_SUBTEXT)
        self.no_drives_lbl.pack(anchor="w")

        refresh_row = ctk.CTkFrame(content, fg_color="transparent")
        refresh_row.grid(row=1, column=0, sticky="ne")
        ctk.CTkButton(refresh_row, text="Refresh Now", fg_color=COL_CARD, text_color=COL_TEXT,
                      border_width=1, border_color=COL_BORDER, hover_color=COL_PANEL,
                      width=110, height=28, font=FONT_SMALL,
                      command=self.refresh_drives).pack(anchor="ne", pady=(0, 0))

        # log card
        log_card = ctk.CTkFrame(content, fg_color=COL_CARD, corner_radius=2,
                                 border_width=1, border_color=COL_BORDER)
        log_card.grid(row=2, column=0, sticky="nswe")
        log_card.grid_rowconfigure(1, weight=1)
        log_card.grid_columnconfigure(0, weight=1)

        log_header = ctk.CTkFrame(log_card, fg_color="transparent")
        log_header.grid(row=0, column=0, sticky="we", padx=18, pady=(14, 6))
        ctk.CTkLabel(log_header, text="Activity Log", font=("Segoe UI", 14, "bold"),
                     text_color=COL_TEXT).pack(side="left")
        ctk.CTkButton(log_header, text="Export CSV", fg_color=COL_ACCENT,
                      hover_color=COL_ACCENT_HOVER, font=FONT_SMALL,
                      width=100, height=26, command=self.export_log).pack(side="right")

        self.log_box = ctk.CTkTextbox(log_card, fg_color=COL_PANEL, text_color=COL_TEXT,
                                       border_width=1, border_color=COL_BORDER,
                                       font=("Consolas", 11), wrap="none")
        self.log_box.grid(row=1, column=0, sticky="nswe", padx=18, pady=(0, 18))
        self.log_box.configure(state="disabled")

    # ---- Drives display ----
    def refresh_drives(self):
        drives = get_removable_drives()

        for child in self.drives_list_frame.winfo_children():
            child.destroy()

        if not drives:
            ctk.CTkLabel(self.drives_list_frame,
                         text="No removable drives currently connected.",
                         font=FONT_BODY, text_color=COL_SUBTEXT).pack(anchor="w")
            return

        for d in drives:
            row = ctk.CTkFrame(self.drives_list_frame, fg_color=COL_PANEL, corner_radius=2)
            row.pack(fill="x", pady=4)

            left = ctk.CTkFrame(row, fg_color="transparent")
            left.pack(side="left", padx=14, pady=10, fill="x", expand=True)
            ctk.CTkLabel(left, text=f"{d['letter']}  {d['label']}", font=("Segoe UI", 13, "bold"),
                         text_color=COL_TEXT, anchor="w").pack(anchor="w")
            used = d["total"] - d["free"] if d["total"] else 0
            ctk.CTkLabel(left,
                         text=f"{d['fs']}  ·  {human_size(used)} used of {human_size(d['total'])}",
                         font=FONT_SMALL, text_color=COL_SUBTEXT, anchor="w").pack(anchor="w")

            if d["total"]:
                bar = ctk.CTkProgressBar(row, width=160, height=8, progress_color=COL_ACCENT,
                                          fg_color=COL_BORDER)
                bar.set(min(used / d["total"], 1.0))
                bar.pack(side="right", padx=14)

    # ---- Log display ----
    def _load_existing_log(self):
        rows = read_existing_log()
        self.log_box.configure(state="normal")
        if not rows:
            self.log_box.insert("end", "No prior activity recorded yet.\n")
        for r in rows:
            self.log_box.insert("end", self._format_row_for_display(r) + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _format_row_for_display(self, row):
        # row = [Timestamp, Event, User, Host, Letter, Label, FS, Capacity, Model, Serial]
        try:
            ts, event, user, host, letter, label, fs, cap, model, serial = row
            return f"[{ts}] {event:<12} {letter} \"{label}\"  ({model}, S/N {serial})  user={user}@{host}"
        except Exception:
            return " | ".join(row)

    def log_event_line(self, text):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", text + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def export_log(self):
        if not os.path.exists(LOG_FILE):
            messagebox.showinfo("No Log Yet", "No activity has been recorded yet.")
            return
        dest = filedialog.asksaveasfilename(
            defaultextension=".csv",
            initialfile="usb_activity_log.csv",
            filetypes=[("CSV file", "*.csv")]
        )
        if dest:
            with open(LOG_FILE, "r", encoding="utf-8") as src, open(dest, "w", encoding="utf-8") as out:
                out.write(src.read())
            messagebox.showinfo("Exported", f"Log exported to {dest}")

    # ---- Monitoring ----
    def toggle_monitoring(self, start=False):
        if start:
            want_running = True
        else:
            want_running = not self.monitoring

        if want_running and not self.monitoring:
            self.monitoring = True
            self._stop_event.clear()
            self.mon_dot.configure(text_color="#3FBF7F")
            self.mon_lbl.configure(text="Running")
            self.monitor_btn.configure(text="Stop Monitoring", fg_color=COL_DANGER,
                                        hover_color=COL_DANGER_HOVER)
            threading.Thread(target=self._monitor_loop, daemon=True).start()
        elif not want_running and self.monitoring:
            self.monitoring = False
            self._stop_event.set()
            self.mon_dot.configure(text_color="#E0665C")
            self.mon_lbl.configure(text="Stopped")
            self.monitor_btn.configure(text="Start Monitoring", fg_color=COL_ACCENT,
                                        hover_color=COL_ACCENT_HOVER)

    def _monitor_loop(self):
        # seed baseline so we don't log drives that were already connected
        # when the app started as brand-new "Connected" events
        current = get_removable_drives()
        self._previous_letters = {d["letter"] for d in current}

        while not self._stop_event.is_set():
            time.sleep(POLL_SECONDS)
            try:
                current = get_removable_drives()
            except Exception:
                continue
            current_letters = {d["letter"] for d in current}
            current_by_letter = {d["letter"]: d for d in current}

            new_letters = current_letters - self._previous_letters
            removed_letters = self._previous_letters - current_letters

            if new_letters:
                usb_devices = get_usb_physical_devices()
                for letter in new_letters:
                    d = current_by_letter.get(letter, {})
                    model, serial = self._best_guess_device(usb_devices)
                    self._record_event("Connected", d, model, serial)

            if removed_letters:
                for letter in removed_letters:
                    d = {"letter": letter, "label": "(disconnected)", "fs": "-", "total": 0, "free": 0}
                    self._record_event("Disconnected", d, "-", "-")

            self._previous_letters = current_letters

            if new_letters or removed_letters:
                self.after(0, self.refresh_drives)

    def _best_guess_device(self, usb_devices):
        """Best-effort pairing: if exactly one USB physical device is
        present, use it. Otherwise report all of them for manual review."""
        if len(usb_devices) == 1:
            dev = usb_devices[0]
            return dev["caption"], dev["serial"]
        if len(usb_devices) > 1:
            names = "; ".join(d["caption"] for d in usb_devices)
            return f"multiple devices present ({names})", "see device list"
        return "unknown", "unknown"

    def _record_event(self, event, drive, model, serial):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        row = [
            ts, event, self.user_name, self.host_name,
            drive.get("letter", "?"), drive.get("label", "?"), drive.get("fs", "?"),
            human_size(drive.get("total", 0)), model, serial,
        ]
        append_log_row(row)
        self.after(0, self.log_event_line, self._format_row_for_display(row))


# ============================================================================
# MAIN
# ============================================================================

def main():
    if os.name != "nt":
        print("This tool only supports Windows.")
        sys.exit(1)

    app = USBInventoryApp()
    app.mainloop()


if __name__ == "__main__":
    main()
