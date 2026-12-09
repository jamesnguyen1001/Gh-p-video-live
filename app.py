import ctypes
import os
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from datetime import datetime
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any, Dict, List, Optional, Tuple


def _should_reexec_in_venv(
    script_path: str,
    current_exe: str,
    env: Optional[Dict[str, str]] = None,
    platform_name: Optional[str] = None,
) -> Optional[str]:
    """Nếu đang chạy bằng Python ngoài .venv trên Windows, trả về đường dẫn .venv\\Scripts\\pythonw.exe."""
    if (platform_name or os.name) != "nt":
        return None
    eff_env = os.environ if env is None else env
    if str(eff_env.get("TOOL_NO_REEXEC", "")).strip().lower() in {"1", "true", "yes"}:
        return None
    if str(eff_env.get("TOOL_SHOW_CONSOLE", "")).strip().lower() in {"1", "true", "yes"}:
        return None

    app_dir = os.path.dirname(os.path.abspath(script_path))
    venv_scripts = os.path.normcase(os.path.abspath(os.path.join(app_dir, ".venv", "Scripts")))
    cur_exe_dir = os.path.normcase(os.path.dirname(os.path.abspath(current_exe)))
    if cur_exe_dir == venv_scripts:
        return None

    venv_pythonw = os.path.join(app_dir, ".venv", "Scripts", "pythonw.exe")
    if os.path.isfile(venv_pythonw):
        return venv_pythonw
    return None


def _reexec_in_venv_if_needed() -> None:
    target_exe = _should_reexec_in_venv(__file__, sys.executable)
    if not target_exe:
        return
    try:
        app_dir = os.path.dirname(os.path.abspath(__file__))
        child_env = dict(os.environ)
        child_env["TOOL_NO_REEXEC"] = "1"
        local_bin = os.path.join(app_dir, "bin")
        if os.path.isdir(local_bin) and local_bin.lower() not in child_env.get("PATH", "").lower():
            child_env["PATH"] = local_bin + os.pathsep + child_env.get("PATH", "")
        subprocess.Popen(
            [target_exe, os.path.abspath(__file__), *sys.argv[1:]],
            cwd=app_dir,
            env=child_env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        sys.exit(0)
    except Exception:
        pass


if __name__ == "__main__":
    _reexec_in_venv_if_needed()

import updater
import yt_auth
from core import (
    DEFAULT_INTERMISSION_IMAGE,
    MERGE_STYLE_DISPLAY_NAMES,
    MERGE_STYLE_FILE_TAGS,
    DownloadConfig,
    IntermissionConfig,
    ShortVideo,
    VideoTransformConfig,
    build_per_channel_compilations,
    build_timed_compilation,
    cancel_active_ffmpeg_processes,
    check_ffmpeg,
    cleanup_all_downloads_cache,
    cleanup_downloaded_videos,
    clear_exhausted_channels,
    clear_used_video_history,
    delete_channel_config,
    detect_nvenc_support,
    expand_merge_styles,
    format_mmss,
    get_channel_config,
    group_videos_by_channel,
    load_app_settings,
    load_channel_configs,
    load_exhausted_channels,
    load_saved_channels,
    load_used_video_ids,
    mark_videos_as_used,
    normalize_channel_shorts_url,
    normalize_merge_style,
    normalize_output_dir,
    prune_channel_configs,
    recommend_worker_count,
    resolve_safe_output_dir,
    sanitize_filename,
    save_app_settings,
    save_channels_list,
    scan_channels_shorts,
    set_channel_config,
)


def _count_active_and_stale_configs(
    raw_channels: List[str],
    saved_cfgs: Dict[str, Any],
) -> Tuple[int, int]:
    """Đếm số cấu hình riêng khớp với danh sách kênh hiện tại và số cấu hình kênh cũ không còn dùng."""
    active_keys = set()
    for raw in raw_channels or []:
        norm = normalize_channel_shorts_url(raw)
        if norm:
            active_keys.add(norm.lower())
    active_cnt = sum(1 for k in (saved_cfgs or {}) if str(k).strip().lower() in active_keys)
    stale_cnt = len(saved_cfgs or {}) - active_cnt
    return active_cnt, max(0, stale_cnt)


def _enable_windows_dpi_awareness(
    shcore: Any = None,
    user32: Any = None,
    platform_name: Optional[str] = None,
) -> bool:
    """Bật DPI Awareness trên Windows để giao diện Tkinter sắc nét, không bị Windows phóng đại quá khổ trên laptop 125%/150%."""
    if (platform_name or os.name) != "nt":
        return False
    try:
        sh = shcore if shcore is not None else ctypes.windll.shcore
        sh.SetProcessDpiAwareness(1)  # PROCESS_SYSTEM_DPI_AWARE
        return True
    except Exception:
        try:
            u32 = user32 if user32 is not None else ctypes.windll.user32
            u32.SetProcessDPIAware()
            return True
        except Exception:
            return False


def _compute_window_bounds(
    screen_w: int,
    screen_h: int,
    pref_w: int = 1120,
    pref_h: int = 860,
    min_w: int = 640,
    min_h: int = 480,
) -> Tuple[int, int, int, int, int, int]:
    """Tính kích thước, vị trí căn giữa và minsize an toàn vừa khít mọi màn hình laptop/PC."""
    sw = max(640, int(screen_w or 1280))
    sh = max(480, int(screen_h or 720))
    max_w = max(480, sw - 48)
    max_h = max(360, sh - 80)
    w = min(int(pref_w), max_w)
    h = min(int(pref_h), max_h)
    eff_min_w = min(int(min_w), w)
    eff_min_h = min(int(min_h), h)
    x = max(0, (sw - w) // 2)
    y = max(0, (sh - h - 30) // 2)
    return w, h, x, y, eff_min_w, eff_min_h


def _apply_adaptive_geometry(
    win: tk.Misc,
    pref_w: int,
    pref_h: int,
    min_w: int = 640,
    min_h: int = 480,
) -> Tuple[int, int]:
    sw = win.winfo_screenwidth()
    sh = win.winfo_screenheight()
    w, h, x, y, eff_min_w, eff_min_h = _compute_window_bounds(
        screen_w=sw, screen_h=sh, pref_w=pref_w, pref_h=pref_h, min_w=min_w, min_h=min_h
    )
    win.geometry(f"{w}x{h}+{x}+{y}")
    win.minsize(eff_min_w, eff_min_h)
    return w, h


class ShortsCompilerApp:
    def __init__(self, root: tk.Tk, base_dir: str = ""):
        self.root = root
        self.root.title("YouTube Channel Shorts Compiler — Quét Kênh >= 1M View & Ghép 60p Tự Động")
        _apply_adaptive_geometry(self.root, pref_w=1120, pref_h=860, min_w=640, min_h=480)
        self.root.resizable(True, True)

        self.base_dir = base_dir or os.path.dirname(os.path.abspath(__file__))
        self._local_version = updater.load_local_version_info(self.base_dir)["version"]
        self._is_publisher = updater.is_publisher_machine(self.base_dir)
        self._update_busy = False
        self.root.title(
            f"YouTube Channel Shorts Compiler v{self._local_version} — Quét Kênh >= 1M View & Ghép 60p Tự Động"
        )
        self.default_output_dir = os.path.join(self.base_dir, "output")
        os.makedirs(self.default_output_dir, exist_ok=True)
        saved_settings = load_app_settings(self.base_dir)
        self._saved_settings = saved_settings
        self.initial_output_dir = resolve_safe_output_dir(
            saved_settings.get("output_dir", ""), self.default_output_dir
        )
        self.current_output_dir = self.initial_output_dir
        self.current_filename = (
            str(saved_settings.get("filename", "shorts_60p_tong_hop") or "shorts_60p_tong_hop").strip()
            or "shorts_60p_tong_hop"
        )
        self.nvenc_available = detect_nvenc_support()
        default_workers = recommend_worker_count(self.nvenc_available)
        saved_workers = str(saved_settings.get("workers", default_workers)).strip()
        self.initial_workers = saved_workers if saved_workers in {"1", "2", "3", "4", "6", "8"} else default_workers
        if "use_gpu" in saved_settings:
            self.initial_use_gpu = bool(saved_settings.get("use_gpu")) and self.nvenc_available
        else:
            self.initial_use_gpu = self.nvenc_available
        self.initial_split_by_channel = bool(saved_settings.get("split_by_channel", True))
        self.layout_map = {
            "Dọc 9:16 - Chuẩn Shorts/TikTok (1080x1920)": "9:16",
            "Ngang 16:9 - Nền mờ chuyên nghiệp (1920x1080)": "16:9_blur",
            "Ngang 16:9 - Viền đen (1920x1080)": "16:9_black",
        }
        inv_layout_map = {v: k for k, v in self.layout_map.items()}
        saved_layout_code = str(saved_settings.get("layout", "9:16") or "9:16").strip()
        self.initial_layout_label = inv_layout_map.get(saved_layout_code, list(self.layout_map.keys())[0])
        self.merge_style_map = {label: code for code, label in MERGE_STYLE_DISPLAY_NAMES.items()}
        self.inv_merge_style_map = dict(MERGE_STYLE_DISPLAY_NAMES)
        saved_ms_code = normalize_merge_style(saved_settings.get("merge_style", "default"))
        self.initial_merge_style_label = self.inv_merge_style_map.get(
            saved_ms_code, list(self.merge_style_map.keys())[0]
        )
        self.cookies_mode_map = {
            "Tài khoản đã đăng nhập": "account",
            "Không dùng": "none",
            "File cookies.txt": "file",
            "Trình duyệt Chrome": "chrome",
            "Trình duyệt Edge": "edge",
            "Trình duyệt Firefox": "firefox",
            "Trình duyệt Brave": "brave",
        }
        inv_ck_map = {v: k for k, v in self.cookies_mode_map.items()}
        saved_ck_mode = str(saved_settings.get("cookies_mode", "none")).strip().lower()
        self.initial_cookies_mode_label = inv_ck_map.get(saved_ck_mode, "Không dùng")
        self._auth_busy = False
        self.initial_cookies_file = str(saved_settings.get("cookies_file", "") or "")
        self.initial_dl_delay = str(saved_settings.get("download_delay_sec", "1.5") or "1.5")
        self._rate_limit_notified = False
        self._autosave_after_id = None

        self.videos: List[ShortVideo] = []
        self.last_scan_summary: dict = {}
        self.is_running = False
        self.is_paused = False
        self.stop_flag = False
        self.resume_event = threading.Event()
        self.resume_event.set()

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        if not check_ffmpeg():
            self.log("[CẢNH BÁO] Không tìm thấy FFmpeg trong PATH. Cần cài FFmpeg để ghép video.")

        self.root.after(2000, self._check_update_silently)

    def _build_ui(self):
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except Exception:
            pass

        compact_screen = self.root.winfo_screenheight() < 820

        # Khung cuộn thích ứng (PC màn to tự giãn đầy không thừa thanh cuộn; laptop màn nhỏ kéo thu nhỏ & cuộn mượt)
        scroll_shell = ttk.Frame(self.root)
        scroll_shell.pack(fill=tk.BOTH, expand=True)
        scroll_shell.rowconfigure(0, weight=1)
        scroll_shell.columnconfigure(0, weight=1)

        self._main_canvas = tk.Canvas(scroll_shell, highlightthickness=0, borderwidth=0)
        self._v_scroll = ttk.Scrollbar(scroll_shell, orient="vertical", command=self._main_canvas.yview)
        self._h_scroll = ttk.Scrollbar(scroll_shell, orient="horizontal", command=self._main_canvas.xview)
        self._main_canvas.configure(
            yscrollcommand=self._v_scroll.set,
            xscrollcommand=self._h_scroll.set,
        )

        self._main_canvas.grid(row=0, column=0, sticky="nsew")
        self._v_scroll.grid(row=0, column=1, sticky="ns")
        self._h_scroll.grid(row=1, column=0, sticky="ew")

        main_frame = ttk.Frame(self._main_canvas, padding=10 if compact_screen else 12)
        self._main_canvas_win = self._main_canvas.create_window((0, 0), window=main_frame, anchor="nw")

        def _sync_scroll_layout(_evt=None):
            cw = max(1, self._main_canvas.winfo_width())
            ch = max(1, self._main_canvas.winfo_height())
            if cw > 50:
                wrap_targets = (
                    ("lbl_channel_alert", max(380, cw - 64)),
                    ("lbl_update_status", max(200, cw - 420)),
                    ("lbl_yt_acct_status", max(200, cw - 480)),
                    ("lbl_status", max(240, cw - 360)),
                )
                for attr_name, target_wrap in wrap_targets:
                    lbl = getattr(self, attr_name, None)
                    if lbl is not None:
                        try:
                            cur_wrap = int(str(lbl.cget("wraplength") or "0") or 0)
                            if abs(cur_wrap - target_wrap) > 8:
                                lbl.configure(wraplength=target_wrap)
                        except Exception:
                            pass
            req_w = max(1, main_frame.winfo_reqwidth())
            req_h = max(1, main_frame.winfo_reqheight())
            target_w = max(cw, req_w)
            target_h = max(ch, req_h)
            self._main_canvas.itemconfigure(self._main_canvas_win, width=target_w, height=target_h)
            self._main_canvas.configure(scrollregion=(0, 0, target_w, target_h))
            if req_h > ch + 2:
                self._v_scroll.grid()
            else:
                self._v_scroll.grid_remove()
            if req_w > cw + 2:
                self._h_scroll.grid()
            else:
                self._h_scroll.grid_remove()

        def _on_mousewheel(evt):
            try:
                if not evt.widget or evt.widget.winfo_toplevel() is not self.root:
                    return
                w_cls = evt.widget.winfo_class()
                if w_cls in ("Text", "Treeview", "Listbox", "TCombobox"):
                    return
                if main_frame.winfo_reqheight() > self._main_canvas.winfo_height() + 2:
                    if evt.delta:
                        if abs(evt.delta) >= 120:
                            delta = int(-1 * (evt.delta / 120))
                        else:
                            delta = -1 if evt.delta > 0 else 1
                        if delta != 0:
                            self._main_canvas.yview_scroll(delta, "units")
            except Exception:
                pass

        main_frame.bind("<Configure>", _sync_scroll_layout)
        self._main_canvas.bind("<Configure>", _sync_scroll_layout)
        self.root.bind_all("<MouseWheel>", _on_mousewheel)

        # --- THANH PHIÊN BẢN & CẬP NHẬT GITHUB ---
        top_bar = ttk.Frame(main_frame)
        top_bar.pack(fill=tk.X, pady=(0, 6))

        self.version_lbl_var = tk.StringVar(value=f"Phiên bản: v{self._local_version}")
        ttk.Label(top_bar, textvariable=self.version_lbl_var, font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)

        self.update_status_var = tk.StringVar(value="")
        self.lbl_update_status = tk.Label(
            top_bar,
            textvariable=self.update_status_var,
            fg="#475569",
            font=("Segoe UI", 9),
            anchor="w",
        )
        self.lbl_update_status.pack(side=tk.LEFT, padx=(10, 0), fill=tk.X, expand=True)

        if self._is_publisher:
            self.btn_publish_github = ttk.Button(
                top_bar,
                text="⬆ Đẩy lên GitHub",
                command=self.on_open_publish_dialog,
            )
            self.btn_publish_github.pack(side=tk.RIGHT, padx=(6, 0))

        self.btn_check_update = ttk.Button(
            top_bar,
            text="🔄 Cập nhật Tool",
            command=self.on_check_and_update,
        )
        self.btn_check_update.pack(side=tk.RIGHT)

        # --- 1. DANH SÁCH KÊNH YOUTUBE ---
        ch_frame = ttk.LabelFrame(
            main_frame,
            text="1. Dán danh sách kênh YouTube (mỗi dòng 1 link kênh hoặc @handle, VD: https://www.youtube.com/@TenKenh)",
            padding=10,
        )
        ch_frame.pack(fill=tk.X, pady=(0, 8))

        self.channels_text = scrolledtext.ScrolledText(
            ch_frame, height=3 if compact_screen else 4, font=("Consolas", 9)
        )
        self.channels_text.pack(fill=tk.X, pady=(0, 8))

        saved = load_saved_channels(self.base_dir)
        if saved:
            self.channels_text.insert("1.0", saved)
        self.channels_text.bind("<KeyRelease>", lambda _e: self._refresh_channel_configs_btn())
        self.channels_text.bind("<FocusOut>", lambda _e: self._refresh_channel_configs_btn())

        s = self._saved_settings
        row2 = ttk.Frame(ch_frame)
        row2.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(row2, text="View tối thiểu:").pack(side=tk.LEFT)
        self.min_views_var = tk.StringVar(value=str(s.get("min_views", "1000000") or "1000000"))
        ttk.Entry(row2, textvariable=self.min_views_var, width=11).pack(side=tk.LEFT, padx=(5, 12))

        ttk.Label(row2, text="Tổng thời lượng (phút):").pack(side=tk.LEFT)
        self.target_min_var = tk.StringVar(value=str(s.get("target_min", "60") or "60"))
        ttk.Entry(row2, textvariable=self.target_min_var, width=5).pack(side=tk.LEFT, padx=(4, 12))

        ttk.Label(row2, text="Số video xuất:").pack(side=tk.LEFT)
        self.num_videos_var = tk.StringVar(value=str(s.get("num_videos", "1") or "1"))
        ttk.Entry(row2, textvariable=self.num_videos_var, width=4).pack(side=tk.LEFT, padx=(4, 12))

        ttk.Label(row2, text="Quét tối đa/kênh:").pack(side=tk.LEFT)
        self.max_per_ch_var = tk.StringVar(value=str(s.get("max_per_ch", "300") or "300"))
        ttk.Entry(row2, textvariable=self.max_per_ch_var, width=5).pack(side=tk.LEFT, padx=(4, 14))

        self.skip_used_var = tk.BooleanVar(value=bool(s.get("skip_used", True)))
        self.chk_skip_used = ttk.Checkbutton(
            row2,
            text=self._format_skip_used_label(),
            variable=self.skip_used_var,
        )
        self.chk_skip_used.pack(side=tk.LEFT)

        row3 = ttk.Frame(ch_frame)
        row3.pack(fill=tk.X)

        self.btn_channel_configs = ttk.Button(
            row3,
            text=self._format_channel_configs_btn_label(),
            command=self.on_show_channel_configs_dialog,
        )
        self.btn_channel_configs.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_view_exhausted = ttk.Button(
            row3,
            text=self._format_exhausted_btn_label(),
            command=self.on_show_exhausted_dialog,
        )
        self.btn_view_exhausted.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row3, text="🗑 Xóa lịch sử", command=self.on_clear_history).pack(side=tk.LEFT, padx=(0, 6))

        self.btn_search = ttk.Button(row3, text="🔍 Quét kênh trước", command=self.on_scan_channels)
        self.btn_search.pack(side=tk.RIGHT)

        # Dòng cảnh báo nổi bật báo ngay kênh nào đã hết / link nào lỗi
        self.channel_alert_var = tk.StringVar(value="")
        self.lbl_channel_alert = tk.Label(
            ch_frame,
            textvariable=self.channel_alert_var,
            fg="#b91c1c",
            anchor="w",
            justify=tk.LEFT,
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_channel_alert.pack(fill=tk.X, pady=(6, 0))

        # --- 2. CẤU HÌNH PHỦ ẢNH (CHE 100% HÌNH, GIỮ NGUYÊN TIẾNG) THEO LỊCH ---
        img_frame = ttk.LabelFrame(
            main_frame,
            text="2. Phủ ảnh 'Follow to unlock' lên video (Mặc định: che 100% hình, giữ nguyên tiếng | 20p đầu mỗi 2p phủ 5s | Sau 20p mỗi 5p phủ 8s)",
            padding=10,
        )
        img_frame.pack(fill=tk.X, pady=(0, 8))

        irow1 = ttk.Frame(img_frame)
        irow1.pack(fill=tk.X, pady=(0, 6))

        self.enable_img_var = tk.BooleanVar(value=bool(s.get("enable_img", True)))
        ttk.Checkbutton(irow1, text="Bật lớp phủ ảnh", variable=self.enable_img_var).pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(irow1, text="Độ phủ (%):").pack(side=tk.LEFT)
        self.opacity_var = tk.StringVar(value=str(s.get("opacity", "100") or "100"))
        ttk.Entry(irow1, textvariable=self.opacity_var, width=5).pack(side=tk.LEFT, padx=(4, 12))

        ttk.Label(irow1, text="File ảnh:").pack(side=tk.LEFT)
        saved_img = str(s.get("img_path", "") or "").strip()
        initial_img_path = (
            os.path.normpath(saved_img)
            if (saved_img and os.path.isfile(saved_img))
            else DEFAULT_INTERMISSION_IMAGE
        )
        self.img_path_var = tk.StringVar(value=initial_img_path)
        ttk.Entry(irow1, textvariable=self.img_path_var, width=48).pack(side=tk.LEFT, padx=(6, 6), fill=tk.X, expand=True)
        ttk.Button(irow1, text="Đổi ảnh...", command=self.on_browse_image).pack(side=tk.LEFT)

        irow2 = ttk.Frame(img_frame)
        irow2.pack(fill=tk.X)

        ttk.Label(irow2, text="Giai đoạn 1 (trong").pack(side=tk.LEFT)
        self.p1_end_var = tk.StringVar(value=str(s.get("p1_end", "20") or "20"))
        ttk.Entry(irow2, textvariable=self.p1_end_var, width=5).pack(side=tk.LEFT, padx=3)
        ttk.Label(irow2, text="phút đầu): mỗi").pack(side=tk.LEFT)
        self.p1_every_var = tk.StringVar(value=str(s.get("p1_every", "2") or "2"))
        ttk.Entry(irow2, textvariable=self.p1_every_var, width=5).pack(side=tk.LEFT, padx=3)
        ttk.Label(irow2, text="phút phủ").pack(side=tk.LEFT)
        self.p1_sec_var = tk.StringVar(value=str(s.get("p1_sec", "5") or "5"))
        ttk.Entry(irow2, textvariable=self.p1_sec_var, width=5).pack(side=tk.LEFT, padx=3)
        ttk.Label(irow2, text="giây   |   Sau đó: mỗi").pack(side=tk.LEFT)
        self.p2_every_var = tk.StringVar(value=str(s.get("p2_every", "5") or "5"))
        ttk.Entry(irow2, textvariable=self.p2_every_var, width=5).pack(side=tk.LEFT, padx=3)
        ttk.Label(irow2, text="phút phủ").pack(side=tk.LEFT)
        self.p2_sec_var = tk.StringVar(value=str(s.get("p2_sec", "8") or "8"))
        ttk.Entry(irow2, textvariable=self.p2_sec_var, width=5).pack(side=tk.LEFT, padx=3)
        ttk.Label(irow2, text="giây đến hết.").pack(side=tk.LEFT)

        # --- 3. CẤU HÌNH XUẤT VIDEO ---
        export_frame = ttk.LabelFrame(main_frame, text="3. Cấu hình xuất video", padding=10)
        export_frame.pack(fill=tk.X, pady=(0, 8))

        erow1 = ttk.Frame(export_frame)
        erow1.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(erow1, text="Định dạng:").pack(side=tk.LEFT)
        self.layout_var = tk.StringVar(value=self.initial_layout_label)
        ttk.Combobox(
            erow1,
            textvariable=self.layout_var,
            values=list(self.layout_map.keys()),
            state="readonly",
            width=36,
        ).pack(side=tk.LEFT, padx=(6, 10))

        ttk.Label(erow1, text="FPS:").pack(side=tk.LEFT)
        saved_fps = str(s.get("fps", "30") or "30").strip()
        self.fps_var = tk.StringVar(value=saved_fps if saved_fps in {"30", "60"} else "30")
        ttk.Combobox(erow1, textvariable=self.fps_var, values=["30", "60"], state="readonly", width=4).pack(
            side=tk.LEFT, padx=(4, 10)
        )

        ttk.Label(erow1, text="Luồng:").pack(side=tk.LEFT)
        self.workers_var = tk.StringVar(value=self.initial_workers)
        ttk.Combobox(
            erow1,
            textvariable=self.workers_var,
            values=["1", "2", "3", "4", "6", "8"],
            state="readonly",
            width=3,
        ).pack(side=tk.LEFT, padx=(4, 10))

        self.use_gpu_var = tk.BooleanVar(value=self.initial_use_gpu)
        gpu_label = "⚡ GPU NVENC" if self.nvenc_available else "GPU NVENC (không hỗ trợ)"
        self.chk_use_gpu = ttk.Checkbutton(
            erow1,
            text=gpu_label,
            variable=self.use_gpu_var,
            state=tk.NORMAL if self.nvenc_available else tk.DISABLED,
        )
        self.chk_use_gpu.pack(side=tk.LEFT, padx=(0, 10))

        self.loudnorm_var = tk.BooleanVar(value=bool(s.get("loudnorm", True)))
        ttk.Checkbutton(erow1, text="Cân bằng âm lượng", variable=self.loudnorm_var).pack(side=tk.LEFT, padx=(0, 10))

        self.split_by_channel_var = tk.BooleanVar(value=self.initial_split_by_channel)
        ttk.Checkbutton(
            erow1,
            text="Tách riêng từng kênh (1 kênh/luồng)",
            variable=self.split_by_channel_var,
        ).pack(side=tk.LEFT)

        erow2 = ttk.Frame(export_frame)
        erow2.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(erow2, text="Thư mục lưu:").pack(side=tk.LEFT)
        self.out_dir_var = tk.StringVar(value=self.initial_output_dir)
        self.out_dir_var.trace_add("write", self._on_out_dir_changed)
        ttk.Entry(erow2, textvariable=self.out_dir_var, width=42).pack(side=tk.LEFT, padx=(6, 6), fill=tk.X, expand=True)
        ttk.Button(erow2, text="Chọn...", command=self.on_browse_dir).pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(erow2, text="Tên file:").pack(side=tk.LEFT)
        self.filename_var = tk.StringVar(value=self.current_filename)
        self.filename_var.trace_add("write", self._on_filename_changed)
        ttk.Entry(erow2, textvariable=self.filename_var, width=20).pack(side=tk.LEFT, padx=(6, 12))

        ttk.Label(erow2, text="Kiểu ghép:").pack(side=tk.LEFT)
        self.merge_style_var = tk.StringVar(value=self.initial_merge_style_label)
        ttk.Combobox(
            erow2,
            textvariable=self.merge_style_var,
            values=list(self.merge_style_map.keys()),
            state="readonly",
            width=33,
        ).pack(side=tk.LEFT, padx=(6, 0))

        erow3 = ttk.Frame(export_frame)
        erow3.pack(fill=tk.X, pady=(0, 6))

        self.enable_fx_var = tk.BooleanVar(value=bool(s.get("enable_fx", True)))
        ttk.Checkbutton(erow3, text="Bật biến đổi video:", variable=self.enable_fx_var).pack(side=tk.LEFT, padx=(0, 10))

        ttk.Label(erow3, text="Tốc độ (x):").pack(side=tk.LEFT)
        self.speed_var = tk.StringVar(value=str(s.get("speed", "1.05") or "1.05"))
        ttk.Entry(erow3, textvariable=self.speed_var, width=6).pack(side=tk.LEFT, padx=(4, 12))

        ttk.Label(erow3, text="Zoom (%):").pack(side=tk.LEFT)
        self.zoom_var = tk.StringVar(value=str(s.get("zoom", "103") or "103"))
        ttk.Entry(erow3, textvariable=self.zoom_var, width=6).pack(side=tk.LEFT, padx=(4, 12))

        ttk.Label(erow3, text="Màu gốc:").pack(side=tk.LEFT)
        self.color_base_var = tk.StringVar(value=str(s.get("color_base", "1.03") or "1.03"))
        ttk.Entry(erow3, textvariable=self.color_base_var, width=6).pack(side=tk.LEFT, padx=(4, 12))

        self.random_color_var = tk.BooleanVar(value=bool(s.get("random_color", True)))
        ttk.Checkbutton(erow3, text="Màu ngẫu nhiên nhẹ từng clip", variable=self.random_color_var).pack(
            side=tk.LEFT, padx=(0, 12)
        )

        self.alt_flip_var = tk.BooleanVar(value=bool(s.get("alt_flip", True)))
        ttk.Checkbutton(erow3, text="Lật ngang xen kẽ", variable=self.alt_flip_var).pack(side=tk.LEFT)

        erow4 = ttk.Frame(export_frame)
        erow4.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(erow4, text="Cookies YouTube:").pack(side=tk.LEFT)
        self.cookies_mode_var = tk.StringVar(value=self.initial_cookies_mode_label)
        ttk.Combobox(
            erow4,
            textvariable=self.cookies_mode_var,
            values=list(self.cookies_mode_map.keys()),
            state="readonly",
            width=22,
        ).pack(side=tk.LEFT, padx=(5, 10))

        ttk.Label(erow4, text="File cookies.txt:").pack(side=tk.LEFT)
        self.cookies_file_var = tk.StringVar(value=self.initial_cookies_file)
        ttk.Entry(erow4, textvariable=self.cookies_file_var, width=28).pack(
            side=tk.LEFT, padx=(5, 6), fill=tk.X, expand=True
        )
        ttk.Button(erow4, text="Chọn...", command=self.on_browse_cookies_file).pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(erow4, text="Giãn cách tải (s):").pack(side=tk.LEFT)
        self.dl_delay_var = tk.StringVar(value=self.initial_dl_delay)
        ttk.Entry(erow4, textvariable=self.dl_delay_var, width=5).pack(side=tk.LEFT, padx=(4, 0))

        erow5 = ttk.Frame(export_frame)
        erow5.pack(fill=tk.X)

        self.btn_yt_login = ttk.Button(
            erow5,
            text="🔑 Đăng nhập YouTube",
            command=self.on_login_youtube_account,
        )
        self.btn_yt_login.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_yt_refresh = ttk.Button(
            erow5,
            text="🔄 Làm mới phiên",
            command=self.on_refresh_youtube_session,
        )
        self.btn_yt_refresh.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_yt_logout = ttk.Button(
            erow5,
            text="🚪 Đăng xuất",
            command=self.on_logout_youtube_account,
        )
        self.btn_yt_logout.pack(side=tk.LEFT, padx=(0, 12))

        self.yt_acct_status_var = tk.StringVar(value="")
        self.lbl_yt_acct_status = tk.Label(
            erow5,
            textvariable=self.yt_acct_status_var,
            fg="#475569",
            anchor="w",
            font=("Segoe UI", 9),
        )
        self.lbl_yt_acct_status.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._refresh_account_status_label()

        # --- 4. DANH SÁCH SHORTS QUÉT ĐƯỢC TỪ CÁC KÊNH ---
        list_frame = ttk.LabelFrame(
            main_frame,
            text="4. Danh sách Shorts >= 1M view quét được từ các kênh (Nhấp đúp để Chọn / Bỏ chọn)",
            padding=8,
        )
        list_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        cols = ("stt", "sel", "views", "channel", "title")
        self.tree = ttk.Treeview(
            list_frame, columns=cols, show="headings", height=6 if compact_screen else 8
        )
        self.tree.heading("stt", text="#")
        self.tree.heading("sel", text="Chọn")
        self.tree.heading("views", text="Lượt xem")
        self.tree.heading("channel", text="Kênh")
        self.tree.heading("title", text="Tiêu đề")

        self.tree.column("stt", width=42, anchor=tk.CENTER)
        self.tree.column("sel", width=55, anchor=tk.CENTER)
        self.tree.column("views", width=95, anchor=tk.E)
        self.tree.column("channel", width=180, anchor=tk.W)
        self.tree.column("title", width=560, anchor=tk.W)

        vsb = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<Double-1>", self.on_toggle_row)

        # Thanh nút hành động
        action_frame = ttk.Frame(main_frame)
        action_frame.pack(fill=tk.X, pady=(0, 8))

        ttk.Button(action_frame, text="Chọn tất cả", command=lambda: self._set_all_selected(True)).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(action_frame, text="Bỏ chọn tất cả", command=lambda: self._set_all_selected(False)).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Button(action_frame, text="📂 Mở thư mục output", command=self.on_open_output_dir).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(action_frame, text="🧹 Dọn cache tải", command=self.on_clear_downloads_cache).pack(
            side=tk.LEFT, padx=(0, 10)
        )
        self.auto_cleanup_dl_var = tk.BooleanVar(value=bool(s.get("auto_cleanup_downloads", True)))
        ttk.Checkbutton(
            action_frame,
            text="🗑 Tự xóa clip nguồn khi xong",
            variable=self.auto_cleanup_dl_var,
        ).pack(side=tk.LEFT)

        self.btn_stop = ttk.Button(action_frame, text="⏹ Dừng hẳn", command=self.on_stop, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.RIGHT, padx=(6, 0))

        self.btn_pause = ttk.Button(action_frame, text="⏸ Tạm dừng", command=self.on_toggle_pause, state=tk.DISABLED)
        self.btn_pause.pack(side=tk.RIGHT, padx=(6, 0))

        self.btn_merge = ttk.Button(action_frame, text="🎬 Ghép từ danh sách trên", command=self.on_build_selected)
        self.btn_merge.pack(side=tk.RIGHT, padx=(6, 0))

        self.btn_auto = ttk.Button(
            action_frame,
            text="⚡ TỰ ĐỘNG 1 CHẠM (Quét kênh + Tải + Ghép + Phủ ảnh)",
            command=self.on_auto_all,
        )
        self.btn_auto.pack(side=tk.RIGHT)

        # --- 5. TIẾN TRÌNH & NHẬT KÝ ---
        prog_frame = ttk.Frame(main_frame)
        prog_frame.pack(fill=tk.X, pady=(0, 6))

        self.status_var = tk.StringVar(value="Sẵn sàng. Dán link các kênh YouTube vào ô số 1 rồi bấm Tự động 1 chạm.")
        self.lbl_status = ttk.Label(prog_frame, textvariable=self.status_var)
        self.lbl_status.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.progress = ttk.Progressbar(prog_frame, mode="determinate", length=320)
        self.progress.pack(side=tk.RIGHT)

        log_frame = ttk.LabelFrame(main_frame, text="Nhật ký hoạt động", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=False)

        self.log_text = scrolledtext.ScrolledText(
            log_frame, height=5 if compact_screen else 8, state=tk.DISABLED, font=("Consolas", 9)
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

        # Tự động lưu mọi thiết lập sau 400ms mỗi khi người dùng thay đổi bất kỳ ô/checkbox nào
        for _v in (
            self.min_views_var,
            self.target_min_var,
            self.num_videos_var,
            self.max_per_ch_var,
            self.skip_used_var,
            self.enable_img_var,
            self.opacity_var,
            self.img_path_var,
            self.p1_end_var,
            self.p1_every_var,
            self.p1_sec_var,
            self.p2_every_var,
            self.p2_sec_var,
            self.layout_var,
            self.fps_var,
            self.workers_var,
            self.use_gpu_var,
            self.loudnorm_var,
            self.split_by_channel_var,
            self.out_dir_var,
            self.filename_var,
            self.merge_style_var,
            self.enable_fx_var,
            self.speed_var,
            self.zoom_var,
            self.color_base_var,
            self.random_color_var,
            self.alt_flip_var,
            self.cookies_mode_var,
            self.cookies_file_var,
            self.dl_delay_var,
            self.auto_cleanup_dl_var,
        ):
            _v.trace_add("write", self._schedule_autosave)

    # --- Helpers ---
    def _get_channel_inputs(self) -> List[str]:
        raw_text = self.channels_text.get("1.0", tk.END).strip()
        if raw_text:
            save_channels_list(self.base_dir, raw_text)
        items = [x.strip() for x in re.split(r"[\r\n,;]+", raw_text) if x.strip()]
        return items

    def _format_skip_used_label(self) -> str:
        vid_count = len(load_used_video_ids(self.base_dir))
        ch_count = len(load_exhausted_channels(self.base_dir))
        return f"Bỏ qua đã lấy ({vid_count} vid | {ch_count} kênh hết)"

    def _format_exhausted_btn_label(self) -> str:
        ch_count = len(load_exhausted_channels(self.base_dir))
        return f"📋 Kênh hết ({ch_count})"

    def _get_current_channel_inputs_no_save(self) -> List[str]:
        if hasattr(self, "channels_text"):
            raw_text = self.channels_text.get("1.0", tk.END).strip()
        else:
            raw_text = load_saved_channels(self.base_dir)
        return [x.strip() for x in re.split(r"[\r\n,;]+", raw_text) if x.strip()]

    def _format_channel_configs_btn_label(self) -> str:
        active_cnt, _stale_cnt = _count_active_and_stale_configs(
            self._get_current_channel_inputs_no_save(),
            load_channel_configs(self.base_dir),
        )
        return f"⚙ Cấu hình kênh ({active_cnt})"

    def _refresh_channel_configs_btn(self):
        def _upd():
            self.btn_channel_configs.configure(text=self._format_channel_configs_btn_label())

        if threading.current_thread() is threading.main_thread():
            _upd()
        else:
            self.root.after(0, _upd)

    def _get_per_channel_min_views(self) -> dict:
        cfgs = load_channel_configs(self.base_dir)
        out = {}
        for k, cfg in cfgs.items():
            if cfg.get("min_views") is not None:
                try:
                    out[k] = int(cfg["min_views"])
                except (ValueError, TypeError):
                    pass
        return out

    def on_show_channel_configs_dialog(self):
        raw_channels = self._get_channel_inputs()
        saved_cfgs = load_channel_configs(self.base_dir)

        active_urls: List[str] = []
        active_seen: set = set()
        for raw in raw_channels:
            norm = normalize_channel_shorts_url(raw)
            if norm and norm.lower() not in active_seen:
                active_seen.add(norm.lower())
                active_urls.append(norm)

        if not active_urls and not saved_cfgs:
            messagebox.showwarning(
                "Chưa có kênh",
                "Vui lòng dán ít nhất 1 link kênh YouTube vào ô số 1 trước khi mở Cấu hình từng kênh.",
            )
            return

        win = tk.Toplevel(self.root)
        win.title("Cấu hình riêng cho từng kênh")
        _apply_adaptive_geometry(win, pref_w=920, pref_h=500, min_w=640, min_h=400)
        win.transient(self.root)
        win.grab_set()

        outer = ttk.Frame(win, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            outer,
            text="Chọn kênh bên trái để thiết lập thông số riêng (ô nào để trống sẽ tự dùng cấu hình chung trên màn hình chính):",
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w", pady=(0, 8))

        body = ttk.Frame(outer)
        body.pack(fill=tk.BOTH, expand=True)

        # Cột trái: danh sách kênh
        left = ttk.LabelFrame(body, text="Danh sách kênh", padding=6)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=False, padx=(0, 10))

        lb = tk.Listbox(left, width=38, height=16, font=("Consolas", 9), exportselection=False)
        lb_sb = ttk.Scrollbar(left, orient="vertical", command=lb.yview)
        lb.configure(yscrollcommand=lb_sb.set)
        lb.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        lb_sb.pack(side=tk.RIGHT, fill=tk.Y)

        # Cột phải: form 5 thông số riêng
        right = ttk.LabelFrame(body, text="Thông số riêng của kênh đang chọn", padding=12)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        cur_url_var = tk.StringVar(value="")
        ttk.Label(right, textvariable=cur_url_var, foreground="#1d4ed8", font=("Segoe UI", 9, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 10)
        )

        mv_var = tk.StringVar()
        tm_var = tk.StringVar()
        nv_var = tk.StringVar()
        dir_var = tk.StringVar()
        fn_var = tk.StringVar()
        default_ms_choice = "(Dùng mặc định chung)"
        ms_var = tk.StringVar(value=default_ms_choice)

        ttk.Label(right, text="View tối thiểu:").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Entry(right, textvariable=mv_var, width=18).grid(row=1, column=1, sticky="w", padx=(8, 6), pady=5)
        ttk.Label(right, text=f"(Mặc định: {self.min_views_var.get()})", foreground="#64748b").grid(
            row=1, column=2, sticky="w"
        )

        ttk.Label(right, text="Tổng thời lượng (phút):").grid(row=2, column=0, sticky="w", pady=5)
        ttk.Entry(right, textvariable=tm_var, width=18).grid(row=2, column=1, sticky="w", padx=(8, 6), pady=5)
        ttk.Label(right, text=f"(Mặc định: {self.target_min_var.get()} phút)", foreground="#64748b").grid(
            row=2, column=2, sticky="w"
        )

        ttk.Label(right, text="Số video xuất:").grid(row=3, column=0, sticky="w", pady=5)
        ttk.Entry(right, textvariable=nv_var, width=18).grid(row=3, column=1, sticky="w", padx=(8, 6), pady=5)
        ttk.Label(right, text=f"(Mặc định: {self.num_videos_var.get()} tập)", foreground="#64748b").grid(
            row=3, column=2, sticky="w"
        )

        ttk.Label(right, text="Thư mục lưu riêng:").grid(row=4, column=0, sticky="w", pady=5)
        ttk.Entry(right, textvariable=dir_var, width=42).grid(
            row=4, column=1, sticky="ew", padx=(8, 6), pady=5
        )

        def _browse_ch_dir():
            init_d = normalize_output_dir(dir_var.get(), self.current_output_dir)
            if not os.path.isdir(init_d):
                init_d = self.default_output_dir
            picked = filedialog.askdirectory(initialdir=init_d, parent=win)
            if picked:
                dir_var.set(os.path.normpath(picked))

        ttk.Button(right, text="Chọn...", command=_browse_ch_dir).grid(row=4, column=2, sticky="w", pady=5)

        ttk.Label(right, text="Tên file riêng:").grid(row=5, column=0, sticky="w", pady=5)
        ttk.Entry(right, textvariable=fn_var, width=42).grid(
            row=5, column=1, sticky="ew", padx=(8, 6), pady=5
        )
        ttk.Label(right, text="(Trống = tên chung + tên kênh)", foreground="#64748b").grid(
            row=5, column=2, sticky="w"
        )

        ttk.Label(right, text="Kiểu ghép riêng:").grid(row=6, column=0, sticky="w", pady=5)
        ttk.Combobox(
            right,
            textvariable=ms_var,
            values=[default_ms_choice] + list(self.merge_style_map.keys()),
            state="readonly",
            width=36,
        ).grid(row=6, column=1, sticky="ew", padx=(8, 6), pady=5)
        ttk.Label(right, text=f"(Mặc định: {self.merge_style_var.get()})", foreground="#64748b").grid(
            row=6, column=2, sticky="w"
        )

        status_lbl = tk.StringVar(value="")
        ttk.Label(right, textvariable=status_lbl, foreground="#15803d", font=("Segoe UI", 9, "italic")).grid(
            row=7, column=0, columnspan=3, sticky="w", pady=(10, 0)
        )
        right.columnconfigure(1, weight=1)

        show_stale_var = tk.BooleanVar(value=not bool(active_urls))
        channel_urls: List[str] = []

        def _short_label(url: str, has_cfg: bool, is_stale: bool) -> str:
            short = re.sub(r"^https?://(www\.)?youtube\.com/", "", url, flags=re.IGNORECASE)
            short = re.sub(r"/shorts$", "", short, flags=re.IGNORECASE)
            prefix = "⚙ " if has_cfg else "   "
            suffix = " [cũ]" if is_stale else ""
            return f"{prefix}{short}{suffix}"

        def _rebuild_displayed_urls() -> Tuple[Dict[str, Dict[str, Any]], int]:
            cfgs = load_channel_configs(self.base_dir)
            stale_urls: List[str] = []
            for k, cfg in cfgs.items():
                u = cfg.get("url") or k
                if u.lower() not in active_seen:
                    stale_urls.append(u)
            channel_urls.clear()
            channel_urls.extend(active_urls)
            if show_stale_var.get():
                channel_urls.extend(stale_urls)
            return cfgs, len(stale_urls)

        def _refresh_listbox(keep_idx: int = 0):
            cfgs, stale_cnt = _rebuild_displayed_urls()
            if stale_cnt > 0:
                chk_show_stale.configure(text=f"Hiện cả {stale_cnt} kênh cũ đã lưu", state=tk.NORMAL)
                btn_prune_stale.configure(text=f"🗑 Xóa {stale_cnt} kênh cũ", state=tk.NORMAL)
            else:
                chk_show_stale.configure(text="Không có cấu hình kênh cũ", state=tk.DISABLED)
                btn_prune_stale.configure(text="🗑 Xóa kênh cũ (0)", state=tk.DISABLED)

            lb.delete(0, tk.END)
            for u in channel_urls:
                lb.insert(tk.END, _short_label(u, u.lower() in cfgs, u.lower() not in active_seen))
            if channel_urls:
                idx = max(0, min(len(channel_urls) - 1, keep_idx))
                lb.selection_set(idx)
                lb.activate(idx)
                _load_selected(idx)
            else:
                cur_url_var.set("")
                mv_var.set("")
                tm_var.set("")
                nv_var.set("")
                dir_var.set("")
                fn_var.set("")
                ms_var.set(default_ms_choice)
                status_lbl.set("Chưa có kênh nào hiển thị.")

        def _load_selected(idx: int):
            if idx < 0 or idx >= len(channel_urls):
                return
            u = channel_urls[idx]
            ch_stats = ((self.last_scan_summary or {}).get("channel_stats") or {}).get(u.lower())
            if ch_stats:
                cur_url_var.set(
                    f"{u}   —   Vừa quét: {ch_stats['count']} clip (~{format_mmss(ch_stats['est_duration'])})"
                )
            else:
                cur_url_var.set(u)
            cfg = get_channel_config(self.base_dir, u) or {}
            mv_var.set("" if cfg.get("min_views") is None else str(cfg["min_views"]))
            tm_var.set("" if cfg.get("target_minutes") is None else str(cfg["target_minutes"]))
            nv_var.set("" if cfg.get("num_videos") is None else str(cfg["num_videos"]))
            dir_var.set(str(cfg.get("output_dir") or ""))
            fn_var.set(str(cfg.get("filename") or ""))
            saved_ms = str(cfg.get("merge_style") or "").strip().lower()
            ms_var.set(self.inv_merge_style_map.get(saved_ms, default_ms_choice))
            status_lbl.set("Đang dùng cấu hình RIÊNG cho kênh này." if cfg else "Đang dùng cấu hình MẶC ĐỊNH.")

        def _on_select(_evt=None):
            sel = lb.curselection()
            if sel:
                _load_selected(sel[0])

        lb.bind("<<ListboxSelect>>", _on_select)

        def _save_current():
            sel = lb.curselection()
            if not sel:
                return
            idx = sel[0]
            u = channel_urls[idx]
            picked_ms = self.merge_style_map.get(ms_var.get(), "")
            saved = set_channel_config(
                self.base_dir,
                u,
                {
                    "min_views": mv_var.get(),
                    "target_minutes": tm_var.get(),
                    "num_videos": nv_var.get(),
                    "output_dir": dir_var.get(),
                    "filename": fn_var.get(),
                    "merge_style": picked_ms,
                },
            )
            self._refresh_channel_configs_btn()
            _refresh_listbox(idx)
            status_lbl.set(
                "✅ Đã lưu cấu hình riêng cho kênh này!" if saved else "↩ Tất cả ô trống — đã đặt kênh về mặc định."
            )

        def _reset_current():
            sel = lb.curselection()
            if not sel:
                return
            idx = sel[0]
            delete_channel_config(self.base_dir, channel_urls[idx])
            self._refresh_channel_configs_btn()
            _refresh_listbox(idx)
            status_lbl.set("↩ Đã đặt kênh này về cấu hình mặc định.")

        def _prune_stale():
            removed = prune_channel_configs(self.base_dir, raw_channels)
            self._refresh_channel_configs_btn()
            _refresh_listbox(0)
            if removed > 0:
                status_lbl.set(f"🗑 Đã xóa {removed} cấu hình kênh cũ không còn trong danh sách.")

        btn_bar = ttk.Frame(outer)
        btn_bar.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(btn_bar, text="💾 Lưu kênh này", command=_save_current).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btn_bar, text="↩ Đặt về mặc định", command=_reset_current).pack(side=tk.LEFT, padx=(0, 8))
        btn_prune_stale = ttk.Button(btn_bar, text="🗑 Xóa kênh cũ", command=_prune_stale)
        btn_prune_stale.pack(side=tk.LEFT, padx=(0, 12))
        chk_show_stale = ttk.Checkbutton(
            btn_bar,
            text="Hiện kênh cũ đã lưu",
            variable=show_stale_var,
            command=lambda: _refresh_listbox(0),
        )
        chk_show_stale.pack(side=tk.LEFT)
        ttk.Button(btn_bar, text="Đóng", command=win.destroy).pack(side=tk.RIGHT)

        _refresh_listbox(0)

    def _refresh_history_label(self):
        def _upd():
            self.chk_skip_used.configure(text=self._format_skip_used_label())
            self.btn_view_exhausted.configure(text=self._format_exhausted_btn_label())

        self.root.after(0, _upd)

    def _update_channel_alert(self, summary: dict):
        self.last_scan_summary = summary or {}
        ex = summary.get("exhausted") or []
        errs = summary.get("errors") or []
        act = summary.get("active") or []
        min_v = summary.get("min_views", 0)

        parts = []
        if ex:
            names = ", ".join(n for n, _, _ in ex[:8])
            if len(ex) > 8:
                names += f" (+{len(ex) - 8} kênh khác)"
            parts.append(f"⛔ {len(ex)} kênh ĐÃ HẾT video >= {min_v:,} views: {names}")
        if errs:
            parts.append(f"⚠ {len(errs)} link lỗi không phải kênh")

        if parts:
            msg = "  |  ".join(parts)
            color = "#b91c1c"
        elif act:
            detail_items = []
            for item in act[:6]:
                if len(item) >= 4:
                    n, _, c, d = item[:4]
                    detail_items.append(f"{n}: {c} clip (~{format_mmss(d)})")
                else:
                    n, _, c = item[:3]
                    detail_items.append(f"{n}: {c} clip")
            extra_more = f" (+{len(act) - 6} kênh khác)" if len(act) > 6 else ""
            msg = f"✅ {len(act)} kênh còn nguồn:  " + "  |  ".join(detail_items) + extra_more
            color = "#15803d"
        else:
            msg = ""
            color = "#b91c1c"

        def _upd():
            self.channel_alert_var.set(msg)
            self.lbl_channel_alert.configure(fg=color)

        self.root.after(0, _upd)

    def _remove_urls_from_channels_box(self, bad_urls_lower: set) -> int:
        """Xóa các dòng kênh đã hết / link lỗi khỏi ô nhập kênh số 1 và lưu lại channels.txt."""
        raw_text = self.channels_text.get("1.0", tk.END)
        lines = raw_text.splitlines()
        kept = []
        removed = 0
        for line in lines:
            s = line.strip()
            if not s:
                continue
            norm = normalize_channel_shorts_url(s)
            if (norm and norm.lower() in bad_urls_lower) or (s.lower() in bad_urls_lower):
                removed += 1
            else:
                kept.append(s)
        if removed > 0:
            new_text = "\n".join(kept)
            self.channels_text.delete("1.0", tk.END)
            if new_text:
                self.channels_text.insert("1.0", new_text)
            save_channels_list(self.base_dir, new_text)
            self.log(f"🧹 Đã xóa {removed} kênh đã hết / link lỗi khỏi danh sách kênh.")
        return removed

    def on_show_exhausted_dialog(self):
        ex_map = load_exhausted_channels(self.base_dir)
        errs = list((self.last_scan_summary or {}).get("errors") or [])

        if not ex_map and not errs:
            messagebox.showinfo(
                "Chưa có kênh nào hết nguồn",
                "Hiện chưa có kênh nào bị đánh dấu đã hết video.\nHãy bấm '🔍 Quét kênh trước' để kiểm tra trạng thái từng kênh.",
            )
            return

        win = tk.Toplevel(self.root)
        win.title("Danh sách kênh đã hết video & link lỗi")
        _apply_adaptive_geometry(win, pref_w=760, pref_h=420, min_w=540, min_h=340)
        win.transient(self.root)
        win.grab_set()

        frame = ttk.Frame(win, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            frame,
            text=f"Có {len(ex_map)} kênh đã lấy hết video theo mức view đã quét"
            + (f" và {len(errs)} link lỗi:" if errs else ":"),
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", pady=(0, 8))

        txt = scrolledtext.ScrolledText(frame, height=14, font=("Consolas", 9))
        txt.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        bad_urls = set()
        if ex_map:
            txt.insert(tk.END, "=== CÁC KÊNH ĐÃ HẾT VIDEO MỚI ===\n")
            for idx, (k, info) in enumerate(ex_map.items(), start=1):
                name = info.get("channel") or k
                url = info.get("url") or k
                mv = int(info.get("min_views", 0))
                at = info.get("marked_at") or ""
                bad_urls.add(k.lower())
                bad_urls.add(url.lower())
                txt.insert(tk.END, f"{idx:2d}. {name}  |  Hết ở mức >= {mv:,} views  |  {url}  ({at})\n")

        if errs:
            txt.insert(tk.END, "\n=== CÁC LINK LỖI (KHÔNG PHẢI LINK KÊNH) ===\n")
            for idx, u in enumerate(errs, start=1):
                bad_urls.add(u.lower())
                txt.insert(tk.END, f"{idx:2d}. {u}\n")

        txt.configure(state=tk.DISABLED)

        btn_bar = ttk.Frame(frame)
        btn_bar.pack(fill=tk.X)

        def do_clean_box():
            cnt = self._remove_urls_from_channels_box(bad_urls)
            messagebox.showinfo(
                "Đã dọn danh sách kênh",
                f"Đã xóa {cnt} dòng kênh đã hết / link lỗi khỏi ô danh sách kênh và lưu lại channels.txt."
                if cnt > 0
                else "Các kênh này đã không còn trong ô danh sách kênh.",
                parent=win,
            )

        def do_reset_ex():
            self.on_reset_exhausted()
            win.destroy()

        ttk.Button(btn_bar, text="🧹 Xóa các kênh hết & link lỗi khỏi ô nhập kênh", command=do_clean_box).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(btn_bar, text="🔄 Mở lại để quét lại", command=do_reset_ex).pack(side=tk.LEFT)
        ttk.Button(btn_bar, text="Đóng", command=win.destroy).pack(side=tk.RIGHT)

    def _prune_used_from_current_list(self, skip_used: bool = True):
        if not skip_used:
            return
        used = load_used_video_ids(self.base_dir)

        def _apply():
            self.videos = [v for v in self.videos if v.video_id not in used]
            self._refresh_tree()

        self.root.after(0, _apply)

    def _remove_video_from_list(self, video_id: str, skip_used: bool = True):
        """Gỡ ngay 1 clip vừa đưa vào ghép khỏi bảng danh sách theo thời gian thực (an toàn đa luồng)."""
        if not skip_used:
            return

        def _apply():
            self.videos = [v for v in self.videos if v.video_id != video_id]
            self._refresh_tree()

        self.root.after(0, _apply)

    def on_reset_exhausted(self):
        if self.is_running:
            messagebox.showwarning("Đang chạy", "Hãy chờ hoặc dừng tiến trình hiện tại trước khi mở lại kênh cạn nguồn.")
            return
        ch_count = len(load_exhausted_channels(self.base_dir))
        if ch_count == 0:
            messagebox.showinfo("Chưa có kênh cạn", "Hiện chưa có kênh nào bị đánh dấu đã lấy hết video.")
            return
        if messagebox.askyesno(
            "Quét lại các kênh đã lấy hết",
            f"Bỏ đánh dấu {ch_count} kênh đã cạn nguồn để tool quét lại xem kênh có đăng thêm video mới không?\n"
            f"(Các video đã dùng trước đó trong used_videos.json vẫn được GIỮ NGUYÊN chống trùng!)",
        ):
            clear_exhausted_channels(self.base_dir)
            self._refresh_history_label()
            self.log(f"Đã mở lại {ch_count} kênh cạn nguồn (vẫn giữ nguyên lịch sử video đã dùng).")

    def on_clear_history(self):
        if self.is_running:
            messagebox.showwarning("Đang chạy", "Hãy chờ hoặc dừng tiến trình hiện tại trước khi xóa lịch sử.")
            return
        vid_count = len(load_used_video_ids(self.base_dir))
        ch_count = len(load_exhausted_channels(self.base_dir))
        if vid_count == 0 and ch_count == 0:
            messagebox.showinfo("Lịch sử trống", "Chưa có video hoặc kênh nào trong lịch sử đã dùng.")
            return
        if messagebox.askyesno(
            "Xóa toàn bộ lịch sử đã dùng",
            f"Bạn có chắc muốn xóa lịch sử {vid_count} video đã dùng và {ch_count} kênh đã cạn nguồn để lấy lại từ đầu không?",
        ):
            clear_used_video_history(self.base_dir)
            clear_exhausted_channels(self.base_dir)
            self._refresh_history_label()
            self.log(f"Đã xóa lịch sử {vid_count} video đã dùng và {ch_count} kênh cạn nguồn.")

    def log(self, msg: str):
        def _append():
            ts = datetime.now().strftime("%H:%M:%S")
            self.log_text.configure(state=tk.NORMAL)
            self.log_text.insert(tk.END, f"[{ts}] {msg}\n")
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)

        self.root.after(0, _append)

    def set_progress(self, pct: float, status: str):
        def _upd():
            self.progress["value"] = max(0, min(100, pct))
            self.status_var.set(status)

        self.root.after(0, _upd)

    def set_running(self, running: bool):
        self.is_running = running
        self.is_paused = False
        self.resume_event.set()
        if running:
            self.stop_flag = False

        def _upd():
            state = tk.DISABLED if running else tk.NORMAL
            self.btn_search.configure(state=state)
            self.btn_merge.configure(state=state)
            self.btn_auto.configure(state=state)
            self.btn_pause.configure(
                text="⏸ Tạm dừng",
                state=tk.NORMAL if running else tk.DISABLED,
            )
            self.btn_stop.configure(state=tk.NORMAL if running else tk.DISABLED)

        self.root.after(0, _upd)

    def wait_if_paused(self):
        while not self.resume_event.is_set() and not self.stop_flag:
            time.sleep(0.2)

    def _parse_int(self, var: tk.StringVar, default: int) -> int:
        try:
            return max(0, int(var.get().replace(",", "").replace(".", "").strip()))
        except ValueError:
            return default

    def _parse_float(self, var: tk.StringVar, default: float) -> float:
        try:
            return max(0.0, float(var.get().replace(",", ".").strip()))
        except ValueError:
            return default

    def _get_intermission_config(self) -> IntermissionConfig:
        op_pct = max(5.0, min(100.0, self._parse_float(self.opacity_var, 100.0)))
        return IntermissionConfig(
            enabled=self.enable_img_var.get(),
            image_path=self.img_path_var.get().strip(),
            opacity=op_pct / 100.0,
            phase1_end_sec=self._parse_float(self.p1_end_var, 20.0) * 60.0,
            phase1_interval_sec=max(1.0, self._parse_float(self.p1_every_var, 2.0) * 60.0),
            phase1_duration_sec=max(0.5, self._parse_float(self.p1_sec_var, 5.0)),
            phase2_interval_sec=max(1.0, self._parse_float(self.p2_every_var, 5.0) * 60.0),
            phase2_duration_sec=max(0.5, self._parse_float(self.p2_sec_var, 8.0)),
        )

    def _get_transform_config(self) -> VideoTransformConfig:
        return VideoTransformConfig(
            enabled=self.enable_fx_var.get(),
            speed=max(0.5, min(3.0, self._parse_float(self.speed_var, 1.05))),
            zoom_pct=max(100.0, min(150.0, self._parse_float(self.zoom_var, 103.0))),
            color_base=max(0.5, min(2.0, self._parse_float(self.color_base_var, 1.03))),
            random_color=self.random_color_var.get(),
            alternate_flip=self.alt_flip_var.get(),
        )

    def _refresh_tree(self):
        snapshot = list(self.videos)

        def _upd():
            # Đảm bảo tuyệt đối không hiển thị video đã nằm trong used_videos.json nếu đang bật chống trùng
            if self.skip_used_var.get():
                used_ids = load_used_video_ids(self.base_dir)
                filtered = [v for v in snapshot if v.video_id not in used_ids]
                if len(filtered) != len(snapshot):
                    self.videos = filtered
                    rows = filtered
                else:
                    rows = snapshot
            else:
                rows = snapshot

            for item in self.tree.get_children():
                self.tree.delete(item)
            for idx, v in enumerate(rows, start=1):
                mark = "✓" if v.selected else ""
                self.tree.insert(
                    "",
                    tk.END,
                    iid=str(idx - 1),
                    values=(idx, mark, v.views_formatted, v.channel, v.title),
                )

        self.root.after(0, _upd)

    def _on_out_dir_changed(self, *_args):
        self.current_output_dir = normalize_output_dir(self.out_dir_var.get(), self.default_output_dir)

    def _on_filename_changed(self, *_args):
        self.current_filename = self.filename_var.get().strip() or "shorts_60p_tong_hop"

    def _get_workers(self) -> int:
        try:
            return max(1, min(8, int(self.workers_var.get().strip())))
        except Exception:
            return 4

    def _get_download_config(self) -> DownloadConfig:
        mode_key = self.cookies_mode_map.get(self.cookies_mode_var.get(), "none")
        raw_ck_file = (self.cookies_file_var.get() or "").strip().strip('"').strip("'").strip()
        delay_val = min(15.0, self._parse_float(self.dl_delay_var, 1.5))
        return DownloadConfig(
            cookies_mode=mode_key,
            cookies_file=os.path.normpath(raw_ck_file) if raw_ck_file else "",
            delay_sec=delay_val,
            max_consecutive_rate_limits=3,
            account_work_dir=self.base_dir,
        )

    def _set_auth_buttons_busy(self, busy: bool):
        self._auth_busy = busy

        def _upd():
            st = tk.DISABLED if busy else tk.NORMAL
            self.btn_yt_login.configure(state=st)
            self.btn_yt_refresh.configure(state=st)
            self.btn_yt_logout.configure(state=st)

        if threading.current_thread() is threading.main_thread():
            _upd()
        else:
            self.root.after(0, _upd)

    def _refresh_account_status_label(self):
        info = yt_auth.get_account_status(self.base_dir)

        def _upd():
            if info["logged_in"]:
                self.yt_acct_status_var.set(
                    f"✅ Đã đăng nhập YouTube ({info['cookie_count']} cookies | cập nhật {info['updated_at']})"
                )
                self.lbl_yt_acct_status.configure(fg="#15803d")
            elif info["has_profile"]:
                self.yt_acct_status_var.set("⚠ Có profile nhưng chưa đăng nhập YouTube — bấm '🔑 Đăng nhập YouTube'")
                self.lbl_yt_acct_status.configure(fg="#b45309")
            else:
                self.yt_acct_status_var.set(
                    "⚪ Chưa đăng nhập tài khoản (bấm '🔑 Đăng nhập YouTube' — mở Chrome sạch tách biệt, dùng lâu dài)"
                )
                self.lbl_yt_acct_status.configure(fg="#475569")

        if threading.current_thread() is threading.main_thread():
            _upd()
        else:
            self.root.after(0, _upd)

    def on_login_youtube_account(self):
        if self._auth_busy:
            return
        if self.is_running:
            messagebox.showwarning("Đang chạy", "Hãy chờ hoặc dừng tiến trình hiện tại trước khi đăng nhập tài khoản.")
            return

        messagebox.showinfo(
            "Đăng nhập tài khoản YouTube (Trình duyệt sạch)",
            "Tool sẽ mở 1 cửa sổ trình duyệt SẠCH riêng biệt (giống profile GPM, tách khỏi Chrome hàng ngày):\n\n"
            "1. Bấm 'Đăng nhập' (Sign in) trên trang YouTube vừa mở và đăng nhập tài khoản Google/YouTube (nên dùng acc phụ).\n"
            "2. Sau khi thấy ảnh đại diện tài khoản đã hiện trên YouTube, hãy ĐÓNG cửa sổ trình duyệt đó lại.\n"
            "3. Tool sẽ tự động đồng bộ cookie và chuyển sang chế độ 'Tài khoản đã đăng nhập'.",
        )

        self._set_auth_buttons_busy(True)

        def worker():
            self.set_progress(0, "🔑 Đang mở trình duyệt sạch để đăng nhập YouTube (đóng trình duyệt sau khi đăng nhập xong)...")
            try:
                ok, msg = yt_auth.login_youtube_interactive(self.base_dir, log=self.log)
                self._refresh_account_status_label()
                if ok:
                    def _on_ok():
                        self.cookies_mode_var.set("Tài khoản đã đăng nhập")
                        self._save_output_dir_setting()
                        self.set_progress(0, "✅ Đã đăng nhập YouTube & tự đồng bộ phiên thành công!")
                        messagebox.showinfo("Đăng nhập thành công!", msg)

                    self.root.after(0, _on_ok)
                else:
                    def _on_fail(m=msg):
                        self.set_progress(0, "⚠ Chưa đồng bộ được phiên đăng nhập YouTube.")
                        messagebox.showwarning("Chưa đăng nhập xong", m)

                    self.root.after(0, _on_fail)
            finally:
                self._set_auth_buttons_busy(False)

        threading.Thread(target=worker, daemon=True).start()

    def on_refresh_youtube_session(self):
        if self._auth_busy:
            return
        if self.is_running:
            messagebox.showwarning("Đang chạy", "Hãy chờ hoặc dừng tiến trình hiện tại trước khi làm mới phiên YouTube.")
            return
        st = yt_auth.get_account_status(self.base_dir)
        if not st["has_profile"]:
            messagebox.showinfo("Chưa đăng nhập", "Bạn chưa đăng nhập tài khoản YouTube. Hãy bấm '🔑 Đăng nhập YouTube' trước.")
            return

        self._set_auth_buttons_busy(True)

        def worker():
            self.set_progress(0, "🔄 Đang làm mới phiên đăng nhập YouTube ngầm...")
            try:
                ok, msg = yt_auth.ensure_fresh_account_cookies(self.base_dir, force=True, log=self.log)
                self._refresh_account_status_label()
                if ok:
                    self.root.after(0, lambda m=msg: (self.set_progress(0, f"✅ {m}"), messagebox.showinfo("Đã làm mới phiên", m)))
                else:
                    self.root.after(0, lambda m=msg: (self.set_progress(0, f"⚠ {m}"), messagebox.showwarning("Làm mới phiên chưa thành công", m)))
            finally:
                self._set_auth_buttons_busy(False)

        threading.Thread(target=worker, daemon=True).start()

    def on_logout_youtube_account(self):
        if self._auth_busy:
            return
        if self.is_running:
            messagebox.showwarning("Đang chạy", "Hãy chờ hoặc dừng tiến trình hiện tại trước khi đăng xuất tài khoản.")
            return
        st = yt_auth.get_account_status(self.base_dir)
        if not st["logged_in"] and not st["has_profile"]:
            messagebox.showinfo("Chưa đăng nhập", "Hiện chưa có tài khoản YouTube nào được lưu trong tool.")
            return
        if not messagebox.askyesno(
            "Đăng xuất tài khoản YouTube",
            "Xóa toàn bộ phiên đăng nhập và profile YouTube đã lưu trong tool để đăng nhập tài khoản khác?",
        ):
            return
        yt_auth.logout_account(self.base_dir)
        if self.cookies_mode_map.get(self.cookies_mode_var.get()) == "account":
            self.cookies_mode_var.set("Không dùng")
            self._save_output_dir_setting()
        self._refresh_account_status_label()
        self.log("🚪 Đã đăng xuất và xóa profile tài khoản YouTube khỏi tool.")

    def _set_update_buttons_busy(self, busy: bool):
        self._update_busy = busy

        def _upd():
            st = tk.DISABLED if busy else tk.NORMAL
            self.btn_check_update.configure(state=st)
            if self._is_publisher and hasattr(self, "btn_publish_github"):
                self.btn_publish_github.configure(state=st)

        if threading.current_thread() is threading.main_thread():
            _upd()
        else:
            self.root.after(0, _upd)

    def _check_update_silently(self):
        def worker():
            res = updater.check_for_update(self.base_dir, timeout=6.0)
            if not res.get("ok"):
                return
            if res.get("has_update"):
                rv = res["remote_version"]
                notes = (res.get("notes") or "").strip()
                hint = f"🆕 Đã có bản mới v{rv}" + (f" — {notes[:70]}" if notes else "")

                def _upd():
                    self.btn_check_update.configure(text=f"🆕 Cập nhật v{rv}")
                    self.update_status_var.set(hint)
                    self.lbl_update_status.configure(fg="#b91c1c")

                self.root.after(0, _upd)
            else:
                def _upd_ok():
                    self.update_status_var.set("✅ Đang ở bản mới nhất")
                    self.lbl_update_status.configure(fg="#15803d")

                self.root.after(0, _upd_ok)

        threading.Thread(target=worker, daemon=True).start()

    def on_check_and_update(self):
        if self._update_busy:
            return
        if self.is_running:
            messagebox.showwarning("Đang chạy", "Hãy chờ hoặc dừng tiến trình đang ghép video trước khi cập nhật tool.")
            return

        self._set_update_buttons_busy(True)
        self.update_status_var.set("🔍 Đang kiểm tra bản mới trên GitHub...")

        def worker():
            try:
                info = updater.check_for_update(self.base_dir, timeout=10.0)
                if not info.get("ok"):
                    err = info.get("error") or "Không thể kiểm tra cập nhật."
                    self._set_update_buttons_busy(False)
                    self.root.after(0, lambda m=err: (self.update_status_var.set(f"⚠ {m}"), messagebox.showwarning("Kiểm tra cập nhật", m)))
                    return

                local_v = info["local_version"]
                remote_v = info["remote_version"]
                notes = info.get("notes") or "(Không có ghi chú)"

                def _ask_and_apply():
                    if info["has_update"]:
                        prompt = (
                            f"Đã có bản cập nhật mới trên GitHub!\n\n"
                            f"• Bản hiện tại: v{local_v}\n"
                            f"• Bản mới nhất: v{remote_v}\n"
                            f"• Ghi chú: {notes}\n\n"
                            f"(Toàn bộ cài đặt, danh sách kênh, tài khoản YouTube và lịch sử của bạn sẽ được GIỮ NGUYÊN.)\n\n"
                            f"Bạn có muốn tải và cập nhật ngay bây giờ không?"
                        )
                    else:
                        prompt = (
                            f"Bạn đang dùng bản mới nhất (v{local_v}).\n"
                            f"Ghi chú bản hiện tại: {notes}\n\n"
                            f"Bạn có muốn tải lại và đồng bộ lại mã nguồn mới nhất từ GitHub không?"
                        )
                    if not messagebox.askyesno("Cập nhật Tool từ GitHub", prompt):
                        self.update_status_var.set(
                            f"✅ Đang ở bản mới nhất (v{local_v})" if not info["has_update"] else f"🆕 Có bản mới v{remote_v}"
                        )
                        self._set_update_buttons_busy(False)
                        return

                    def _do_apply():
                        try:
                            self.root.after(0, lambda: self.update_status_var.set("⬇ Đang tải và cài bản cập nhật..."))
                            ok, msg, res = updater.download_and_apply_update(self.base_dir, log=self.log)
                            if ok:
                                new_v = res.get("new_version") or remote_v

                                def _done():
                                    self._local_version = new_v
                                    self.version_lbl_var.set(f"Phiên bản: v{new_v}")
                                    self.btn_check_update.configure(text="🔄 Cập nhật Tool")
                                    self.update_status_var.set(f"✅ Đã cập nhật lên v{new_v}")
                                    self.lbl_update_status.configure(fg="#15803d")
                                    if messagebox.askyesno(
                                        "Cập nhật thành công!",
                                        f"{msg}\n\nKhởi động lại tool ngay để áp dụng bản v{new_v}?",
                                    ):
                                        save_channels_list(self.base_dir, self.channels_text.get("1.0", tk.END).strip())
                                        self._save_output_dir_setting()
                                        updater.restart_application(self.base_dir)
                                        self.stop_flag = True
                                        self.resume_event.set()
                                        cancel_active_ffmpeg_processes()
                                        self.root.destroy()

                                self.root.after(0, _done)
                            else:
                                self.root.after(0, lambda m=msg: (self.update_status_var.set(f"⚠ {m}"), messagebox.showerror("Cập nhật thất bại", m)))
                        finally:
                            self._set_update_buttons_busy(False)

                    threading.Thread(target=_do_apply, daemon=True).start()

                self.root.after(0, _ask_and_apply)
            except Exception as exc:
                self._set_update_buttons_busy(False)
                self.root.after(0, lambda e=str(exc): messagebox.showerror("Lỗi cập nhật", e))

        threading.Thread(target=worker, daemon=True).start()

    def on_open_publish_dialog(self):
        if self._update_busy:
            return
        cfg = updater.load_update_config(self.base_dir)
        cur_info = updater.load_local_version_info(self.base_dir)
        suggested_ver = updater.bump_patch_version(cur_info["version"])

        win = tk.Toplevel(self.root)
        win.title("Đẩy bản cập nhật mới lên GitHub")
        _apply_adaptive_geometry(win, pref_w=580, pref_h=330, min_w=460, min_h=280)
        win.transient(self.root)
        win.grab_set()

        frm = ttk.Frame(win, padding=14)
        frm.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            frm,
            text="Chỉ đẩy các file mã nguồn sạch (tuyệt đối KHÔNG đẩy cookies, tài khoản, settings, lịch sử):",
            font=("Segoe UI", 9, "bold"),
            foreground="#1d4ed8",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))

        repo_var = tk.StringVar(value=cfg["repo"])
        branch_var = tk.StringVar(value=cfg["branch"])
        ver_var = tk.StringVar(value=suggested_ver)
        notes_var = tk.StringVar(value="")
        rebuild_zip_var = tk.BooleanVar(value=True)

        ttk.Label(frm, text="GitHub Repo:").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Entry(frm, textvariable=repo_var, width=48).grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=5)

        ttk.Label(frm, text="Nhánh (Branch):").grid(row=2, column=0, sticky="w", pady=5)
        ttk.Entry(frm, textvariable=branch_var, width=20).grid(row=2, column=1, sticky="w", padx=(8, 0), pady=5)

        ttk.Label(frm, text=f"Phiên bản mới (hiện v{cur_info['version']}):").grid(row=3, column=0, sticky="w", pady=5)
        ttk.Entry(frm, textvariable=ver_var, width=20).grid(row=3, column=1, sticky="w", padx=(8, 0), pady=5)

        ttk.Label(frm, text="Ghi chú cập nhật:").grid(row=4, column=0, sticky="w", pady=5)
        ttk.Entry(frm, textvariable=notes_var, width=48).grid(row=4, column=1, sticky="ew", padx=(8, 0), pady=5)

        ttk.Checkbutton(
            frm,
            text="Tự động đóng gói lại file release\\Tool_Video_Roblox_Portable.zip sau khi đẩy",
            variable=rebuild_zip_var,
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(8, 4))

        pub_status_var = tk.StringVar(value="")
        ttk.Label(frm, textvariable=pub_status_var, foreground="#475569", font=("Segoe UI", 9, "italic")).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(4, 8)
        )
        frm.columnconfigure(1, weight=1)

        btn_bar = ttk.Frame(frm)
        btn_bar.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(6, 0))

        def _do_publish():
            nv = ver_var.get().strip()
            rp = repo_var.get().strip()
            br = branch_var.get().strip() or "main"
            nt = notes_var.get().strip()
            rz = rebuild_zip_var.get()
            if not nv:
                messagebox.showwarning("Thiếu phiên bản", "Vui lòng nhập số phiên bản mới (VD: 1.0.1).", parent=win)
                return

            btn_go.configure(state=tk.DISABLED)
            pub_status_var.set("🚀 Đang đẩy bản mới lên GitHub... Vui lòng chờ.")
            self._set_update_buttons_busy(True)

            def worker():
                try:
                    ok, msg = updater.publish_to_github(
                        work_dir=self.base_dir,
                        new_version=nv,
                        notes=nt,
                        repo=rp,
                        branch=br,
                        rebuild_portable_zip=rz,
                        log=self.log,
                    )

                    def _finish():
                        alive = False
                        try:
                            alive = bool(win.winfo_exists())
                        except Exception:
                            alive = False
                        if alive:
                            btn_go.configure(state=tk.NORMAL)
                        if ok:
                            clean_v = nv.lstrip("vV")
                            self._local_version = clean_v
                            self.version_lbl_var.set(f"Phiên bản: v{clean_v}")
                            self.root.title(
                                f"YouTube Channel Shorts Compiler v{clean_v} — Quét Kênh >= 1M View & Ghép 60p Tự Động"
                            )
                            self.update_status_var.set(f"✅ Đã đẩy v{clean_v} lên GitHub")
                            self.lbl_update_status.configure(fg="#15803d")
                            messagebox.showinfo("Đẩy lên GitHub thành công!", msg, parent=win if alive else self.root)
                            if alive:
                                win.destroy()
                        else:
                            if alive:
                                pub_status_var.set("⚠ Đẩy lên GitHub thất bại — xem chi tiết.")
                            messagebox.showerror("Đẩy lên GitHub thất bại", msg, parent=win if alive else self.root)

                    self.root.after(0, _finish)
                finally:
                    self._set_update_buttons_busy(False)

            threading.Thread(target=worker, daemon=True).start()

        btn_go = ttk.Button(btn_bar, text="🚀 Đẩy bản mới lên GitHub", command=_do_publish)
        btn_go.pack(side=tk.LEFT)
        ttk.Button(btn_bar, text="Đóng", command=win.destroy).pack(side=tk.RIGHT)

    def _handle_rate_limited(self, reason: str):
        self.stop_flag = True
        cancel_active_ffmpeg_processes()
        if self._rate_limit_notified:
            return
        self._rate_limit_notified = True
        self.set_progress(0, "⛔ Bị YouTube chặn tải (429 / Bot-check) — đã dừng an toàn.")
        msg = (
            f"{reason}\n\n"
            "Cách khắc phục:\n"
            "1. Bấm '🔑 Đăng nhập YouTube' (hoặc '🔄 Làm mới phiên') và chọn 'Tài khoản đã đăng nhập'.\n"
            "2. Tăng 'Giãn cách tải (s)' lên 2–3 giây hoặc chờ 10–15 phút rồi bấm chạy lại.\n"
            "3. Các clip đã tải trước đó vẫn nằm sẵn trong thư mục downloads/ (không phải tải lại)."
        )
        self.root.after(
            0,
            lambda m=msg: messagebox.showwarning("Bị YouTube chặn tải (429 / Bot-check)", m),
        )

    def _schedule_autosave(self, *_args):
        if self._autosave_after_id is not None:
            try:
                self.root.after_cancel(self._autosave_after_id)
            except Exception:
                pass
        try:
            self._autosave_after_id = self.root.after(400, self._save_output_dir_setting)
        except Exception:
            self._autosave_after_id = None

    def _save_output_dir_setting(self):
        if self._autosave_after_id is not None:
            try:
                self.root.after_cancel(self._autosave_after_id)
            except Exception:
                pass
            self._autosave_after_id = None

        out_dir = normalize_output_dir(self.out_dir_var.get(), self.default_output_dir)
        self.current_output_dir = out_dir
        raw_fn = (self.filename_var.get() or "").strip() or "shorts_60p_tong_hop"
        self.current_filename = raw_fn
        ck_mode = self.cookies_mode_map.get(self.cookies_mode_var.get(), "none")
        ck_file = (self.cookies_file_var.get() or "").strip().strip('"').strip("'").strip()
        raw_img = (self.img_path_var.get() or "").strip().strip('"').strip("'").strip()
        layout_code = self.layout_map.get(self.layout_var.get(), "9:16")
        merge_style_code = self.merge_style_map.get(self.merge_style_var.get(), "default")
        save_app_settings(
            self.base_dir,
            {
                # Mục 1
                "min_views": (self.min_views_var.get() or "1000000").strip(),
                "target_min": (self.target_min_var.get() or "60").strip(),
                "num_videos": (self.num_videos_var.get() or "1").strip(),
                "max_per_ch": (self.max_per_ch_var.get() or "300").strip(),
                "skip_used": bool(self.skip_used_var.get()),
                # Mục 2 (Phủ ảnh)
                "enable_img": bool(self.enable_img_var.get()),
                "opacity": (self.opacity_var.get() or "100").strip(),
                "img_path": os.path.normpath(raw_img) if raw_img else DEFAULT_INTERMISSION_IMAGE,
                "p1_end": (self.p1_end_var.get() or "20").strip(),
                "p1_every": (self.p1_every_var.get() or "2").strip(),
                "p1_sec": (self.p1_sec_var.get() or "5").strip(),
                "p2_every": (self.p2_every_var.get() or "5").strip(),
                "p2_sec": (self.p2_sec_var.get() or "8").strip(),
                # Mục 3 (Xuất video, biến đổi & cookies)
                "layout": layout_code,
                "fps": (self.fps_var.get() or "30").strip(),
                "workers": str(self._get_workers()),
                "use_gpu": bool(self.use_gpu_var.get()),
                "loudnorm": bool(self.loudnorm_var.get()),
                "split_by_channel": bool(self.split_by_channel_var.get()),
                "output_dir": out_dir,
                "filename": raw_fn,
                "merge_style": merge_style_code,
                "enable_fx": bool(self.enable_fx_var.get()),
                "speed": (self.speed_var.get() or "1.05").strip(),
                "zoom": (self.zoom_var.get() or "103").strip(),
                "color_base": (self.color_base_var.get() or "1.03").strip(),
                "random_color": bool(self.random_color_var.get()),
                "alt_flip": bool(self.alt_flip_var.get()),
                "cookies_mode": ck_mode,
                "cookies_file": os.path.normpath(ck_file) if ck_file else "",
                "download_delay_sec": (self.dl_delay_var.get() or "1.5").strip(),
                "auto_cleanup_downloads": bool(self.auto_cleanup_dl_var.get()),
            },
        )

    def _get_output_file_path(
        self,
        batch_index: int = 1,
        total_batches: int = 1,
        batch_stamp: str = "",
        channel_name: str = "",
        channel_url: str = "",
        style_tag: str = "",
    ) -> str:
        ch_cfg = get_channel_config(self.base_dir, channel_url) if channel_url else None
        raw_out_dir = (ch_cfg.get("output_dir") if ch_cfg else "") or self.current_output_dir
        out_dir = resolve_safe_output_dir(raw_out_dir, self.default_output_dir)
        os.makedirs(out_dir, exist_ok=True)
        stamp = batch_stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
        tag_part = f"_{sanitize_filename(style_tag, max_len=24)}" if style_tag else ""
        ep_part = f"_tap{batch_index:02d}" if total_batches > 1 else ""

        custom_fn = (ch_cfg.get("filename") or "").strip() if ch_cfg else ""
        if custom_fn:
            safe_prefix = sanitize_filename(custom_fn, max_len=64)
        else:
            raw_name = (self.current_filename or "").strip() or "shorts_60p_tong_hop"
            safe_raw = sanitize_filename(raw_name, max_len=36)
            safe_ch = sanitize_filename(channel_name, max_len=36) if channel_name else ""
            safe_prefix = f"{safe_raw}_{safe_ch}" if safe_ch else safe_raw

        base = f"{safe_prefix}_{stamp}{ep_part}{tag_part}"
        fname = sanitize_filename(base, max_len=140) + ".mp4"
        return os.path.join(out_dir, fname)

    # --- UI Callbacks ---
    def on_browse_dir(self):
        initial = normalize_output_dir(self.out_dir_var.get(), self.default_output_dir)
        if not os.path.isdir(initial):
            initial = self.default_output_dir
        folder = filedialog.askdirectory(initialdir=initial)
        if folder:
            norm_folder = os.path.normpath(folder)
            self.out_dir_var.set(norm_folder)
            self._save_output_dir_setting()

    def on_browse_image(self):
        path = filedialog.askopenfilename(
            title="Chọn ảnh chèn",
            filetypes=[("Image files", "*.png *.jpg *.jpeg *.webp *.bmp"), ("All files", "*.*")],
        )
        if path:
            self.img_path_var.set(os.path.normpath(path))
            self._save_output_dir_setting()

    def on_browse_cookies_file(self):
        path = filedialog.askopenfilename(
            title="Chọn file cookies.txt của YouTube",
            filetypes=[("Cookies text file", "*.txt"), ("All files", "*.*")],
        )
        if path:
            self.cookies_file_var.set(os.path.normpath(path))
            self.cookies_mode_var.set("File cookies.txt")
            self._save_output_dir_setting()

    def on_open_output_dir(self):
        folder = resolve_safe_output_dir(self.out_dir_var.get(), self.default_output_dir)
        try:
            os.makedirs(folder, exist_ok=True)
            if os.name == "nt":
                os.startfile(folder)
            else:
                subprocess.Popen(["xdg-open", folder])
        except OSError as exc:
            messagebox.showerror("Không mở được thư mục", f"Không thể mở thư mục lưu video:\n{folder}\n\nChi tiết: {exc}")

    def on_clear_downloads_cache(self):
        if self.is_running:
            messagebox.showwarning("Đang chạy", "Hãy chờ hoặc dừng tiến trình đang ghép trước khi dọn thư mục downloads/.")
            return
        dl_dir = os.path.join(self.base_dir, "downloads")
        if not os.path.isdir(dl_dir):
            messagebox.showinfo("Thư mục trống", "Hiện chưa có clip nguồn nào trong thư mục downloads/.")
            return
        files = [f for f in os.listdir(dl_dir) if os.path.isfile(os.path.join(dl_dir, f))]
        if not files:
            messagebox.showinfo("Thư mục trống", "Thư mục downloads/ hiện đang trống.")
            return
        total_mb = sum(os.path.getsize(os.path.join(dl_dir, f)) for f in files) / (1024 * 1024)
        if not messagebox.askyesno(
            "Dọn thư mục clip nguồn (downloads/)",
            f"Xóa {len(files)} file clip nguồn đã tải (~{total_mb:.1f} MB) trong thư mục downloads/ để giải phóng ổ cứng?\n"
            f"(Không ảnh hưởng tới các video thành phẩm đã xuất trong thư mục output!)",
        ):
            return
        del_cnt, freed_b = cleanup_all_downloads_cache(self.base_dir)
        self.log(f"🧹 Đã dọn {del_cnt} file trong downloads/ (giải phóng {freed_b / (1024 * 1024):.1f} MB).")
        messagebox.showinfo(
            "Đã dọn xong!",
            f"Đã xóa {del_cnt} file clip nguồn (giải phóng {freed_b / (1024 * 1024):.1f} MB).",
        )

    def on_toggle_row(self, event):
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self.videos):
            self.videos[idx].selected = not self.videos[idx].selected
            v = self.videos[idx]
            mark = "✓" if v.selected else ""
            self.tree.item(sel[0], values=(idx + 1, mark, v.views_formatted, v.channel, v.title))

    def _set_all_selected(self, flag: bool):
        for v in self.videos:
            v.selected = flag
        self._refresh_tree()

    def on_toggle_pause(self):
        if not self.is_running:
            return
        if not self.is_paused:
            self.is_paused = True
            self.resume_event.clear()
            self.btn_pause.configure(text="▶ Tiếp tục")
            self.status_var.set("⏸ Đang tạm dừng... Bấm '▶ Tiếp tục' để chạy lại.")
            self.log("⏸ Đã tạm dừng (sẽ dừng lại ngay sau bước nhỏ hiện tại). Bấm '▶ Tiếp tục' để chạy tiếp.")
        else:
            self.is_paused = False
            self.resume_event.set()
            self.btn_pause.configure(text="⏸ Tạm dừng")
            self.status_var.set("▶ Đang tiếp tục chạy...")
            self.log("▶ Đã tiếp tục chạy!")

    def on_stop(self):
        self.stop_flag = True
        self.is_paused = False
        self.resume_event.set()
        cancel_active_ffmpeg_processes()
        self.log("Đang yêu cầu dừng hẳn tiến trình hiện tại...")

    def on_close(self):
        raw_text = self.channels_text.get("1.0", tk.END).strip()
        save_channels_list(self.base_dir, raw_text)
        self._save_output_dir_setting()
        self.stop_flag = True
        self.resume_event.set()
        cancel_active_ffmpeg_processes()
        self.root.destroy()

    def on_scan_channels(self):
        if self.is_running:
            return
        if self._auth_busy or self._update_busy:
            messagebox.showwarning("Đang bận", "Vui lòng chờ quá trình đăng nhập YouTube hoặc cập nhật tool hoàn tất trước.")
            return
        channels = self._get_channel_inputs()
        if not channels:
            messagebox.showwarning("Chưa nhập kênh", "Vui lòng dán ít nhất 1 link kênh YouTube hoặc @handle vào ô số 1.")
            return

        self._save_output_dir_setting()
        min_views = self._parse_int(self.min_views_var, 1_000_000)
        max_per_ch = max(10, self._parse_int(self.max_per_ch_var, 300))
        skip_used = self.skip_used_var.get()
        exclude_ids = load_used_video_ids(self.base_dir) if skip_used else None
        workers = self._get_workers()
        per_ch_min_views = self._get_per_channel_min_views()
        download_cfg = self._get_download_config()

        self.set_running(True)

        def worker():
            scan_summary = {}

            def _capture_summary(s: dict):
                scan_summary.update(s)
                self._update_channel_alert(s)

            try:
                found = scan_channels_shorts(
                    channel_inputs=channels,
                    min_views=min_views,
                    max_per_channel=max_per_ch,
                    exclude_ids=exclude_ids,
                    work_dir=self.base_dir,
                    skip_exhausted=skip_used,
                    max_workers=workers,
                    per_channel_min_views=per_ch_min_views,
                    download_cfg=download_cfg,
                    log=self.log,
                    progress=self.set_progress,
                    stop_check=lambda: self.stop_flag,
                    pause_wait=self.wait_if_paused,
                    on_summary=_capture_summary,
                )
                self.videos = found
                self._refresh_tree()
                self._refresh_history_label()
                est = sum(v.duration for v in found)
                self.set_progress(100, f"Tìm thấy {len(found)} Shorts mới >= {min_views:,} views (ước lượng ~{format_mmss(est)}).")

                # Bật hộp thoại báo rõ ngay sau khi quét nếu có kênh đã hết hoặc link lỗi
                ex_list = scan_summary.get("exhausted") or []
                err_list = scan_summary.get("errors") or []
                act_list = scan_summary.get("active") or []
                if not self.stop_flag and (ex_list or err_list):
                    lines = [f"Tìm thấy {len(found)} Shorts mới (~{format_mmss(est)}) ở mức >= {min_views:,} views.\n"]
                    if act_list:
                        lines.append("✅ Kênh CÒN nguồn:")
                        for item in act_list:
                            if len(item) >= 4:
                                n, _, c, d = item[:4]
                                lines.append(f"   • {n}: {c} clip mới (ước lượng ~{format_mmss(d)})")
                            else:
                                n, _, c = item[:3]
                                lines.append(f"   • {n}: {c} clip mới")
                        lines.append("")
                    if ex_list:
                        lines.append(f"⛔ {len(ex_list)} kênh ĐÃ HẾT video >= {min_views:,} views:")
                        for n, _, reason in ex_list:
                            lines.append(f"   • {n} ({reason})")
                        lines.append("")
                    if err_list:
                        lines.append(f"⚠ {len(err_list)} link lỗi không phải kênh:")
                        for u in err_list:
                            lines.append(f"   • {u}")
                        lines.append("")
                    lines.append("Bạn có muốn TỰ ĐỘNG XÓA các kênh đã hết & link lỗi khỏi ô danh sách kênh luôn không?")
                    report_msg = "\n".join(lines)
                    bad_urls = {u.lower() for _, u, _ in ex_list} | {u.lower() for u in err_list}

                    def _ask_clean(msg=report_msg, bad=bad_urls):
                        if messagebox.askyesno("Báo cáo kênh đã hết / lỗi", msg):
                            self._remove_urls_from_channels_box(bad)

                    self.root.after(0, _ask_clean)
            finally:
                self.set_running(False)

        threading.Thread(target=worker, daemon=True).start()

    def _run_batch_build(
        self,
        num_videos: int,
        target_sec: float,
        layout: str,
        fps: int,
        loudnorm: bool,
        skip_used: bool,
        intermission: IntermissionConfig,
        transform: VideoTransformConfig,
        max_workers: int = 4,
        use_gpu: bool = False,
        split_by_channel: bool = True,
        download_cfg: DownloadConfig = None,
        merge_style: str = "default",
        auto_cleanup_downloads: bool = False,
    ) -> List[str]:
        batch_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self._rate_limit_notified = False
        norm_style = normalize_merge_style(merge_style)

        if split_by_channel:
            ch_cfgs = load_channel_configs(self.base_dir)

            def _on_created(ch_name: str, path: str):
                self._prune_used_from_current_list(skip_used=skip_used)
                self._refresh_history_label()
                self.log(f"==> ✅ XONG KÊNH [{ch_name}]: {path}")

            created = build_per_channel_compilations(
                videos=list(self.videos),
                work_dir=self.base_dir,
                resolve_output_path_for_channel=lambda ch, ch_url, idx, tot, style_tag="", st=batch_stamp: self._get_output_file_path(
                    batch_index=idx,
                    total_batches=tot,
                    batch_stamp=st,
                    channel_name=ch,
                    channel_url=ch_url,
                    style_tag=style_tag,
                ),
                target_duration_sec=target_sec,
                num_videos_per_channel=num_videos,
                per_channel_configs=ch_cfgs,
                layout=layout,
                fps=fps,
                normalize_audio=loudnorm,
                intermission=intermission,
                transform=transform,
                skip_used=skip_used,
                max_workers=max_workers,
                use_gpu=use_gpu,
                download_cfg=download_cfg,
                merge_style=norm_style,
                auto_cleanup_downloads=auto_cleanup_downloads,
                log=self.log,
                progress=self.set_progress,
                stop_check=lambda: self.stop_flag,
                pause_wait=self.wait_if_paused,
                on_clip_used=lambda v, su=skip_used: self._remove_video_from_list(v.video_id, skip_used=su),
                on_video_created=_on_created,
                on_rate_limited=self._handle_rate_limited,
            )
            self._prune_used_from_current_list(skip_used=skip_used)
            self._refresh_history_label()
            return created

        created_files: List[str] = []
        styles_to_run = expand_merge_styles(norm_style)
        multi_style = len(styles_to_run) > 1
        total_outputs = num_videos * len(styles_to_run)
        remaining_pool: List[ShortVideo] = [v for v in self.videos if v.selected]

        for b_idx in range(1, num_videos + 1):
            self.wait_if_paused()
            if self.stop_flag:
                break

            if not remaining_pool:
                self.log(f"[!] Hết nguồn clip mới ở video {b_idx}/{num_videos}. Dừng đợt xuất.")
                break

            batch_pool = list(remaining_pool)
            batch_used_map: Dict[str, ShortVideo] = {}
            batch_created: List[str] = []

            for st_idx, st_code in enumerate(styles_to_run):
                self.wait_if_paused()
                if self.stop_flag:
                    break

                st_tag = MERGE_STYLE_FILE_TAGS.get(st_code, st_code) if multi_style else ""
                out_idx = (b_idx - 1) * len(styles_to_run) + st_idx + 1
                out_path = self._get_output_file_path(
                    batch_index=b_idx,
                    total_batches=num_videos,
                    batch_stamp=batch_stamp,
                    style_tag=st_tag,
                )
                self.log(f"📁 Thư mục lưu video: {os.path.dirname(out_path)}")
                if total_outputs > 1:
                    self.log(
                        f"\n========== BẮT ĐẦU XUẤT VIDEO {out_idx}/{total_outputs}: {os.path.basename(out_path)} =========="
                    )

                def batch_prog(pct: float, status: str, idx=out_idx, total=total_outputs):
                    if total > 1:
                        overall = ((idx - 1) + (pct / 100.0)) / total * 100.0
                        self.set_progress(overall, f"[Video {idx}/{total}] {status}")
                    else:
                        self.set_progress(pct, status)

                used_in_style: List[ShortVideo] = []
                res = build_timed_compilation(
                    videos=list(batch_pool),
                    output_path=out_path,
                    work_dir=self.base_dir,
                    target_duration_sec=target_sec,
                    layout=layout,
                    fps=fps,
                    normalize_audio=loudnorm,
                    intermission=intermission,
                    transform=transform,
                    auto_cleanup_downloads=auto_cleanup_downloads and (not multi_style),
                    mark_history=not multi_style,
                    skip_used=skip_used,
                    max_workers=max_workers,
                    use_gpu=use_gpu,
                    download_cfg=download_cfg,
                    merge_style=st_code,
                    used_videos_out=used_in_style,
                    log=self.log,
                    progress=batch_prog,
                    stop_check=lambda: self.stop_flag,
                    pause_wait=self.wait_if_paused,
                    on_clip_used=(
                        None
                        if multi_style
                        else (lambda v, su=skip_used: self._remove_video_from_list(v.video_id, skip_used=su))
                    ),
                    resolve_output_path=lambda idx=b_idx, total=num_videos, st=batch_stamp, tg=st_tag: self._get_output_file_path(
                        batch_index=idx, total_batches=total, batch_stamp=st, style_tag=tg
                    ),
                    on_rate_limited=self._handle_rate_limited,
                )

                if res:
                    batch_created.append(res)
                    created_files.append(res)
                    for uv in used_in_style:
                        batch_used_map[uv.video_id] = uv
                    if not multi_style:
                        self._prune_used_from_current_list(skip_used=skip_used)
                        self._refresh_history_label()
                    if total_outputs > 1:
                        self.log(f"==> XONG VIDEO {out_idx}/{total_outputs}: {res}")
                elif not multi_style or (st_idx == 0 and not batch_created):
                    break

            if batch_created:
                if batch_used_map:
                    used_ids_ep = set(batch_used_map.keys())
                    remaining_pool = [v for v in remaining_pool if v.video_id not in used_ids_ep]
                if multi_style:
                    used_list = list(batch_used_map.values())
                    if used_list:
                        total_hist = mark_videos_as_used(self.base_dir, used_list, batch_created[-1])
                        self.log(
                            f"Đã lưu {len(used_list)} video dùng chung cho {len(batch_created)} kiểu ghép "
                            f"vào lịch sử chống trùng (tổng: {total_hist} video)."
                        )
                        if auto_cleanup_downloads:
                            del_cnt, freed_b = cleanup_downloaded_videos(
                                self.base_dir, [v.video_id for v in used_list]
                            )
                            if del_cnt > 0:
                                self.log(
                                    f"🧹 Đã tự xóa {del_cnt} clip nguồn sau khi xong {len(batch_created)} kiểu ghép "
                                    f"(giải phóng {freed_b / (1024 * 1024):.1f} MB)."
                                )
                    self._prune_used_from_current_list(skip_used=skip_used)
                    self._refresh_history_label()
            else:
                if not self.stop_flag:
                    self.log(f"[!] Không thể tạo tiếp video {b_idx}/{num_videos} (hết clip mới hoặc lỗi). Dừng đợt xuất.")
                break

        return created_files

    def _calc_expected_total_outputs(
        self,
        vids: List[ShortVideo],
        default_eps: int,
        split: bool,
        default_merge_style: str,
    ) -> int:
        default_norm = normalize_merge_style(default_merge_style)
        if not split:
            return max(1, default_eps * len(expand_merge_styles(default_norm)))
        cfgs = load_channel_configs(self.base_dir)
        total = 0
        for _, ch_vids in group_videos_by_channel(vids):
            ch_u = next((v.source_url for v in ch_vids if v.source_url), "")
            c = cfgs.get(ch_u.lower()) if ch_u else None
            eps = int(c["num_videos"]) if (c and c.get("num_videos")) else default_eps
            ch_ms = normalize_merge_style((c.get("merge_style") if c else None) or default_norm)
            total += max(1, eps) * len(expand_merge_styles(ch_ms))
        return max(1, total)

    def on_build_selected(self):
        if self.is_running:
            return
        if self._auth_busy or self._update_busy:
            messagebox.showwarning("Đang bận", "Vui lòng chờ quá trình đăng nhập YouTube hoặc cập nhật tool hoàn tất trước.")
            return
        selected = [v for v in self.videos if v.selected]
        if not selected:
            messagebox.showwarning("Chưa có nguồn", "Hãy bấm 'Quét kênh trước' hoặc 'Tự động 1 chạm'.")
            return

        self._save_output_dir_setting()
        target_sec = max(10.0, self._parse_float(self.target_min_var, 60.0) * 60.0)
        num_videos = max(1, self._parse_int(self.num_videos_var, 1))
        layout = self.layout_map[self.layout_var.get()]
        fps = int(self.fps_var.get())
        loudnorm = self.loudnorm_var.get()
        skip_used = self.skip_used_var.get()
        workers = self._get_workers()
        use_gpu = self.use_gpu_var.get()
        split_by_channel = self.split_by_channel_var.get()
        merge_style = self.merge_style_map.get(self.merge_style_var.get(), "default")
        auto_cleanup_downloads = self.auto_cleanup_dl_var.get()
        download_cfg = self._get_download_config()
        intermission = self._get_intermission_config()
        transform = self._get_transform_config()

        self.set_running(True)

        def worker():
            try:
                expected_total = self._calc_expected_total_outputs(
                    self.videos, num_videos, split_by_channel, merge_style
                )
                created = self._run_batch_build(
                    num_videos=num_videos,
                    target_sec=target_sec,
                    layout=layout,
                    fps=fps,
                    loudnorm=loudnorm,
                    skip_used=skip_used,
                    intermission=intermission,
                    transform=transform,
                    max_workers=workers,
                    use_gpu=use_gpu,
                    split_by_channel=split_by_channel,
                    download_cfg=download_cfg,
                    merge_style=merge_style,
                    auto_cleanup_downloads=auto_cleanup_downloads,
                )
                if created:
                    summary = "\n".join(created)
                    short_note = ""
                    if len(created) < expected_total and not self.stop_flag:
                        short_note = f"\n\n⚠ Lưu ý: Hết nguồn clip mới nên chỉ tạo được {len(created)}/{expected_total} video. Hãy thêm kênh mới!"
                    self.set_progress(100, f"Hoàn thành! Đã xuất {len(created)}/{expected_total} video.")
                    self.root.after(
                        0,
                        lambda msg=f"Đã tạo thành công {len(created)}/{expected_total} video:\n\n{summary}{short_note}": messagebox.showinfo(
                            "Hoàn thành!",
                            msg,
                        ),
                    )
                elif not self.stop_flag:
                    self.set_progress(0, "Hết video mới để ghép!")
                    self.root.after(
                        0,
                        lambda: messagebox.showwarning(
                            "Hết video mới",
                            "Tất cả video trong danh sách đã được dùng trước đó hoặc không có clip mới nào để ghép!\nHãy bấm 'Quét kênh trước' hoặc thêm kênh YouTube mới.",
                        ),
                    )
            finally:
                self.set_running(False)

        threading.Thread(target=worker, daemon=True).start()

    def on_auto_all(self):
        if self.is_running:
            return
        if self._auth_busy or self._update_busy:
            messagebox.showwarning("Đang bận", "Vui lòng chờ quá trình đăng nhập YouTube hoặc cập nhật tool hoàn tất trước.")
            return
        channels = self._get_channel_inputs()
        if not channels:
            messagebox.showwarning("Chưa nhập kênh", "Vui lòng dán ít nhất 1 link kênh YouTube hoặc @handle vào ô số 1.")
            return

        self._save_output_dir_setting()
        min_views = self._parse_int(self.min_views_var, 1_000_000)
        max_per_ch = max(10, self._parse_int(self.max_per_ch_var, 300))
        target_sec = max(10.0, self._parse_float(self.target_min_var, 60.0) * 60.0)
        num_videos = max(1, self._parse_int(self.num_videos_var, 1))
        skip_used = self.skip_used_var.get()
        exclude_ids = load_used_video_ids(self.base_dir) if skip_used else None
        layout = self.layout_map[self.layout_var.get()]
        fps = int(self.fps_var.get())
        loudnorm = self.loudnorm_var.get()
        workers = self._get_workers()
        use_gpu = self.use_gpu_var.get()
        split_by_channel = self.split_by_channel_var.get()
        merge_style = self.merge_style_map.get(self.merge_style_var.get(), "default")
        auto_cleanup_downloads = self.auto_cleanup_dl_var.get()
        per_ch_min_views = self._get_per_channel_min_views()
        download_cfg = self._get_download_config()
        intermission = self._get_intermission_config()
        transform = self._get_transform_config()

        self.set_running(True)

        def worker():
            try:
                found = scan_channels_shorts(
                    channel_inputs=channels,
                    min_views=min_views,
                    max_per_channel=max_per_ch,
                    exclude_ids=exclude_ids,
                    work_dir=self.base_dir,
                    skip_exhausted=skip_used,
                    max_workers=workers,
                    per_channel_min_views=per_ch_min_views,
                    download_cfg=download_cfg,
                    log=self.log,
                    progress=self.set_progress,
                    stop_check=lambda: self.stop_flag,
                    pause_wait=self.wait_if_paused,
                    on_summary=self._update_channel_alert,
                )
                self._refresh_history_label()
                if self.stop_flag:
                    return
                if not found:
                    self.set_progress(0, "Không tìm thấy Shorts nào đạt điều kiện.")
                    self.root.after(
                        0,
                        lambda: messagebox.showwarning(
                            "Không tìm thấy Shorts",
                            "Không có Shorts nào đạt mức view tối thiểu từ các kênh đã nhập. Hãy thêm kênh hoặc giảm mức view.",
                        ),
                    )
                    return

                self.videos = found
                self._refresh_tree()

                expected_total = self._calc_expected_total_outputs(
                    self.videos, num_videos, split_by_channel, merge_style
                )
                created = self._run_batch_build(
                    num_videos=num_videos,
                    target_sec=target_sec,
                    layout=layout,
                    fps=fps,
                    loudnorm=loudnorm,
                    skip_used=skip_used,
                    intermission=intermission,
                    transform=transform,
                    max_workers=workers,
                    use_gpu=use_gpu,
                    split_by_channel=split_by_channel,
                    download_cfg=download_cfg,
                    merge_style=merge_style,
                    auto_cleanup_downloads=auto_cleanup_downloads,
                )
                if created:
                    summary = "\n".join(created)
                    short_note = ""
                    if len(created) < expected_total and not self.stop_flag:
                        short_note = f"\n\n⚠ Lưu ý: Hết nguồn clip mới nên chỉ tạo được {len(created)}/{expected_total} video. Hãy thêm kênh mới!"
                    self.set_progress(100, f"Hoàn thành! Đã xuất {len(created)}/{expected_total} video.")
                    self.root.after(
                        0,
                        lambda msg=f"Đã tạo thành công {len(created)}/{expected_total} video:\n\n{summary}{short_note}": messagebox.showinfo(
                            "Hoàn thành!",
                            msg,
                        ),
                    )
                elif not self.stop_flag:
                    self.set_progress(0, "Hết video mới để ghép!")
                    self.root.after(
                        0,
                        lambda: messagebox.showwarning(
                            "Hết video mới",
                            "Tất cả video trong danh sách đã được dùng trước đó hoặc không có clip mới nào để ghép!\nHãy bấm 'Quét kênh trước' hoặc thêm kênh YouTube mới.",
                        ),
                    )
            finally:
                self.set_running(False)

        threading.Thread(target=worker, daemon=True).start()


def _hide_own_console_window(
    env: Optional[Dict[str, str]] = None,
    kernel32: Any = None,
    user32: Any = None,
    platform_name: Optional[str] = None,
) -> bool:
    """Tự ẩn cửa sổ CMD riêng của tiến trình khi chạy bằng python.exe (không ẩn terminal dùng chung)."""
    if (platform_name or os.name) != "nt":
        return False
    eff_env = os.environ if env is None else env
    if str(eff_env.get("TOOL_SHOW_CONSOLE", "")).strip().lower() in {"1", "true", "yes"}:
        return False
    try:
        k32 = kernel32 if kernel32 is not None else ctypes.windll.kernel32
        u32 = user32 if user32 is not None else ctypes.windll.user32
        hwnd = k32.GetConsoleWindow()
        if not hwnd:
            return False
        proc_buf = (ctypes.c_uint * 4)()
        proc_count = k32.GetConsoleProcessList(proc_buf, 4)
        if proc_count == 1:
            u32.ShowWindow(hwnd, 0)  # SW_HIDE
            return True
    except Exception:
        return False
    return False


def _show_startup_error(
    exc: BaseException,
    base_dir: str = "",
    show_dialog: bool = True,
    user32: Any = None,
) -> str:
    """Ghi lỗi khởi động vào startup_error.log và hiển thị hộp thoại khi chạy ẩn dưới pythonw.exe."""
    target_dir = base_dir or os.path.dirname(os.path.abspath(__file__))
    log_path = os.path.join(target_dir, "startup_error.log")
    tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"\n=== [{stamp}] ===\n{tb_text}\n")
    except Exception:
        pass
    if show_dialog and os.name == "nt":
        try:
            u32 = user32 if user32 is not None else ctypes.windll.user32
            msg = f"Không thể mở tool:\n{exc}\n\nChi tiết đã lưu tại:\n{log_path}"
            u32.MessageBoxW(0, msg, "Lỗi khởi động Tool", 0x10)
        except Exception:
            pass
    return log_path


def _suppress_child_console_windows():
    """Ngăn mọi tiến trình con (yt-dlp gọi ffmpeg/deno/node) làm nháy cửa sổ CMD đen khi chạy bằng pythonw."""
    if os.name != "nt":
        return
    orig_popen = subprocess.Popen

    class _NoWindowPopen(orig_popen):
        def __init__(self, *args, **kwargs):
            if "creationflags" not in kwargs or kwargs["creationflags"] is None:
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            else:
                kwargs["creationflags"] |= subprocess.CREATE_NO_WINDOW
            super().__init__(*args, **kwargs)

    subprocess.Popen = _NoWindowPopen


def main():
    _hide_own_console_window()
    _suppress_child_console_windows()
    _enable_windows_dpi_awareness()
    try:
        root = tk.Tk()
        app = ShortsCompilerApp(root)
        root.mainloop()
    except Exception as exc:
        _show_startup_error(exc, base_dir=os.path.dirname(os.path.abspath(__file__)))
        raise


if __name__ == "__main__":
    main()
