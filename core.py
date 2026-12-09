import inspect
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import quote_plus

import yt_dlp
import yt_auth


_VIEWS_NUMBER_RE = re.compile(
    r"(?P<num>\d+(?:[.,]\d+)*)\s*"
    r"(?P<unit>billion|million|thousand|triệu|trieu|tr|nghìn|ngàn|tỷ|tỉ|k|m|b|n|t)?\s*"
    r"(?:views?|lượt\s*xem)\b",
    re.IGNORECASE,
)


def parse_views_text(raw: Any) -> Optional[int]:
    """Chuyển chuỗi lượt xem YouTube (Anh & Việt: '73K views', '2.9M views', '2,9 triệu lượt xem'...) thành int."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    low = s.lower()
    if "no views" in low or "không có lượt xem" in low:
        return 0

    matches = list(_VIEWS_NUMBER_RE.finditer(s))
    if not matches:
        return None
    # Lấy khớp cuối cùng để tránh nhầm số trong tiêu đề video kiểu "500 views challenge, 2.3M views - play Short"
    m = matches[-1]
    num_str = m.group("num")
    unit = (m.group("unit") or "").strip().lower()

    mult_map = {
        "": 1,
        "k": 1_000,
        "n": 1_000,
        "thousand": 1_000,
        "nghìn": 1_000,
        "ngàn": 1_000,
        "m": 1_000_000,
        "tr": 1_000_000,
        "triệu": 1_000_000,
        "trieu": 1_000_000,
        "million": 1_000_000,
        "b": 1_000_000_000,
        "t": 1_000_000_000,
        "tỷ": 1_000_000_000,
        "tỉ": 1_000_000_000,
        "billion": 1_000_000_000,
    }
    mult = mult_map.get(unit, 1)

    if unit:
        # Dạng rút gọn có đơn vị (VD: "2,9 Tr" hoặc "2.9M") -> dấu phẩy là thập phân
        cleaned = num_str.replace(",", ".")
        try:
            return int(round(float(cleaned) * mult))
        except ValueError:
            return None

    # Không có đơn vị -> bỏ dấu phân cách hàng nghìn (VD: "1,234,567" hoặc "1.234.567")
    digits = re.sub(r"[.,]", "", num_str)
    try:
        return int(digits)
    except ValueError:
        return None


def extract_shorts_lockup_view_count(renderer: Dict[str, Any]) -> Optional[int]:
    """Trích xuất lượt xem từ shortsLockupViewModel (hỗ trợ cả schema cũ secondaryText lẫn schema mới secondRow.metadataParts và accessibilityText)."""
    if not isinstance(renderer, dict):
        return None
    ov = renderer.get("overlayMetadata")
    if isinstance(ov, dict):
        # 1. Schema cũ: overlayMetadata.secondaryText.content
        sec = ov.get("secondaryText")
        if isinstance(sec, dict):
            vc = parse_views_text(sec.get("content"))
            if vc is not None:
                return vc
        # 2. Schema mới YouTube (12/2026): overlayMetadata.secondRow.metadataParts[].text.content
        second_row = ov.get("secondRow")
        if isinstance(second_row, dict):
            parts = second_row.get("metadataParts") or []
            if isinstance(parts, list):
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    txt_obj = part.get("text")
                    txt_val = txt_obj.get("content") if isinstance(txt_obj, dict) else txt_obj
                    vc = parse_views_text(txt_val)
                    if vc is not None:
                        return vc
    # 3. Fallback: accessibilityText ("..., 73 thousand views - play Short")
    a11y = renderer.get("accessibilityText")
    if a11y:
        vc = parse_views_text(a11y)
        if vc is not None:
            return vc
    return None


def _install_ytdlp_shorts_viewcount_patch() -> bool:
    """Vá runtime cho yt-dlp YoutubeTabIE._rich_entries để đọc được view_count trên schema YouTube Shorts mới (secondRow.metadataParts)."""
    try:
        from yt_dlp.extractor.youtube import _tab

        orig = getattr(_tab.YoutubeTabIE, "_rich_entries", None)
        if orig is None:
            return False
        if getattr(orig, "_shorts_vc_patched", False):
            return True

        def _patched_rich_entries(self, rich_grid_renderer):
            slvm = None
            if isinstance(rich_grid_renderer, dict):
                content = rich_grid_renderer.get("content")
                if isinstance(content, dict) and isinstance(content.get("shortsLockupViewModel"), dict):
                    slvm = content["shortsLockupViewModel"]

            for entry in orig(self, rich_grid_renderer):
                if isinstance(entry, dict) and entry.get("view_count") is None and slvm is not None:
                    vc = extract_shorts_lockup_view_count(slvm)
                    if vc is not None:
                        entry["view_count"] = vc
                yield entry

        _patched_rich_entries._shorts_vc_patched = True  # type: ignore[attr-defined]
        _tab.YoutubeTabIE._rich_entries = _patched_rich_entries
        return True
    except Exception:
        return False


_install_ytdlp_shorts_viewcount_patch()

# Tự động thêm thư mục bin/ cục bộ và ~/.deno/bin (nếu có) vào PATH để dùng FFmpeg/FFprobe/Deno portable
_LOCAL_BIN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")
_USER_DENO_BIN = os.path.join(os.path.expanduser("~"), ".deno", "bin")
for _extra_bin in (_LOCAL_BIN_DIR, _USER_DENO_BIN):
    if os.path.isdir(_extra_bin) and _extra_bin.lower() not in os.environ.get("PATH", "").lower():
        os.environ["PATH"] = _extra_bin + os.pathsep + os.environ.get("PATH", "")

_NVENC_AVAILABLE: Optional[bool] = None
_NVENC_LOCK = threading.Lock()
_ACTIVE_PROCS: Set[subprocess.Popen] = set()
_ACTIVE_PROCS_LOCK = threading.Lock()
_HISTORY_LOCK = threading.RLock()
_EXHAUSTED_LOCK = threading.RLock()
_CH_CFG_LOCK = threading.RLock()
_DL_PACE_LOCK = threading.Lock()
_LAST_REAL_DL_MONO: float = 0.0


def _reset_download_pace_for_test() -> None:
    global _LAST_REAL_DL_MONO
    with _DL_PACE_LOCK:
        _LAST_REAL_DL_MONO = 0.0


@dataclass
class DownloadConfig:
    cookies_mode: str = "none"   # "none", "account", "file", "chrome", "edge", "firefox", "brave"
    cookies_file: str = ""
    delay_sec: float = 1.5       # Giãn cách (giây) giữa các lần tải thật từ YouTube để tránh 429
    max_consecutive_rate_limits: int = 3
    account_work_dir: str = ""


def is_youtube_rate_limit_error(err_msg: str) -> bool:
    """Nhận diện các lỗi YouTube chặn giới hạn tần suất (HTTP 429) hoặc yêu cầu xác thực bot."""
    s = (err_msg or "").lower()
    return any(
        token in s
        for token in (
            "http error 429",
            "too many requests",
            "sign in to confirm",
            "not a bot",
            "cookies are no longer valid",
            "429:",
        )
    )


def apply_cookie_opts(ydl_opts: Dict[str, Any], download_cfg: Optional[DownloadConfig]) -> None:
    """Gắn tùy chọn cookies (tài khoản đã đăng nhập, file cookies.txt, hoặc trình duyệt) vào cấu hình yt-dlp."""
    if not download_cfg:
        return
    mode = (download_cfg.cookies_mode or "none").strip().lower()
    if mode == "account":
        work_dir = (download_cfg.account_work_dir or "").strip() or os.path.dirname(os.path.abspath(__file__))
        acct_ck = yt_auth.get_account_cookies_path(work_dir)
        if os.path.isfile(acct_ck):
            ydl_opts["cookiefile"] = os.path.normpath(acct_ck)
    elif mode == "file":
        raw_path = (download_cfg.cookies_file or "").strip().strip('"').strip("'").strip()
        if raw_path and os.path.isfile(raw_path):
            ydl_opts["cookiefile"] = os.path.normpath(raw_path)
    elif mode in {"chrome", "edge", "firefox", "brave"}:
        ydl_opts["cookiesfrombrowser"] = (mode,)


def cancel_active_ffmpeg_processes() -> int:
    """Ngắt ngay toàn bộ tiến trình FFmpeg đang chạy khi người dùng bấm Dừng hẳn."""
    with _ACTIVE_PROCS_LOCK:
        procs = list(_ACTIVE_PROCS)
    killed = 0
    for p in procs:
        try:
            if p.poll() is None:
                p.terminate()
                killed += 1
        except Exception:
            pass
    return killed


def _run_ffmpeg_cancellable(
    cmd: List[str],
    stop_check: Optional[Callable[[], bool]] = None,
) -> Tuple[int, str]:
    """Chạy tiến trình FFmpeg có đăng ký quản lý để có thể dừng tức thì khi cần."""
    if stop_check and stop_check():
        return -1, "Cancelled before start"
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.add(proc)
    try:
        _, stderr_txt = proc.communicate()
        return proc.returncode, (stderr_txt or "")
    finally:
        with _ACTIVE_PROCS_LOCK:
            _ACTIVE_PROCS.discard(proc)


def detect_nvenc_support(force_recheck: bool = False) -> bool:
    """Kiểm tra thực tế xem máy có hỗ trợ mã hóa phần cứng NVIDIA h264_nvenc không (có cache)."""
    global _NVENC_AVAILABLE
    with _NVENC_LOCK:
        if _NVENC_AVAILABLE is not None and not force_recheck:
            return _NVENC_AVAILABLE
        if not check_ffmpeg():
            _NVENC_AVAILABLE = False
            return False
        cmd = [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1:r=30",
            "-frames:v", "1",
            "-c:v", "h264_nvenc",
            "-f", "null", "-",
        ]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            _NVENC_AVAILABLE = (res.returncode == 0)
        except Exception:
            _NVENC_AVAILABLE = False
        return _NVENC_AVAILABLE


LogCallback = Callable[[str], None]
ProgressCallback = Callable[[float, str], None]

DEFAULT_INTERMISSION_IMAGE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "assets", "intermission.png"
)
USED_HISTORY_FILENAME = "used_videos.json"
EXHAUSTED_CHANNELS_FILENAME = "exhausted_channels.json"
CHANNELS_FILENAME = "channels.txt"
SETTINGS_FILENAME = "settings.json"
CHANNEL_CONFIGS_FILENAME = "channel_configs.json"


def normalize_output_dir(raw: str, default_dir: str) -> str:
    """Chuẩn hóa đường dẫn thư mục lưu (bỏ khoảng trắng và dấu ngoặc kép bao ngoài nếu dán từ Copy as path)."""
    cleaned = (raw or "").strip().strip('"').strip("'").strip()
    if not cleaned:
        return os.path.normpath(default_dir)
    return os.path.normpath(cleaned)


def resolve_safe_output_dir(raw: str, default_dir: str) -> str:
    """Chuẩn hóa thư mục lưu và tự quay về default_dir nếu ổ đĩa đích không tồn tại trên máy hiện tại."""
    candidate = normalize_output_dir(raw, default_dir)
    drive, _ = os.path.splitdrive(candidate)
    if drive and not os.path.exists(drive + os.sep):
        return os.path.normpath(default_dir)
    return candidate


def recommend_worker_count(nvenc_available: bool, cpu_count: Optional[int] = None) -> str:
    """Tự đề xuất số luồng xử lý an toàn, tương thích phần cứng máy mới (tránh treo máy CPU yếu)."""
    cores = max(1, int(cpu_count if cpu_count is not None else (os.cpu_count() or 4)))
    if nvenc_available:
        if cores >= 8:
            return "4"
        if cores >= 6:
            return "3"
        return "2"
    if cores <= 2:
        return "1"
    if cores <= 4:
        return "2"
    if cores <= 8:
        return "3"
    return "4"


def load_app_settings(work_dir: str) -> Dict[str, Any]:
    """Đọc cấu hình đã lưu của app (VD: output_dir, workers, use_gpu)."""
    path = os.path.join(work_dir, SETTINGS_FILENAME)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_app_settings(work_dir: str, updates: Dict[str, Any]) -> None:
    """Lưu/cập nhật cấu hình của app vào settings.json (ghi nguyên tử chống lỗi file)."""
    path = os.path.join(work_dir, SETTINGS_FILENAME)
    data = load_app_settings(work_dir)
    data.update(updates)
    try:
        tmp_path = f"{path}.{threading.get_ident()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        pass


def get_channel_configs_path(work_dir: str) -> str:
    return os.path.join(work_dir, CHANNEL_CONFIGS_FILENAME)


def load_channel_configs(work_dir: str) -> Dict[str, Dict[str, Any]]:
    """Đọc cấu hình riêng theo từng kênh từ channel_configs.json (key là URL /shorts viết thường)."""
    with _CH_CFG_LOCK:
        path = get_channel_configs_path(work_dir)
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {str(k).strip().lower(): v for k, v in data.items() if isinstance(v, dict)}
        except Exception:
            pass
        return {}


def save_channel_configs(work_dir: str, data: Dict[str, Dict[str, Any]]) -> None:
    with _CH_CFG_LOCK:
        path = get_channel_configs_path(work_dir)
        try:
            tmp_path = f"{path}.{threading.get_ident()}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
        except Exception:
            pass


def get_channel_config(work_dir: str, raw_channel: str) -> Optional[Dict[str, Any]]:
    norm = normalize_channel_shorts_url(raw_channel)
    if not norm:
        return None
    data = load_channel_configs(work_dir)
    return data.get(norm.lower())


def set_channel_config(work_dir: str, raw_channel: str, config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Lưu cấu hình riêng cho 1 kênh. Các trường hợp lệ:
      - min_views (int >= 0)
      - target_minutes (float > 0)
      - num_videos (int >= 1)
      - output_dir (str)
      - filename (str)
    Nếu tất cả các trường đều trống -> xóa cấu hình riêng để kênh dùng mặc định.
    """
    norm = normalize_channel_shorts_url(raw_channel)
    if not norm:
        return None
    key = norm.lower()
    cleaned: Dict[str, Any] = {}

    if config.get("min_views") is not None and str(config.get("min_views")).strip() != "":
        try:
            mv = int(str(config["min_views"]).replace(",", "").replace(".", "").strip())
            if mv >= 0:
                cleaned["min_views"] = mv
        except ValueError:
            pass

    if config.get("target_minutes") is not None and str(config.get("target_minutes")).strip() != "":
        try:
            tm = float(str(config["target_minutes"]).replace(",", ".").strip())
            if tm > 0:
                cleaned["target_minutes"] = tm
        except ValueError:
            pass

    if config.get("num_videos") is not None and str(config.get("num_videos")).strip() != "":
        try:
            nv = int(str(config["num_videos"]).replace(",", "").replace(".", "").strip())
            if nv >= 1:
                cleaned["num_videos"] = nv
        except ValueError:
            pass

    raw_dir = str(config.get("output_dir") or "").strip().strip('"').strip("'").strip()
    if raw_dir:
        cleaned["output_dir"] = os.path.normpath(raw_dir)

    raw_fn = str(config.get("filename") or "").strip()
    if raw_fn:
        cleaned["filename"] = raw_fn

    raw_ms = str(config.get("merge_style") or "").strip().lower()
    if raw_ms in VALID_MERGE_STYLES:
        cleaned["merge_style"] = raw_ms

    with _CH_CFG_LOCK:
        data = load_channel_configs(work_dir)
        if not cleaned:
            if key in data:
                del data[key]
                save_channel_configs(work_dir, data)
            return None
        cleaned["url"] = norm
        data[key] = cleaned
        save_channel_configs(work_dir, data)
        return cleaned


def delete_channel_config(work_dir: str, raw_channel: str) -> bool:
    norm = normalize_channel_shorts_url(raw_channel)
    if not norm:
        return False
    key = norm.lower()
    with _CH_CFG_LOCK:
        data = load_channel_configs(work_dir)
        if key in data:
            del data[key]
            save_channel_configs(work_dir, data)
            return True
        return False


def prune_channel_configs(work_dir: str, keep_raw_channels: List[str]) -> int:
    """Xóa các cấu hình kênh cũ không còn nằm trong danh sách kênh đang nhập."""
    keep_keys: Set[str] = set()
    for raw in keep_raw_channels or []:
        norm = normalize_channel_shorts_url(raw)
        if norm:
            keep_keys.add(norm.lower())
    with _CH_CFG_LOCK:
        data = load_channel_configs(work_dir)
        stale_keys = [k for k in data.keys() if k.lower() not in keep_keys]
        if not stale_keys:
            return 0
        for k in stale_keys:
            del data[k]
        save_channel_configs(work_dir, data)
        return len(stale_keys)


def get_exhausted_channels_path(work_dir: str) -> str:
    return os.path.join(work_dir, EXHAUSTED_CHANNELS_FILENAME)


def load_exhausted_channels(work_dir: str) -> Dict[str, dict]:
    """Đọc danh sách các kênh đã lấy hết video theo mức min_views."""
    with _EXHAUSTED_LOCK:
        path = get_exhausted_channels_path(work_dir)
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {}


def save_exhausted_channels(work_dir: str, data: Dict[str, dict]) -> None:
    with _EXHAUSTED_LOCK:
        path = get_exhausted_channels_path(work_dir)
        try:
            tmp_path = f"{path}.{threading.get_ident()}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
        except Exception:
            pass


def mark_channel_exhausted(work_dir: str, ch_url: str, ch_name: str, min_views: int) -> None:
    """Đánh dấu 1 kênh đã lấy hết toàn bộ video đạt >= min_views."""
    with _EXHAUSTED_LOCK:
        key = ch_url.strip().lower()
        data = load_exhausted_channels(work_dir)
        prev = data.get(key)
        # Nếu trước đó đã đánh dấu ở mức min_views thấp hơn (chặt hơn) thì giữ mức thấp hơn
        saved_min = min(int(prev.get("min_views", min_views)), int(min_views)) if isinstance(prev, dict) else int(min_views)
        data[key] = {
            "channel": ch_name,
            "url": ch_url,
            "min_views": saved_min,
            "marked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        save_exhausted_channels(work_dir, data)


def unmark_channel_exhausted(work_dir: str, ch_url: str) -> None:
    with _EXHAUSTED_LOCK:
        key = ch_url.strip().lower()
        data = load_exhausted_channels(work_dir)
        if key in data:
            del data[key]
            save_exhausted_channels(work_dir, data)


def clear_exhausted_channels(work_dir: str) -> None:
    with _EXHAUSTED_LOCK:
        path = get_exhausted_channels_path(work_dir)
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass


def is_channel_exhausted_for(exhausted_map: Dict[str, dict], ch_url: str, min_views: int) -> Optional[dict]:
    """
    Trả về thông tin kênh đã cạn nếu kênh này đã lấy hết video ở mức <= min_views hiện tại.
    Ví dụ: đã lấy hết video >= 5M view -> khi quét ở mức >= 5M hoặc >= 6M sẽ bỏ qua.
    Nếu người dùng hạ xuống >= 1M view -> tự động mở lại để quét tiếp các video 1M-5M!
    """
    info = exhausted_map.get(ch_url.strip().lower())
    if not isinstance(info, dict):
        return None
    try:
        saved_min = int(info.get("min_views", 0))
    except (ValueError, TypeError):
        return None
    if min_views >= saved_min:
        return info
    return None


def load_saved_channels(work_dir: str) -> str:
    path = os.path.join(work_dir, CHANNELS_FILENAME)
    if not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def save_channels_list(work_dir: str, text: str) -> None:
    path = os.path.join(work_dir, CHANNELS_FILENAME)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text.strip() + "\n")
    except Exception:
        pass


def normalize_channel_shorts_url(raw: str) -> Optional[str]:
    """
    Chuẩn hóa mọi định dạng link kênh YouTube hoặc @handle thành URL tab /shorts.
    Hỗ trợ:
      - https://www.youtube.com/@handle
      - https://www.youtube.com/@handle/videos  -> /shorts
      - https://www.youtube.com/@handle/shorts
      - https://www.youtube.com/channel/UC...
      - https://www.youtube.com/c/...
      - https://www.youtube.com/user/...
      - @handle
      - UC... (Channel ID)
    """
    s = raw.strip()
    if not s or s.startswith("#"):
        return None

    # Bỏ query string hoặc fragment nếu có
    s = s.split("?")[0].split("#")[0].rstrip("/")

    if s.startswith("@"):
        return f"https://www.youtube.com/{s}/shorts"

    if re.fullmatch(r"UC[\w-]{20,}", s):
        return f"https://www.youtube.com/channel/{s}/shorts"

    if not s.startswith("http://") and not s.startswith("https://"):
        if "youtube.com/" in s or "youtu.be/" in s:
            s = "https://" + s
        else:
            # Người dùng nhập tên handle không có @
            return f"https://www.youtube.com/@{s}/shorts"

    # Nếu đã có đuôi tab (/videos, /featured, /streams, /playlists, /community, /about, /shorts) thì thay thành /shorts
    s = re.sub(
        r"/(videos|featured|streams|playlists|community|about|shorts)$",
        "",
        s,
        flags=re.IGNORECASE,
    )
    return f"{s}/shorts"


def scan_channels_shorts(
    channel_inputs: List[str],
    min_views: int = 1_000_000,
    max_per_channel: int = 300,
    exclude_ids: Optional[Set[str]] = None,
    work_dir: Optional[str] = None,
    skip_exhausted: bool = True,
    max_workers: int = 4,
    per_channel_min_views: Optional[Dict[str, int]] = None,
    download_cfg: Optional[DownloadConfig] = None,
    log: Optional[LogCallback] = None,
    progress: Optional[ProgressCallback] = None,
    stop_check: Optional[Callable[[], bool]] = None,
    pause_wait: Optional[Callable[[], None]] = None,
    on_summary: Optional[Callable[[dict], None]] = None,
) -> List[ShortVideo]:
    """
    Quét tab /shorts của danh sách các kênh YouTube người dùng cung cấp (hỗ trợ đa luồng),
    lọc các video Shorts có lượt xem >= min_views (mặc định 1 triệu view),
    bỏ qua các video đã dùng ở các lần trước (exclude_ids) và tự động bỏ qua
    các kênh đã lấy hết video đạt mức min_views hiện tại (exhausted_channels.json),
    rồi sắp xếp giảm dần theo lượt xem.
    """
    def _log(msg: str):
        if log:
            log(msg)

    def _prog(pct: float, status: str):
        if progress:
            progress(pct, status)

    urls: List[str] = []
    seen_urls: Set[str] = set()
    for raw in channel_inputs:
        u = normalize_channel_shorts_url(raw)
        if u and u.lower() not in seen_urls:
            seen_urls.add(u.lower())
            urls.append(u)

    if not urls:
        _log("[!] Không có link kênh YouTube nào hợp lệ.")
        return []

    seen_ids: Set[str] = set(exclude_ids) if exclude_ids else set()
    if exclude_ids:
        _log(f"Đang bật chống trùng: tự động bỏ qua {len(exclude_ids)} video đã dùng ở các lần trước.")

    exhausted_map = load_exhausted_channels(work_dir) if (work_dir and skip_exhausted) else {}
    skipped_exhausted_channels = 0
    summary_active: List[Tuple[str, str, int, int]] = []
    summary_exhausted: List[Tuple[str, str, str]] = []
    summary_errors: List[str] = []

    results: List[ShortVideo] = []
    total_est_dur = 0

    if download_cfg and (download_cfg.cookies_mode or "").strip().lower() == "account":
        acct_dir = (download_cfg.account_work_dir or "").strip() or (work_dir or os.path.dirname(os.path.abspath(__file__)))
        yt_auth.ensure_fresh_account_cookies(acct_dir, max_age_sec=1800.0, force=False, log=_log)

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "ignoreerrors": True,
        "playlistend": max_per_channel,
    }
    apply_cookie_opts(ydl_opts, download_cfg)

    mv_overrides: Dict[str, int] = {}
    if per_channel_min_views:
        for k, v in per_channel_min_views.items():
            norm_k = normalize_channel_shorts_url(k) or k.strip()
            try:
                mv_overrides[norm_k.lower()] = max(0, int(v))
            except (ValueError, TypeError):
                pass

    # Lọc trước các kênh đã cạn nguồn trước khi quét song song
    pending_channels: List[Tuple[int, str, int]] = []
    for idx, ch_url in enumerate(urls, start=1):
        ch_min_views = mv_overrides.get(ch_url.lower(), min_views)
        if work_dir and skip_exhausted:
            ex_info = is_channel_exhausted_for(exhausted_map, ch_url, ch_min_views)
            if ex_info:
                skipped_exhausted_channels += 1
                ex_name = ex_info.get("channel") or ch_url
                ex_min = int(ex_info.get("min_views", ch_min_views))
                summary_exhausted.append((ex_name, ch_url, f"đã hết từ trước (>= {ex_min:,} views)"))
                _log(
                    f"[Kênh {idx}/{len(urls)}] ⏭ BỎ QUA '{ex_name}' — "
                    f"đã lấy hết video >= {ex_min:,} views (không hiện lại vào danh sách)."
                )
                continue
        pending_channels.append((idx, ch_url, ch_min_views))

    scan_workers = max(1, min(6, int(max_workers or 1), max(1, len(pending_channels))))
    worker_note = f", {scan_workers} luồng song song" if scan_workers > 1 else ""
    _log(
        f"Bắt đầu quét {len(urls)} kênh YouTube (lọc Shorts >= {min_views:,} views, "
        f"tối đa {max_per_channel} Shorts/kênh{worker_note})..."
    )

    state_lock = threading.Lock()
    completed_cnt = skipped_exhausted_channels

    def _scan_one(idx: int, ch_url: str, ch_min_views: int) -> None:
        nonlocal total_est_dur, completed_cnt
        if pause_wait:
            pause_wait()
        if stop_check and stop_check():
            return

        custom_mv_note = f" [mức view riêng >= {ch_min_views:,}]" if ch_min_views != min_views else ""
        _log(f"[Kênh {idx}/{len(urls)}] Đang quét {ch_url}{custom_mv_note} ...")
        try:
            with yt_dlp.YoutubeDL(dict(ydl_opts)) as ydl:
                info = ydl.extract_info(ch_url, download=False)
        except Exception as e:
            with state_lock:
                summary_errors.append(ch_url)
                completed_cnt += 1
                _prog((completed_cnt / max(1, len(urls))) * 95.0, f"Đã quét {completed_cnt}/{len(urls)} kênh...")
            _log(f"  [!] Lỗi quét kênh {ch_url}: {e}")
            return

        if not info or "entries" not in info:
            with state_lock:
                summary_errors.append(ch_url)
                completed_cnt += 1
                _prog((completed_cnt / max(1, len(urls))) * 95.0, f"Đã quét {completed_cnt}/{len(urls)} kênh...")
            _log(f"  [!] Không lấy được danh sách Shorts từ {ch_url} (kiểm tra lại link kênh).")
            return

        ch_name = info.get("channel") or info.get("uploader") or info.get("title") or ch_url
        ch_id = info.get("channel_id") or ""
        entries = info.get("entries") or []
        local_matched: List[ShortVideo] = []
        local_dur = 0
        skipped_used = 0
        missing_views_cnt = 0
        interrupted = False

        for entry in entries:
            if pause_wait:
                pause_wait()
            if stop_check and stop_check():
                interrupted = True
                break
            if not entry:
                continue

            vid = entry.get("id")
            if not vid:
                continue

            view_count = entry.get("view_count")
            if view_count is None:
                missing_views_cnt += 1
            try:
                views = int(view_count) if view_count is not None else 0
            except (ValueError, TypeError):
                views = 0

            if views < ch_min_views:
                continue

            with state_lock:
                if vid in seen_ids:
                    skipped_used += 1
                    continue
                seen_ids.add(vid)

            raw_dur = entry.get("duration")
            try:
                dur = int(raw_dur) if raw_dur is not None else 35
            except (ValueError, TypeError):
                dur = 35

            url = entry.get("url") or f"https://www.youtube.com/shorts/{vid}"
            if not str(url).startswith("http"):
                url = f"https://www.youtube.com/shorts/{vid}"

            title = entry.get("title") or f"Short {vid}"
            local_matched.append(
                ShortVideo(
                    video_id=vid,
                    title=title,
                    url=url,
                    view_count=views,
                    duration=dur,
                    channel=entry.get("channel") or ch_name,
                    channel_id=entry.get("channel_id") or ch_id,
                    source_url=ch_url,
                )
            )
            local_dur += dur

        matched = len(local_matched)
        extra = f" (bỏ qua {skipped_used} video đã dùng/trùng)" if skipped_used else ""
        all_views_missing = bool(len(entries) > 0 and missing_views_cnt >= len(entries))

        with state_lock:
            results.extend(local_matched)
            total_est_dur += local_dur
            completed_cnt += 1
            pct = (completed_cnt / max(1, len(urls))) * 95.0
            _prog(pct, f"Đã quét {completed_cnt}/{len(urls)} kênh ({len(results)} Shorts đạt chuẩn)...")
            if not interrupted:
                if matched == 0:
                    if all_views_missing:
                        summary_errors.append(f"{ch_url} (không đọc được lượt xem từ YouTube)")
                    else:
                        summary_exhausted.append((ch_name, ch_url, f"0 video mới >= {ch_min_views:,} views"))
                        if work_dir and skip_exhausted:
                            mark_channel_exhausted(work_dir, ch_url, ch_name, ch_min_views)
                else:
                    summary_active.append((ch_name, ch_url, matched, local_dur))
                    if work_dir and skip_exhausted:
                        unmark_channel_exhausted(work_dir, ch_url)

        if not interrupted:
            if matched == 0:
                if all_views_missing:
                    _log(
                        f"  -> ⚠ Kênh '{ch_name}': quét {len(entries)} Shorts nhưng YouTube không trả về lượt xem "
                        f"(KHÔNG đánh dấu cạn nguồn — hãy chạy Cap_Nhat_YtDlp.bat hoặc thử lại)."
                    )
                elif work_dir and skip_exhausted:
                    _log(
                        f"  -> ⛔ Kênh '{ch_name}': quét {len(entries)} Shorts, 0 video mới >= {ch_min_views:,} views{extra}. "
                        f"ĐÃ HẾT NGUỒN (lần sau tự bỏ qua)."
                    )
                else:
                    _log(
                        f"  -> ⛔ Kênh '{ch_name}': quét {len(entries)} Shorts, 0 video mới >= {ch_min_views:,} views{extra}."
                    )
            else:
                _log(
                    f"  -> ✅ Kênh '{ch_name}': quét {len(entries)} Shorts, lấy được {matched} video "
                    f">= {ch_min_views:,} views (ước lượng ~{format_mmss(local_dur)}){extra}."
                )
        else:
            _log(
                f"  -> Kênh '{ch_name}': quét {len(entries)} Shorts, lấy được {matched} video "
                f">= {ch_min_views:,} views (ước lượng ~{format_mmss(local_dur)}){extra}."
            )

    if scan_workers <= 1:
        for idx, ch_url, ch_mv in pending_channels:
            if stop_check and stop_check():
                _log("Đã dừng quét theo yêu cầu.")
                break
            _scan_one(idx, ch_url, ch_mv)
    else:
        with ThreadPoolExecutor(max_workers=scan_workers) as pool:
            futures = [pool.submit(_scan_one, idx, ch_url, ch_mv) for idx, ch_url, ch_mv in pending_channels]
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception as e:
                    _log(f"  [!] Lỗi luồng quét kênh: {e}")
                if stop_check and stop_check():
                    for pending_fut in futures:
                        pending_fut.cancel()
                    _log("Đã dừng quét theo yêu cầu.")
                    break

    results.sort(key=lambda x: x.view_count, reverse=True)
    skip_note = f" | Đã bỏ qua {skipped_exhausted_channels} kênh cạn nguồn" if skipped_exhausted_channels else ""
    _log(
        f"HOÀN TẤT QUÉT KÊNH: Tìm được {len(results)} Shorts mới >= {min_views:,} views "
        f"(ước lượng ~{format_mmss(total_est_dur)}){skip_note}."
    )

    # In bảng tổng kết kênh rõ ràng để người dùng nhìn thấy ngay kênh nào hết / lỗi + thời lượng từng kênh
    _log("================ TỔNG KẾT KÊNH ================")
    if summary_active:
        _log(f"  ✅ Kênh CÒN nguồn ({len(summary_active)}):")
        for n, _, c, d in summary_active:
            _log(f"     • {n}: {c} clip (ước lượng ~{format_mmss(d)})")
    if summary_exhausted:
        ex_str = ", ".join(n for n, _, _ in summary_exhausted)
        _log(f"  ⛔ Kênh ĐÃ HẾT video >= {min_views:,} views ({len(summary_exhausted)}): {ex_str}")
    if summary_errors:
        _log(f"  ⚠ Link LỖI không phải kênh ({len(summary_errors)}): {', '.join(summary_errors)}")
    _log("===============================================")

    channel_stats = {
        u.lower(): {"channel": n, "count": c, "est_duration": d}
        for n, u, c, d in summary_active
    }

    if on_summary:
        try:
            on_summary(
                {
                    "min_views": min_views,
                    "active": summary_active,
                    "exhausted": summary_exhausted,
                    "errors": summary_errors,
                    "total_shorts": len(results),
                    "est_duration": total_est_dur,
                    "channel_stats": channel_stats,
                }
            )
        except Exception:
            pass
    return results


def get_history_path(work_dir: str) -> str:
    return os.path.join(work_dir, USED_HISTORY_FILENAME)


def load_used_video_ids(work_dir: str) -> Set[str]:
    with _HISTORY_LOCK:
        path = get_history_path(work_dir)
        if not os.path.exists(path):
            return set()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return set(data.keys())
            if isinstance(data, list):
                return set(str(x) for x in data)
        except Exception:
            pass
        return set()


def mark_videos_as_used(work_dir: str, used_list: List["ShortVideo"], output_path: str) -> int:
    with _HISTORY_LOCK:
        path = get_history_path(work_dir)
        data: Dict[str, dict] = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}

        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        out_name = os.path.basename(output_path)
        for v in used_list:
            data[v.video_id] = {
                "title": v.title,
                "channel": v.channel,
                "views": v.view_count,
                "used_at": now_str,
                "output_file": out_name,
            }

        try:
            tmp_path = f"{path}.{threading.get_ident()}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
        except Exception:
            pass
        return len(data)


def clear_used_video_history(work_dir: str) -> None:
    with _HISTORY_LOCK:
        path = get_history_path(work_dir)
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass


def cleanup_downloaded_videos(work_dir: str, video_ids: Any) -> Tuple[int, int]:
    """Xóa các file clip nguồn trong downloads/ ứng với danh sách video_ids để giải phóng ổ cứng (an toàn đa luồng)."""
    dl_dir = os.path.join(work_dir, "downloads")
    if not os.path.isdir(dl_dir) or not video_ids:
        return 0, 0
    unique_ids = {str(vid).strip() for vid in video_ids if str(vid).strip()}
    deleted = 0
    freed = 0
    for vid in unique_ids:
        for f in Path(dl_dir).glob(f"{vid}.*"):
            if not f.is_file():
                continue
            try:
                sz = f.stat().st_size
                f.unlink()
                deleted += 1
                freed += sz
            except OSError:
                pass
    return deleted, freed


def cleanup_all_downloads_cache(work_dir: str) -> Tuple[int, int]:
    """Xóa toàn bộ các clip nguồn tạm đã tải trong thư mục downloads/."""
    dl_dir = os.path.join(work_dir, "downloads")
    if not os.path.isdir(dl_dir):
        return 0, 0
    deleted = 0
    freed = 0
    for f in Path(dl_dir).iterdir():
        if not f.is_file():
            continue
        try:
            sz = f.stat().st_size
            f.unlink()
            deleted += 1
            freed += sz
        except OSError:
            pass
    return deleted, freed

# Các hậu tố tự động mở rộng khi người dùng nhập chủ đề (VD: "roblox")
QUERY_SUFFIXES = [
    "shorts",
    "#shorts",
    "funny shorts",
    "meme shorts",
    "viral shorts",
    "moments shorts",
    "animation shorts",
    "edit shorts",
    "trend shorts",
    "skit shorts",
    "pov shorts",
    "troll shorts",
    "relatable shorts",
    "fails shorts",
    "best shorts",
    "crazy shorts",
    "story shorts",
    "challenge shorts",
    "gameplay shorts",
    "top shorts",
    "2025 shorts",
    "2026 shorts",
    "2024 shorts",
    "memes",
    "funny",
]


@dataclass
class ShortVideo:
    video_id: str
    title: str
    url: str
    view_count: int
    duration: int
    channel: str = ""
    channel_id: str = ""
    source_url: str = ""
    selected: bool = True
    local_path: Optional[str] = None

    @property
    def views_formatted(self) -> str:
        v = self.view_count or 0
        if v >= 1_000_000_000:
            return f"{v / 1_000_000_000:.2f}B"
        if v >= 1_000_000:
            return f"{v / 1_000_000:.2f}M"
        if v >= 1_000:
            return f"{v / 1_000:.1f}K"
        return str(v)

    @property
    def duration_formatted(self) -> str:
        d = int(self.duration or 0)
        mins, secs = divmod(d, 60)
        return f"{mins}:{secs:02d}"


@dataclass
class IntermissionConfig:
    enabled: bool = True
    image_path: str = DEFAULT_INTERMISSION_IMAGE
    # Lớp phủ lên video đang chạy: mặc định 100% (che kín hình ảnh video, vẫn giữ nguyên tiếng gốc)
    opacity: float = 1.00
    # Trong 20 phút đầu: mỗi 2 phút phủ ảnh 5s
    phase1_end_sec: float = 20 * 60.0
    phase1_interval_sec: float = 2 * 60.0
    phase1_duration_sec: float = 5.0
    # Sau 20 phút: mỗi 5 phút phủ ảnh 8s cho đến hết video
    phase2_interval_sec: float = 5 * 60.0
    phase2_duration_sec: float = 8.0


@dataclass
class VideoTransformConfig:
    enabled: bool = True
    speed: float = 1.05          # Tăng tốc độ phát (VD: 1.05 = tăng 5%)
    zoom_pct: float = 103.0      # Phóng to khung hình (103% = 1.03x)
    color_base: float = 1.03     # Chỉnh màu gốc (contrast & saturation quanh 1.03)
    random_color: bool = True    # Biến thiên màu nhẹ ngẫu nhiên khác nhau cho từng clip
    alternate_flip: bool = True  # Lật ngang (hflip) xen kẽ từng clip


MERGE_STYLE_DEFAULT = "default"
MERGE_STYLE_HOOK_SHUFFLE = "hook_shuffle"
MERGE_STYLE_SMOOTH_NUMBERED = "smooth_numbered"
MERGE_STYLE_REMIX_TRIM = "remix_trim"
MERGE_STYLE_ALL_4 = "all_4"

SINGLE_MERGE_STYLES = (
    MERGE_STYLE_DEFAULT,
    MERGE_STYLE_HOOK_SHUFFLE,
    MERGE_STYLE_SMOOTH_NUMBERED,
    MERGE_STYLE_REMIX_TRIM,
)
VALID_MERGE_STYLES = SINGLE_MERGE_STYLES + (MERGE_STYLE_ALL_4,)

MERGE_STYLE_FILE_TAGS: Dict[str, str] = {
    MERGE_STYLE_DEFAULT: "K0_MacDinh",
    MERGE_STYLE_HOOK_SHUFFLE: "K1_HookDaoTang",
    MERGE_STYLE_SMOOTH_NUMBERED: "K2_MuotDanhSo",
    MERGE_STYLE_REMIX_TRIM: "K3_CatGonRemix",
}

MERGE_STYLE_DISPLAY_NAMES: Dict[str, str] = {
    MERGE_STYLE_DEFAULT: "Mặc định (View giảm dần)",
    MERGE_STYLE_HOOK_SHUFFLE: "Kiểu 1: Hook Đỉnh + Đảo Tầng",
    MERGE_STYLE_SMOOTH_NUMBERED: "Kiểu 2: Chuyển Mượt + Đánh Số (#1, #2)",
    MERGE_STYLE_REMIX_TRIM: "Kiểu 3: Cắt Gọn + Đảo Nhịp Chống Trùng",
    MERGE_STYLE_ALL_4: "⚡ Tất cả 4 kiểu (4 video/kênh)",
}


def normalize_merge_style(raw: Optional[str]) -> str:
    s = str(raw or "").strip().lower()
    return s if s in VALID_MERGE_STYLES else MERGE_STYLE_DEFAULT


def expand_merge_styles(style: Optional[str]) -> List[str]:
    norm = normalize_merge_style(style)
    if norm == MERGE_STYLE_ALL_4:
        return list(SINGLE_MERGE_STYLES)
    return [norm]


def order_videos_for_style(
    videos: List[ShortVideo],
    merge_style: str = MERGE_STYLE_DEFAULT,
    target_duration_sec: Optional[float] = None,
    rng: Optional[random.Random] = None,
) -> List[ShortVideo]:
    """Sắp xếp danh sách clip theo chiến lược của từng kiểu ghép."""
    norm = normalize_merge_style(merge_style)
    items = list(videos)
    if len(items) <= 1 or norm == MERGE_STYLE_DEFAULT:
        return items

    r = rng if rng is not None else random

    if norm == MERGE_STYLE_HOOK_SHUFFLE:
        sorted_desc = sorted(items, key=lambda v: v.view_count, reverse=True)
        hook_n = min(4, len(sorted_desc))
        hooks = sorted_desc[:hook_n]
        rest = sorted_desc[hook_n:]
        if len(rest) <= 1:
            return hooks + rest
        mid = len(rest) // 2
        upper = rest[:mid]
        lower = rest[mid:]
        r.shuffle(upper)
        r.shuffle(lower)
        interleaved: List[ShortVideo] = []
        for idx in range(max(len(upper), len(lower))):
            if idx < len(upper):
                interleaved.append(upper[idx])
            if idx < len(lower):
                interleaved.append(lower[idx])
        return hooks + interleaved

    if norm == MERGE_STYLE_SMOOTH_NUMBERED:
        sorted_desc = sorted(items, key=lambda v: v.view_count, reverse=True)
        if target_duration_sec and target_duration_sec > 0:
            need_sec = target_duration_sec * 1.25
            primary: List[ShortVideo] = []
            acc = 0.0
            for v in sorted_desc:
                primary.append(v)
                acc += max(10, int(v.duration or 30))
                if acc >= need_sec and len(primary) >= min(10, len(sorted_desc)):
                    break
            backup = sorted_desc[len(primary):]
            primary.reverse()  # Leo thang từ view vừa -> Top 1 view ở cuối đoạn chính
            return primary + backup
        sorted_desc.reverse()
        return sorted_desc

    if norm == MERGE_STYLE_REMIX_TRIM:
        shuffled = list(items)
        orig_ids = [v.video_id for v in shuffled]
        for _ in range(5):
            r.shuffle(shuffled)
            if [v.video_id for v in shuffled] != orig_ids:
                break
        return shuffled

    return items


@dataclass
class ClipVariant:
    speed: float = 1.0
    zoom_factor: float = 1.0
    flip_h: bool = False
    contrast: float = 1.0
    saturation: float = 1.0
    brightness: float = 0.0
    gamma: float = 1.0
    hue_deg: float = 0.0
    fade_in_sec: float = 0.0
    fade_out_sec: float = 0.0
    audio_fade_in_sec: float = 0.0
    audio_fade_out_sec: float = 0.0
    badge_text: str = ""


def build_clip_variant(
    cfg: Optional[VideoTransformConfig],
    clip_index: int,
    merge_style: str = MERGE_STYLE_DEFAULT,
    rng: Optional[random.Random] = None,
) -> ClipVariant:
    """Sinh thông số biến đổi riêng cho clip thứ clip_index (giữ cố định suốt các đoạn của cùng 1 clip)."""
    norm_style = normalize_merge_style(merge_style)
    r = rng if rng is not None else random

    if not cfg or not cfg.enabled:
        variant = ClipVariant()
    else:
        spd = max(0.5, min(3.0, float(cfg.speed)))
        zoom = max(1.0, min(1.5, float(cfg.zoom_pct) / 100.0))
        flip_h = bool(cfg.alternate_flip and (clip_index % 2 == 0))
        base_c = max(0.5, min(2.0, float(cfg.color_base)))

        if cfg.random_color:
            contrast = round(base_c + r.uniform(-0.02, 0.03), 3)
            saturation = round(base_c + r.uniform(-0.03, 0.04), 3)
            brightness = round(r.uniform(-0.02, 0.02), 3)
            gamma = round(r.uniform(0.97, 1.03), 3)
            hue_deg = round(r.uniform(-4.5, 4.5), 2)
        else:
            contrast = round(base_c, 3)
            saturation = round(base_c, 3)
            brightness = 0.0
            gamma = 1.0
            hue_deg = 0.0

        variant = ClipVariant(
            speed=spd,
            zoom_factor=zoom,
            flip_h=flip_h,
            contrast=contrast,
            saturation=saturation,
            brightness=brightness,
            gamma=gamma,
            hue_deg=hue_deg,
        )

    if norm_style == MERGE_STYLE_SMOOTH_NUMBERED:
        variant.fade_in_sec = 0.25
        variant.fade_out_sec = 0.25
        variant.audio_fade_in_sec = 0.15
        variant.audio_fade_out_sec = 0.15
        variant.badge_text = f"#{clip_index}"
    elif norm_style == MERGE_STYLE_REMIX_TRIM:
        variant.speed = round(max(0.5, min(3.0, variant.speed + r.uniform(-0.02, 0.02))), 3)
        variant.zoom_factor = round(max(1.0, min(1.5, variant.zoom_factor + r.uniform(-0.015, 0.025))), 3)
        if clip_index > 0 and clip_index % 5 == 0:
            variant.fade_out_sec = 0.15
            variant.audio_fade_out_sec = 0.10
        elif clip_index > 1 and clip_index % 5 == 1:
            variant.fade_in_sec = 0.15
            variant.audio_fade_in_sec = 0.10

    return variant


def _build_atempo_chain(speed: float) -> str:
    """Tạo chuỗi filter atempo hợp lệ cho mọi tốc độ (FFmpeg atempo giới hạn 0.5..2.0 mỗi bước)."""
    if abs(speed - 1.0) < 0.001:
        return ""
    parts: List[str] = []
    rem = speed
    while rem > 2.0:
        parts.append("atempo=2.0")
        rem /= 2.0
    while rem < 0.5:
        parts.append("atempo=0.5")
        rem /= 0.5
    parts.append(f"atempo={rem:.4f}")
    return ",".join(parts)


def check_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def sanitize_filename(name: str, max_len: int = 100) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]', "_", str(name or "")).strip().rstrip(". ")
    cleaned = cleaned[:max_len].rstrip(". ")
    if not cleaned:
        return "shorts_compilation"
    if cleaned.upper() in _WIN_RESERVED_NAMES:
        return f"_{cleaned}"
    return cleaned


def format_mmss(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    hrs, rem = divmod(s, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def get_media_duration(video_path: str) -> float:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        video_path,
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return float((res.stdout or "0").strip())
    except Exception:
        return 0.0


def has_audio_stream(video_path: str) -> bool:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "a",
        "-show_entries", "stream=codec_type",
        "-of", "json",
        video_path,
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        data = json.loads(res.stdout or "{}")
        return len(data.get("streams", [])) > 0
    except Exception:
        return True


def expand_topic_queries(topics: List[str]) -> List[str]:
    """Tự động mở rộng các chủ đề người dùng nhập thành nhiều truy vấn YouTube Shorts."""
    expanded: List[str] = []
    seen: Set[str] = set()
    for raw in topics:
        t = raw.strip()
        if not t:
            continue
        base = re.sub(r"\b#?shorts\b", "", t, flags=re.IGNORECASE).strip() or t
        for suffix in QUERY_SUFFIXES:
            q = f"{base} {suffix}".strip()
            key = q.lower()
            if key not in seen:
                seen.add(key)
                expanded.append(q)
    return expanded


def _extract_valid_shorts_from_url(
    target_url: str,
    max_entries: int,
    seen_ids: Set[str],
    min_views: int,
    min_duration: int,
    max_duration: int,
    stop_check: Optional[Callable[[], bool]] = None,
) -> List[ShortVideo]:
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "ignoreerrors": True,
        "playlistend": max_entries,
    }
    found: List[ShortVideo] = []
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
    except Exception:
        return found

    if not info or "entries" not in info:
        return found

    for entry in info.get("entries") or []:
        if stop_check and stop_check():
            break
        if not entry:
            continue

        vid = entry.get("id")
        if not vid or vid in seen_ids:
            continue

        duration = entry.get("duration")
        view_count = entry.get("view_count")
        url = entry.get("url") or f"https://www.youtube.com/watch?v={vid}"
        title = entry.get("title") or f"Short {vid}"
        channel = entry.get("channel") or entry.get("uploader") or "Unknown"
        channel_id = entry.get("channel_id") or ""

        # Với tab /shorts của kênh, đôi khi yt-dlp extract_flat không trả duration
        # nhưng toàn bộ tab /shorts đều là video ngắn <= 60s (ước lượng 30s nếu thiếu).
        if duration is None:
            if "/shorts" in target_url or "/shorts/" in str(url):
                duration = 30
            else:
                continue

        try:
            duration = int(duration)
        except (ValueError, TypeError):
            continue

        if duration < min_duration or duration > max_duration:
            continue

        try:
            views = int(view_count) if view_count is not None else 0
        except (ValueError, TypeError):
            views = 0

        if views < min_views:
            continue

        if not str(url).startswith("http"):
            url = f"https://www.youtube.com/watch?v={vid}"

        seen_ids.add(vid)
        found.append(
            ShortVideo(
                video_id=vid,
                title=title,
                url=url,
                view_count=views,
                duration=duration,
                channel=channel,
                channel_id=channel_id,
            )
        )
    return found


def search_shorts_for_duration(
    topics: List[str],
    target_duration_sec: float = 3600.0,
    min_views: int = 5_000_000,
    min_duration: int = 5,
    max_duration: int = 65,
    scan_per_query: int = 50,
    mine_channels: bool = True,
    exclude_ids: Optional[Set[str]] = None,
    log: Optional[LogCallback] = None,
    progress: Optional[ProgressCallback] = None,
    stop_check: Optional[Callable[[], bool]] = None,
    pause_wait: Optional[Callable[[], None]] = None,
) -> List[ShortVideo]:
    """
    Tự động tìm kiếm YouTube Shorts theo chủ đề với lượt xem >= min_views
    cho đến khi gom ĐỦ tổng thời lượng (dư 20% phòng lỗi tải) để ghép thành video mục tiêu (mặc định 60 phút).
    Kết hợp 2 giai đoạn:
      1) Mở rộng biến thể từ khóa chủ đề + bộ lọc YouTube Short (<4p) & Sort theo View cao nhất.
      2) Quét sâu tab /shorts của các kênh triệu view vừa tìm được nếu vẫn chưa đủ 60 phút.
    """
    def _log(msg: str):
        if log:
            log(msg)

    def _prog(pct: float, status: str):
        if progress:
            progress(pct, status)

    # Gom dư 20% thời lượng để đảm bảo đủ 60 phút ngay cả khi 1 vài clip lỗi tải hoặc bị cắt
    required_pool_sec = target_duration_sec * 1.20
    seen_ids: Set[str] = set(exclude_ids) if exclude_ids else set()
    if exclude_ids:
        _log(f"Đang bật chế độ chống trùng: tự động bỏ qua {len(exclude_ids)} video đã dùng ở các lần trước.")
    results: List[ShortVideo] = []
    total_dur = 0
    discovered_channels: Dict[str, str] = {}  # channel_id -> channel_name

    queries = expand_topic_queries(topics)
    _log(
        f"Bắt đầu gom nguồn Shorts (>= {min_views:,} views) cho chủ đề {topics}. "
        f"Mục tiêu video: {format_mmss(target_duration_sec)} (gom dự phòng {format_mmss(required_pool_sec)})."
    )

    # --- GIAI ĐOẠN 1: Quét theo các biến thể từ khóa ---
    for idx, q in enumerate(queries, start=1):
        if pause_wait:
            pause_wait()
        if stop_check and stop_check():
            break
        if total_dur >= required_pool_sec:
            break

        pct = min(60.0, (total_dur / max(1.0, required_pool_sec)) * 60.0)
        _prog(pct, f"Đang quét '{q}' — đã gom {format_mmss(total_dur)} / {format_mmss(required_pool_sec)}")
        _log(f"[Tìm kiếm {idx}/{len(queries)}] Quét Top View Shorts: '{q}'...")

        # sp=CAMSAhABGAE%3D -> YouTube: Video + Duration Short (<4 min) + Sort by View Count
        url = f"https://www.youtube.com/results?search_query={quote_plus(q)}&sp=CAMSAhABGAE%3D"
        batch = _extract_valid_shorts_from_url(
            target_url=url,
            max_entries=scan_per_query,
            seen_ids=seen_ids,
            min_views=min_views,
            min_duration=min_duration,
            max_duration=max_duration,
            stop_check=stop_check,
        )

        if batch:
            results.extend(batch)
            added_dur = sum(v.duration for v in batch)
            total_dur += added_dur
            for v in batch:
                if v.channel_id and v.channel_id not in discovered_channels:
                    discovered_channels[v.channel_id] = v.channel
            _log(
                f"  -> +{len(batch)} Shorts (+{format_mmss(added_dur)}). "
                f"Tổng hiện có: {len(results)} clips ({format_mmss(total_dur)})."
            )

    # --- GIAI ĐOẠN 2: Quét sâu tab /shorts của các kênh triệu view vừa phát hiện ---
    if mine_channels and total_dur < required_pool_sec and discovered_channels and not (stop_check and stop_check()):
        _log(
            f"Chưa đủ {format_mmss(required_pool_sec)} ({format_mmss(total_dur)}). "
            f"Chuyển sang quét sâu tab /shorts của {len(discovered_channels)} kênh triệu view vừa tìm được..."
        )
        ch_items = list(discovered_channels.items())
        for c_idx, (cid, cname) in enumerate(ch_items, start=1):
            if pause_wait:
                pause_wait()
            if stop_check and stop_check():
                break
            if total_dur >= required_pool_sec:
                break

            pct = min(95.0, 60.0 + (total_dur / max(1.0, required_pool_sec)) * 35.0)
            _prog(pct, f"Quét kênh '{cname}' — đã gom {format_mmss(total_dur)} / {format_mmss(required_pool_sec)}")
            _log(f"[Quét kênh {c_idx}/{len(ch_items)}] Đang gom Shorts >= {min_views:,} views từ kênh '{cname}'...")

            ch_url = f"https://www.youtube.com/channel/{cid}/shorts"
            batch = _extract_valid_shorts_from_url(
                target_url=ch_url,
                max_entries=120,
                seen_ids=seen_ids,
                min_views=min_views,
                min_duration=min_duration,
                max_duration=max_duration,
                stop_check=stop_check,
            )
            if batch:
                results.extend(batch)
                added_dur = sum(v.duration for v in batch)
                total_dur += added_dur
                _log(
                    f"  -> +{len(batch)} Shorts từ kênh '{cname}' (+{format_mmss(added_dur)}). "
                    f"Tổng hiện có: {len(results)} clips ({format_mmss(total_dur)})."
                )

    # Sắp xếp giảm dần theo lượt xem
    results.sort(key=lambda x: x.view_count, reverse=True)
    _log(
        f"HOÀN TẤT GOM NGUỒN: {len(results)} Shorts >= {min_views:,} views | "
        f"Tổng thời lượng nguồn: {format_mmss(total_dur)}."
    )
    if total_dur < target_duration_sec:
        _log(
            f"[LƯU Ý] Nguồn tìm được ({format_mmss(total_dur)}) ít hơn mục tiêu ({format_mmss(target_duration_sec)}). "
            f"Bạn có thể thêm nhiều chủ đề phụ hơn hoặc giảm nhẹ ngưỡng view tối thiểu."
        )
    return results


def _download_short_with_status(
    video: ShortVideo,
    download_dir: str,
    log: Optional[LogCallback] = None,
    download_cfg: Optional[DownloadConfig] = None,
    stop_check: Optional[Callable[[], bool]] = None,
) -> Tuple[Optional[str], bool, str]:
    """
    Tải một video Short về download_dir dưới dạng .mp4 (có cache, có điều tiết tốc độ toàn cục & cookies).
    Trả về tuple: (local_path_hoac_None, is_rate_limited, error_message).
    """
    global _LAST_REAL_DL_MONO

    def _log(msg: str):
        if log:
            log(msg)

    os.makedirs(download_dir, exist_ok=True)
    expected_path = os.path.join(download_dir, f"{video.video_id}.mp4")

    if os.path.exists(expected_path) and os.path.getsize(expected_path) > 10_000:
        _log(f"[Cache] Đã có sẵn: {video.title[:50]} ({video.views_formatted} views)")
        video.local_path = expected_path
        return expected_path, False, ""

    is_account_mode = bool(download_cfg and (download_cfg.cookies_mode or "").strip().lower() == "account")
    acct_dir = (
        ((download_cfg.account_work_dir or "").strip() if download_cfg else "")
        or os.path.dirname(os.path.abspath(__file__))
    )
    if is_account_mode:
        yt_auth.ensure_fresh_account_cookies(acct_dir, max_age_sec=1800.0, force=False, log=_log)

    outtmpl = os.path.join(download_dir, f"{video.video_id}.%(ext)s")
    ydl_opts: Dict[str, Any] = {
        "format": "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
        "merge_output_format": "mp4",
        "outtmpl": outtmpl,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "retries": 2,
        "fragment_retries": 2,
        "remote_components": ["ejs:github"],
    }
    apply_cookie_opts(ydl_opts, download_cfg)
    delay_sec = max(0.0, float(download_cfg.delay_sec)) if download_cfg else 1.5

    # Điều tiết toàn cục giữa mọi luồng kênh: tránh nhiều luồng bắn request YouTube dồn dập gây 429
    with _DL_PACE_LOCK:
        if stop_check and stop_check():
            return None, False, "Cancelled"
        # Kiểm tra lại cache phòng trường hợp luồng khác vừa tải cùng clip
        if os.path.exists(expected_path) and os.path.getsize(expected_path) > 10_000:
            video.local_path = expected_path
            return expected_path, False, ""

        if delay_sec > 0.0 and _LAST_REAL_DL_MONO > 0.0:
            wait_left = delay_sec - (time.monotonic() - _LAST_REAL_DL_MONO)
            while wait_left > 0.0:
                if stop_check and stop_check():
                    return None, False, "Cancelled"
                time.sleep(min(0.1, wait_left))
                wait_left = delay_sec - (time.monotonic() - _LAST_REAL_DL_MONO)

        _LAST_REAL_DL_MONO = time.monotonic()
        _log(f"Đang tải: {video.title[:52]} ({video.views_formatted} views, {video.duration_formatted})...")
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([video.url])
        except Exception as e:
            err_str = str(e)
            is_rl = is_youtube_rate_limit_error(err_str)
            if is_rl and is_account_mode and not (stop_check and stop_check()):
                refreshed, ref_msg = yt_auth.ensure_fresh_account_cookies(acct_dir, force=True, log=_log)
                # Chỉ thử tải lại nếu thực sự vừa đồng bộ cookie mới (tránh lặp 2x request khi đang trong cooldown)
                if refreshed and "vừa mới làm mới" not in (ref_msg or "").lower():
                    apply_cookie_opts(ydl_opts, download_cfg)
                    try:
                        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                            ydl.download([video.url])
                        err_str = ""
                        is_rl = False
                    except Exception as e2:
                        err_str = str(e2)
                        is_rl = is_youtube_rate_limit_error(err_str)
            if err_str:
                if is_rl:
                    _log(f"  [!] ⛔ Bị YouTube chặn (429 / Bot-check) khi tải {video.video_id}: {err_str[:180]}")
                else:
                    _log(f"  [!] Lỗi tải {video.video_id}: {err_str[:180]}")
                return None, is_rl, err_str

    if os.path.exists(expected_path) and os.path.getsize(expected_path) > 10_000:
        video.local_path = expected_path
        return expected_path, False, ""

    for f in Path(download_dir).glob(f"{video.video_id}.*"):
        if f.suffix.lower() in {".mp4", ".mkv", ".webm"} and f.stat().st_size > 10_000:
            video.local_path = str(f)
            return str(f), False, ""

    _log(f"  [!] Không tìm thấy file sau khi tải {video.video_id}.")
    return None, False, "Missing downloaded file"


def download_short(
    video: ShortVideo,
    download_dir: str,
    log: Optional[LogCallback] = None,
    download_cfg: Optional[DownloadConfig] = None,
    stop_check: Optional[Callable[[], bool]] = None,
) -> Optional[str]:
    """Tải một video Short về download_dir dưới dạng .mp4 (có cache)."""
    path, _, _ = _download_short_with_status(
        video=video,
        download_dir=download_dir,
        log=log,
        download_cfg=download_cfg,
        stop_check=stop_check,
    )
    return path


def _find_drawtext_fontfile() -> str:
    """Tìm font chữ rõ nét trên hệ thống cho bộ lọc FFmpeg drawtext (tránh lỗi fontconfig trên Windows)."""
    candidates = [
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
    ]
    for p in candidates:
        if os.path.isfile(p):
            return p.replace("\\", "/").replace(":", "\\:")
    return ""


def _build_video_filter(
    layout: str,
    fps: int,
    out_label: str = "vout",
    variant: Optional[ClipVariant] = None,
    seg_duration_sec: Optional[float] = None,
    apply_fade_in: bool = False,
    apply_fade_out: bool = False,
) -> str:
    has_zoom = bool(variant and variant.zoom_factor > 1.001)
    if layout == "16:9_blur":
        w, h = 1920, 1080
        base_chain = (
            f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase:flags=bilinear,"
            f"crop={w}:{h},boxblur=25:10,eq=brightness=-0.04[bg];"
            f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=bilinear[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2"
        )
        zoom_fused = False
    elif layout == "16:9_black":
        w, h = 1920, 1080
        if has_zoom:
            zw = max(w + 2, int(round(w * variant.zoom_factor / 2.0) * 2))
            zh = max(h + 2, int(round(h * variant.zoom_factor / 2.0) * 2))
            base_chain = (
                f"[0:v]scale={zw}:{zh}:force_original_aspect_ratio=decrease:flags=bilinear,"
                f"pad={zw}:{zh}:(ow-iw)/2:(oh-ih)/2:black,crop={w}:{h}"
            )
            zoom_fused = True
        else:
            base_chain = (
                f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=bilinear,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black"
            )
            zoom_fused = False
    else:  # 9:16
        w, h = 1080, 1920
        if has_zoom:
            zw = max(w + 2, int(round(w * variant.zoom_factor / 2.0) * 2))
            zh = max(h + 2, int(round(h * variant.zoom_factor / 2.0) * 2))
            base_chain = (
                f"[0:v]scale={zw}:{zh}:force_original_aspect_ratio=decrease:flags=bilinear,"
                f"pad={zw}:{zh}:(ow-iw)/2:(oh-ih)/2:black,crop={w}:{h}"
            )
            zoom_fused = True
        else:
            base_chain = (
                f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=bilinear,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black"
            )
            zoom_fused = False

    fx: List[str] = []
    if variant:
        # 1. Phóng to khung hình (chỉ cần thêm bước riêng nếu layout không gộp sẵn như 16:9_blur)
        if has_zoom and not zoom_fused:
            zw = max(w + 2, int(round(w * variant.zoom_factor / 2.0) * 2))
            zh = max(h + 2, int(round(h * variant.zoom_factor / 2.0) * 2))
            fx.append(f"scale={zw}:{zh}:flags=bilinear,crop={w}:{h}")
        # 2. Lật ngang xen kẽ
        if variant.flip_h:
            fx.append("hflip")
        # 3. Chỉnh màu 1.03 + biến đổi màu ngẫu nhiên nhẹ khác nhau cho từng clip
        if (
            abs(variant.contrast - 1.0) > 0.001
            or abs(variant.saturation - 1.0) > 0.001
            or abs(variant.brightness) > 0.001
            or abs(variant.gamma - 1.0) > 0.001
        ):
            fx.append(
                f"eq=contrast={variant.contrast:.3f}:saturation={variant.saturation:.3f}:"
                f"brightness={variant.brightness:.3f}:gamma={variant.gamma:.3f}"
            )
        if abs(variant.hue_deg) > 0.05:
            fx.append(f"hue=h={variant.hue_deg:.2f}")
        # 4. Tăng tốc độ phát video
        if abs(variant.speed - 1.0) > 0.001:
            fx.append(f"setpts=PTS/{variant.speed:.4f}")

    post_fx: List[str] = []
    if variant and variant.badge_text:
        safe_txt = str(variant.badge_text).replace("\\", "\\\\").replace(":", "\\:").replace("'", "")
        fontfile = _find_drawtext_fontfile()
        font_arg = f"fontfile='{fontfile}':" if fontfile else ""
        post_fx.append(
            f"drawtext={font_arg}text='{safe_txt}':x=36:y=48:fontsize=44:fontcolor=white:"
            f"box=1:boxcolor=black@0.55:boxborderw=12"
        )
    if variant and seg_duration_sec and seg_duration_sec > 0.2:
        if apply_fade_in and variant.fade_in_sec > 0.01:
            fi = min(variant.fade_in_sec, seg_duration_sec * 0.45)
            post_fx.append(f"fade=t=in:st=0:d={fi:.3f}")
        if apply_fade_out and variant.fade_out_sec > 0.01:
            fo = min(variant.fade_out_sec, seg_duration_sec * 0.45)
            st = max(0.0, seg_duration_sec - fo)
            post_fx.append(f"fade=t=out:st={st:.3f}:d={fo:.3f}")

    fx_str = ("," + ",".join(fx)) if fx else ""
    post_str = ("," + ",".join(post_fx)) if post_fx else ""
    return f"{base_chain}{fx_str},fps={fps}{post_str},format=yuv420p,setsar=1[{out_label}]"


def _build_overlay_image_filter(layout: str, opacity: float, input_idx: int = 1) -> str:
    """Tạo lớp phủ ảnh RGBA với độ mờ đục opacity (VD: 0.80 = 80%)."""
    alpha = max(0.05, min(1.0, float(opacity)))
    if layout in ("16:9_blur", "16:9_black"):
        w, h = 1920, 1080
        return (
            f"[{input_idx}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=#404040,"
            f"format=rgba,colorchannelmixer=aa={alpha:.3f}[ov]"
        )
    else:  # 9:16
        w, h = 1080, 1920
        return (
            f"[{input_idx}:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},"
            f"format=rgba,colorchannelmixer=aa={alpha:.3f}[ov]"
        )


def render_image_clip(
    image_path: str,
    output_path: str,
    duration_sec: float,
    layout: str = "9:16",
    fps: int = 30,
    log: Optional[LogCallback] = None,
) -> bool:
    """Tạo 1 clip video tĩnh dài duration_sec từ ảnh chèn, khớp tuyệt đối thông số video/audio."""
    def _log(msg: str):
        if log:
            log(msg)

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    vfilter = _build_video_filter(layout, fps)

    cmd = [
        "ffmpeg", "-y",
        "-loop", "1",
        "-i", image_path,
        "-f", "lavfi",
        "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-t", f"{duration_sec:.3f}",
        "-filter_complex", vfilter,
        "-map", "[vout]",
        "-map", "1:a",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "22",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "44100",
        "-ac", "2",
        "-shortest",
        "-movflags", "+faststart",
        output_path,
    ]
    _log(f"Đang tạo clip ảnh chèn ({duration_sec:.1f}s, {layout}, {fps}fps)...")
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if res.returncode != 0:
            err_tail = (res.stderr or "").strip().splitlines()[-4:]
            _log(f"  [!] Lỗi tạo clip ảnh: {' | '.join(err_tail)}")
            return False
        return True
    except Exception as e:
        _log(f"  [!] Lỗi tạo clip ảnh: {e}")
        return False


@dataclass
class SegmentTask:
    seg_index: int
    video: ShortVideo
    clip_num: int
    input_path: str
    output_path: str
    start_sec: float
    duration_sec: float
    timeline_pos: float
    overlay_image: Optional[str]
    overlay_opacity: float
    variant: ClipVariant
    is_overlay: bool
    audio_exists: Optional[bool] = None
    is_clip_start: bool = True
    is_clip_end: bool = True


def encode_clip_segment(
    input_path: str,
    output_path: str,
    start_sec: float,
    duration_sec: float,
    layout: str = "9:16",
    fps: int = 30,
    normalize_audio: bool = True,
    overlay_image: Optional[str] = None,
    overlay_opacity: float = 1.00,
    variant: Optional[ClipVariant] = None,
    use_gpu: bool = False,
    ffmpeg_threads: Optional[int] = None,
    audio_exists: Optional[bool] = None,
    apply_fade_in: bool = False,
    apply_fade_out: bool = False,
    stop_check: Optional[Callable[[], bool]] = None,
    log: Optional[LogCallback] = None,
) -> bool:
    """
    Cắt & chuẩn hóa đúng đoạn video tương ứng với duration_sec giây đầu ra (sau khi tăng tốc nếu có),
    áp dụng zoom/lật ngang/chỉnh màu/tăng tốc + phủ ảnh (nếu có) trong 1 lần encode duy nhất.
    Tối ưu: -vn cho đoạn phủ ảnh 100%, -hwaccel cuda (có tự fallback giải mã CPU), NVENC p1 giữ chất lượng cao.
    """
    def _log(msg: str):
        if log:
            log(msg)

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    has_audio = has_audio_stream(input_path) if audio_exists is None else bool(audio_exists)
    use_overlay = bool(overlay_image and os.path.exists(overlay_image))
    full_overlay = bool(use_overlay and overlay_opacity >= 0.999)
    speed = variant.speed if (variant and variant.speed > 0) else 1.0
    src_read_sec = duration_sec * speed

    def _build_cmd(with_cuda_decode: bool, force_cpu_encode: bool = False) -> List[str]:
        cmd = ["ffmpeg", "-y"]
        if full_overlay:
            # Che kín 100% hình ảnh -> bỏ giải mã luồng video gốc [0:v], chỉ đọc tiếng [0:a] nhanh gấp 3-4x
            cmd += ["-vn"]
        elif with_cuda_decode and not force_cpu_encode:
            cmd += ["-hwaccel", "cuda"]
        if start_sec > 0.01:
            cmd += ["-ss", f"{start_sec:.3f}"]
        cmd += ["-t", f"{src_read_sec:.3f}", "-i", input_path]

        next_input_idx = 1
        overlay_input_idx = -1
        if use_overlay:
            overlay_input_idx = next_input_idx
            cmd += ["-loop", "1", "-t", f"{duration_sec:.3f}", "-i", overlay_image]
            next_input_idx += 1

        null_audio_idx = -1
        if not has_audio:
            null_audio_idx = next_input_idx
            cmd += ["-f", "lavfi", "-t", f"{duration_sec:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
            next_input_idx += 1

        if use_overlay:
            if full_overlay:
                # Tuyệt đối KHÔNG áp fade đen lên lớp phủ ảnh 100% để ảnh hiển thị liền mạch trọn vẹn đủ số giây (VD 15.00s)
                if layout in ("16:9_blur", "16:9_black"):
                    w, h = 1920, 1080
                    vfilter = (
                        f"[{overlay_input_idx}:v]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=bilinear,"
                        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=#404040,"
                        f"fps={fps},format=yuv420p,setsar=1[vout]"
                    )
                else:
                    w, h = 1080, 1920
                    vfilter = (
                        f"[{overlay_input_idx}:v]scale={w}:{h}:force_original_aspect_ratio=increase:flags=bilinear,"
                        f"crop={w}:{h},"
                        f"fps={fps},format=yuv420p,setsar=1[vout]"
                    )
            else:
                vbase = _build_video_filter(
                    layout,
                    fps,
                    out_label="vbase",
                    variant=variant,
                    seg_duration_sec=duration_sec,
                    apply_fade_in=False,
                    apply_fade_out=False,
                )
                ov_filter = _build_overlay_image_filter(layout, overlay_opacity, input_idx=overlay_input_idx)
                vfilter = f"{vbase};{ov_filter};[vbase][ov]overlay=0:0:shortest=1,fps={fps},format=yuv420p,setsar=1[vout]"
        else:
            vfilter = _build_video_filter(
                layout,
                fps,
                out_label="vout",
                variant=variant,
                seg_duration_sec=duration_sec,
                apply_fade_in=apply_fade_in,
                apply_fade_out=apply_fade_out,
            )

        if has_audio:
            a_parts = ["aresample=44100", "aformat=channel_layouts=stereo"]
            atempo_str = _build_atempo_chain(speed)
            if atempo_str:
                a_parts.append(atempo_str)
            if normalize_audio:
                a_parts.append("loudnorm=I=-14:TP=-1.5:LRA=11")
            # Đảm bảo độ dài audio khớp chính xác duration_sec (chống lệch hình-tiếng cộng dồn khi concat copy)
            a_parts.append(f"apad=whole_dur={duration_sec:.3f}")
            a_parts.append(f"atrim=0:{duration_sec:.3f}")
            a_parts.append("asetpts=PTS-STARTPTS")
            if variant and duration_sec > 0.2:
                if apply_fade_in and variant.audio_fade_in_sec > 0.01:
                    afi = min(variant.audio_fade_in_sec, duration_sec * 0.45)
                    a_parts.append(f"afade=t=in:st=0:d={afi:.3f}")
                if apply_fade_out and variant.audio_fade_out_sec > 0.01:
                    afo = min(variant.audio_fade_out_sec, duration_sec * 0.45)
                    a_parts.append(f"afade=t=out:st={max(0.0, duration_sec - afo):.3f}:d={afo:.3f}")
            afilter = f"[0:a]{','.join(a_parts)}[aout]"
            cmd += [
                "-filter_complex", f"{vfilter};{afilter}",
                "-map", "[vout]",
                "-map", "[aout]",
            ]
        else:
            cmd += [
                "-filter_complex", vfilter,
                "-map", "[vout]",
                "-map", f"{null_audio_idx}:a",
            ]

        if use_gpu and not force_cpu_encode:
            vcodec_args = [
                "-c:v", "h264_nvenc",
                "-preset", "p1",
                "-rc", "vbr",
                "-cq", "23",
                "-b:v", "0",
                "-pix_fmt", "yuv420p",
            ]
        else:
            vcodec_args = [
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "22",
                "-x264-params", "no-info=1",
            ]
            if ffmpeg_threads and ffmpeg_threads > 0:
                vcodec_args += ["-threads", str(int(ffmpeg_threads))]

        cmd += [
            "-t", f"{duration_sec:.3f}",
            "-map_metadata", "-1",
            "-map_chapters", "-1",
            "-fflags", "+bitexact",
            "-flags:v", "+bitexact",
            "-flags:a", "+bitexact",
            *vcodec_args,
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", "44100",
            "-ac", "2",
            "-metadata:s:v:0", "encoder=",
            "-metadata:s:a:0", "encoder=",
            "-metadata:s:v:0", "handler_name=VideoHandler",
            "-metadata:s:a:0", "handler_name=SoundHandler",
            "-movflags", "+faststart",
            output_path,
        ]
        return cmd

    try:
        try_cuda = bool(use_gpu and not full_overlay)
        rc, stderr_txt = _run_ffmpeg_cancellable(_build_cmd(try_cuda), stop_check=stop_check)
        if stop_check and stop_check():
            return False
        if rc != 0 and try_cuda:
            # Một số clip codec/profile lạ không hỗ trợ CUDA decode -> tự fallback giải mã CPU (vẫn encode GPU NVENC)
            rc, stderr_txt = _run_ffmpeg_cancellable(_build_cmd(False), stop_check=stop_check)
            if stop_check and stop_check():
                return False
        if rc != 0 and use_gpu:
            # Nếu GPU NVENC vượt giới hạn phiên song song (GeForce 3-5 session) -> tự fallback CPU libx264 thay vì bỏ mất đoạn
            rc, stderr_txt = _run_ffmpeg_cancellable(_build_cmd(False, force_cpu_encode=True), stop_check=stop_check)
            if stop_check and stop_check():
                return False
        if rc != 0:
            err_tail = stderr_txt.strip().splitlines()[-4:]
            _log(f"  [!] Lỗi FFmpeg ({os.path.basename(input_path)}): {' | '.join(err_tail)}")
            return False
        return True
    except Exception as e:
        _log(f"  [!] Lỗi chạy FFmpeg: {e}")
        return False


def merge_clips(
    segment_paths: List[str],
    output_video_path: str,
    temp_dir: str,
    stop_check: Optional[Callable[[], bool]] = None,
    log: Optional[LogCallback] = None,
) -> bool:
    """Ghép toàn bộ danh sách phân đoạn (video + ảnh chèn) thành 1 file MP4 duy nhất bằng concat copy."""
    def _log(msg: str):
        if log:
            log(msg)

    if not segment_paths:
        _log("Không có phân đoạn nào để ghép.")
        return False

    os.makedirs(os.path.dirname(os.path.abspath(output_video_path)), exist_ok=True)
    concat_file = os.path.join(temp_dir, "concat_list.txt")

    with open(concat_file, "w", encoding="utf-8") as f:
        for p in segment_paths:
            abs_p = os.path.abspath(p).replace("\\", "/").replace("'", "'\\''")
            f.write(f"file '{abs_p}'\n")

    cmd = [
        "ffmpeg",
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", concat_file,
        "-map", "0:v:0",
        "-map", "0:a:0",
        "-c", "copy",
        "-bsf:v", "filter_units=remove_types=6",
        "-map_metadata", "-1",
        "-map_chapters", "-1",
        "-fflags", "+bitexact",
        "-flags:v", "+bitexact",
        "-flags:a", "+bitexact",
        "-metadata", "title=",
        "-metadata", "artist=",
        "-metadata", "comment=",
        "-metadata", "description=",
        "-metadata", "encoder=",
        "-metadata:s:v:0", "encoder=",
        "-metadata:s:a:0", "encoder=",
        "-metadata:s:v:0", "handler_name=VideoHandler",
        "-metadata:s:a:0", "handler_name=SoundHandler",
        "-metadata:s:v:0", "vendor_id=[0][0][0][0]",
        "-metadata:s:a:0", "vendor_id=[0][0][0][0]",
        "-movflags", "+faststart",
        output_video_path,
    ]

    _log(f"Đang ghép {len(segment_paths)} phân đoạn & xóa sạch toàn bộ metadata...")
    try:
        rc, stderr_txt = _run_ffmpeg_cancellable(cmd, stop_check=stop_check)
        if rc != 0 or (stop_check and stop_check()):
            if os.path.exists(output_video_path):
                try:
                    os.remove(output_video_path)
                except OSError:
                    pass
            if not (stop_check and stop_check()):
                err_tail = stderr_txt.strip().splitlines()[-5:]
                _log(f"[!] Lỗi FFmpeg khi ghép: {' | '.join(err_tail)}")
            return False
        final_dur = get_media_duration(output_video_path)
        _log(f"HOÀN TẤT! Video dài {format_mmss(final_dur)} đã lưu tại: {output_video_path}")
        return True
    except Exception as e:
        if os.path.exists(output_video_path):
            try:
                os.remove(output_video_path)
            except OSError:
                pass
        _log(f"[!] Lỗi khi ghép video: {e}")
        return False


def build_timed_compilation(
    videos: List[ShortVideo],
    output_path: str,
    work_dir: str,
    target_duration_sec: float = 3600.0,
    layout: str = "9:16",
    fps: int = 30,
    normalize_audio: bool = True,
    intermission: Optional[IntermissionConfig] = None,
    transform: Optional[VideoTransformConfig] = None,
    cleanup_temp: bool = True,
    auto_cleanup_downloads: bool = False,
    mark_history: bool = True,
    skip_used: bool = True,
    max_workers: int = 4,
    use_gpu: bool = False,
    download_cfg: Optional[DownloadConfig] = None,
    merge_style: str = MERGE_STYLE_DEFAULT,
    used_videos_out: Optional[List[ShortVideo]] = None,
    log: Optional[LogCallback] = None,
    progress: Optional[ProgressCallback] = None,
    stop_check: Optional[Callable[[], bool]] = None,
    pause_wait: Optional[Callable[[], None]] = None,
    on_clip_used: Optional[Callable[[ShortVideo], None]] = None,
    resolve_output_path: Optional[Callable[[], str]] = None,
    on_rate_limited: Optional[Callable[[str], None]] = None,
    external_encode_pool: Optional[ThreadPoolExecutor] = None,
    external_pool_workers: int = 0,
) -> Optional[str]:
    """
    Xây dựng video tổng hợp dài đúng target_duration_sec (mặc định 60 phút = 3600s),
    hỗ trợ tải trước theo đợt + encode phân đoạn đa luồng (CPU libx264 hoặc GPU NVIDIA h264_nvenc),
    tự động PHỦ ẢNH theo lịch 2 giai đoạn rồi ghép concat copy + xóa sạch metadata.
    """
    def _log(msg: str):
        if log:
            log(msg)

    def _prog(pct: float, status: str):
        if progress:
            progress(pct, status)

    if not check_ffmpeg():
        _log("[!] Không tìm thấy ffmpeg/ffprobe trong PATH. Vui lòng cài FFmpeg trước.")
        return None

    selected = [v for v in videos if v.selected]
    if not selected:
        _log("[!] Chưa có video nào được chọn.")
        return None

    # Chốt chặn chống trùng tận gốc ngay trước khi ghép (kể cả khi bấm Ghép nhiều lần từ cùng 1 bảng danh sách)
    if skip_used:
        already_used = load_used_video_ids(work_dir)
        if already_used:
            before_cnt = len(selected)
            selected = [v for v in selected if v.video_id not in already_used]
            skipped_cnt = before_cnt - len(selected)
            if skipped_cnt > 0:
                _log(f"🔒 Chống trùng khi ghép: tự động bỏ qua {skipped_cnt} video đã từng ghép trước đó.")
            if not selected:
                _log("[!] Tất cả video trong danh sách hiện tại đều đã được ghép trước đó! Hãy bấm 'Quét kênh trước' để lấy nguồn mới.")
                return None

    norm_style = normalize_merge_style(merge_style)
    if norm_style == MERGE_STYLE_ALL_4:
        norm_style = MERGE_STYLE_DEFAULT
    selected = order_videos_for_style(selected, norm_style, target_duration_sec=target_duration_sec)
    style_label = MERGE_STYLE_DISPLAY_NAMES.get(norm_style, norm_style)
    _log(f"🎬 Kiểu ghép đang áp dụng: {style_label}")

    download_dir = os.path.join(work_dir, "downloads")
    temp_dir = os.path.join(
        work_dir,
        "temp_build",
        f"{int(time.time())}_{threading.get_ident()}_{random.randint(1000, 9999)}",
    )
    os.makedirs(download_dir, exist_ok=True)
    os.makedirs(temp_dir, exist_ok=True)

    def _cleanup_temp_dir():
        if cleanup_temp:
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception:
                pass

    actual_use_gpu = False
    if use_gpu:
        if detect_nvenc_support():
            actual_use_gpu = True
        else:
            _log("[CẢNH BÁO] Máy không hỗ trợ NVIDIA NVENC (h264_nvenc) -> tự động chuyển sang CPU libx264.")

    workers = max(1, min(8, int(max_workers or 1)))
    encode_workers = max(1, min(8, external_pool_workers if external_encode_pool and external_pool_workers > 0 else workers))
    cpu_threads_per_proc: Optional[int] = None
    if not actual_use_gpu and encode_workers > 1:
        cpu_threads_per_proc = max(2, (os.cpu_count() or 4) // encode_workers)

    eff_dl_cfg = download_cfg or DownloadConfig()
    max_rl = max(1, int(eff_dl_cfg.max_consecutive_rate_limits or 3))
    enc_label = "GPU NVIDIA (CUDA + NVENC p1)" if actual_use_gpu else "CPU (libx264)"
    ck_note = f" | Cookies: {eff_dl_cfg.cookies_mode}" if eff_dl_cfg.cookies_mode != "none" else ""
    pool_note = " (bể GPU chung)" if external_encode_pool else ""
    _log(
        f"⚡ Chế độ STREAMING (vừa tải vừa encode): {encode_workers} luồng{pool_note} ({enc_label}) | "
        f"Giãn cách tải {eff_dl_cfg.delay_sec:.1f}s{ck_note}"
    )

    use_img = bool(
        intermission
        and intermission.enabled
        and intermission.image_path
        and os.path.exists(intermission.image_path)
    )
    opacity = intermission.opacity if intermission else 1.00

    if intermission and intermission.enabled and not use_img:
        _log(f"[CẢNH BÁO] Không tìm thấy file ảnh phủ: {intermission.image_path}. Sẽ bỏ qua phủ ảnh.")
    elif use_img:
        _log(
            f"Chế độ LỚP PHỦ (Overlay {int(round(opacity * 100))}%): "
            f"{intermission.phase1_end_sec / 60:.0f}p đầu mỗi {intermission.phase1_interval_sec / 60:.1f}p phủ {intermission.phase1_duration_sec:.0f}s | "
            f"sau đó mỗi {intermission.phase2_interval_sec / 60:.1f}p phủ {intermission.phase2_duration_sec:.0f}s."
        )

    if transform and transform.enabled:
        _log(
            f"Chế độ BIẾN ĐỔI VIDEO: tốc độ={transform.speed:.2f}x | zoom={transform.zoom_pct:.0f}% | "
            f"màu gốc={transform.color_base:.2f} (ngẫu nhiên={'BẬT' if transform.random_color else 'TẮT'}) | "
            f"lật xen kẽ={'BẬT' if transform.alternate_flip else 'TẮT'}."
        )

    # --- STREAMING PIPELINE: VỪA TẢI ĐIỀU TIẾT VỪA ENCODE SONG SONG (0% -> 92%) ---
    timeline_pos = 0.0
    in_overlay = False
    if use_img:
        phase_remaining = (
            intermission.phase1_interval_sec
            if intermission.phase1_end_sec > 0.0
            else intermission.phase2_interval_sec
        )
    else:
        phase_remaining = float("inf")
    tasks: List[SegmentTask] = []
    seg_counter = 0
    clips_used = 0
    overlays_count = 0

    stopped = False
    rate_limited_abort = False
    consecutive_rl = 0
    last_rl_err = ""

    encoded_ok: Dict[int, str] = {}
    enc_lock = threading.Lock()
    done_cnt = 0
    done_dur = 0.0
    submitted_futs = []
    local_abort = threading.Event()

    def _effective_stop() -> bool:
        return local_abort.is_set() or bool(stop_check and stop_check())

    def _update_stream_progress(downloading_done: bool = False):
        with enc_lock:
            d_cnt = done_cnt
            d_dur = done_dur
            tot_t = len(tasks)
        if downloading_done and tot_t > 0:
            pct = 20.0 + (d_cnt / max(1, tot_t)) * 72.0
            _prog(pct, f"Đang encode nốt {d_cnt}/{tot_t} phân đoạn ({encode_workers} luồng | {enc_label})...")
        else:
            dl_frac = min(1.0, timeline_pos / max(1.0, target_duration_sec))
            enc_frac = min(1.0, d_dur / max(1.0, target_duration_sec))
            pct = 2.0 + (dl_frac * 0.35 + enc_frac * 0.65) * 90.0
            _prog(
                pct,
                f"Vừa tải ({format_mmss(timeline_pos)}/{format_mmss(target_duration_sec)}) "
                f"vừa encode {d_cnt}/{tot_t} đoạn ({encode_workers} luồng | {enc_label})...",
            )

    def _run_segment(task: SegmentTask) -> bool:
        nonlocal done_cnt, done_dur
        if pause_wait:
            pause_wait()
        if _effective_stop():
            return False

        ov_note = f" [PHỦ ẢNH {int(round(task.overlay_opacity * 100))}%]" if task.is_overlay else ""
        src_end = task.start_sec + task.duration_sec * task.variant.speed
        _log(
            f"[Timeline {format_mmss(task.timeline_pos)}] Clip #{task.clip_num} "
            f"(gốc {task.start_sec:.1f}s -> {src_end:.1f}s, đầu ra +{task.duration_sec:.1f}s){ov_note}..."
        )
        ok = encode_clip_segment(
            input_path=task.input_path,
            output_path=task.output_path,
            start_sec=task.start_sec,
            duration_sec=task.duration_sec,
            layout=layout,
            fps=fps,
            normalize_audio=normalize_audio,
            overlay_image=task.overlay_image,
            overlay_opacity=task.overlay_opacity,
            variant=task.variant,
            use_gpu=actual_use_gpu,
            ffmpeg_threads=cpu_threads_per_proc,
            audio_exists=task.audio_exists,
            apply_fade_in=task.is_clip_start,
            apply_fade_out=task.is_clip_end,
            stop_check=_effective_stop,
            log=_log,
        )
        with enc_lock:
            done_cnt += 1
            if ok and os.path.exists(task.output_path):
                encoded_ok[task.seg_index] = task.output_path
                done_dur += task.duration_sec
        _update_stream_progress(downloading_done=False)
        return ok

    owns_pool = external_encode_pool is None
    active_pool = external_encode_pool if external_encode_pool is not None else ThreadPoolExecutor(max_workers=encode_workers)

    try:
        for vid in selected:
            if pause_wait:
                pause_wait()
            if _effective_stop():
                stopped = True
                break
            if timeline_pos >= target_duration_sec - 0.15:
                break

            dl_path, is_rl, err_msg = _download_short_with_status(
                video=vid,
                download_dir=download_dir,
                log=_log,
                download_cfg=eff_dl_cfg,
                stop_check=_effective_stop,
            )
            if _effective_stop():
                stopped = True
                break

            if not dl_path:
                if is_rl:
                    consecutive_rl += 1
                    last_rl_err = err_msg
                    if consecutive_rl >= max_rl:
                        rate_limited_abort = True
                        local_abort.set()
                        cancel_active_ffmpeg_processes()
                        reason = (
                            f"YouTube chặn tải liên tiếp {consecutive_rl} clip (HTTP 429 / Bot-check). "
                            f"Đã dừng tự động để KHÔNG xuất video cụt!\n\nChi tiết: {last_rl_err[:220]}"
                        )
                        _log(f"⛔ {reason}")
                        if on_rate_limited:
                            try:
                                on_rate_limited(reason)
                            except Exception:
                                pass
                        break
                continue

            consecutive_rl = 0
            actual_dur = get_media_duration(dl_path)
            if actual_dur < 1.0:
                _log(f"  [!] Bỏ qua clip lỗi thời lượng: {vid.video_id}")
                continue

            clip_has_audio = has_audio_stream(dl_path)
            clips_used += 1
            if on_clip_used:
                try:
                    on_clip_used(vid)
                except Exception:
                    pass

            variant = build_clip_variant(transform, clips_used, merge_style=norm_style)
            if (transform and transform.enabled) or norm_style in (MERGE_STYLE_SMOOTH_NUMBERED, MERGE_STYLE_REMIX_TRIM):
                flip_txt = "LẬT NGANG" if variant.flip_h else "thường"
                extra_style = f" | nhãn={variant.badge_text}" if variant.badge_text else ""
                _log(
                    f"  -> Clip #{clips_used} biến đổi: speed={variant.speed:.2f}x | "
                    f"zoom={variant.zoom_factor * 100:.0f}% | {flip_txt} | "
                    f"màu(c={variant.contrast:.2f}, s={variant.saturation:.2f}, b={variant.brightness:+.2f}, hue={variant.hue_deg:+.1f}°){extra_style}"
                )

            clip_tasks: List[SegmentTask] = []
            # Kiểu 3 (remix_trim): tự cắt gọn 0.35s đầu và cuối clip dài > 4s để bỏ khoảng lặng / outro thừa
            if norm_style == MERGE_STYLE_REMIX_TRIM and actual_dur > 4.0:
                clip_offset = 0.35
                clip_end_limit = actual_dur - 0.35
            else:
                clip_offset = 0.0
                clip_end_limit = actual_dur

            # Kiểu 1 (hook_shuffle): cho phép hoàn tất trọn vẹn clip cuối nếu chỉ vượt mục tiêu <= 25s
            eff_target_limit = target_duration_sec
            if norm_style == MERGE_STYLE_HOOK_SHUFFLE:
                rem_to_target = target_duration_sec - timeline_pos
                full_clip_out = max(0.0, (clip_end_limit - clip_offset) / variant.speed)
                if 0.0 < rem_to_target < full_clip_out <= rem_to_target + 25.0:
                    eff_target_limit = timeline_pos + full_clip_out

            while clip_offset < clip_end_limit - 0.1 and timeline_pos < eff_target_limit - 0.1:
                remaining_to_end = eff_target_limit - timeline_pos
                clip_avail_out = (clip_end_limit - clip_offset) / variant.speed
                cur_limit = phase_remaining if use_img else float("inf")
                take = min(clip_avail_out, cur_limit, remaining_to_end)

                if take >= 0.15:
                    seg_counter += 1
                    tag = "ov" if in_overlay else "vid"
                    seg_path = os.path.join(temp_dir, f"seg_{seg_counter:05d}_{tag}_{vid.video_id}.mp4")
                    src_consumed = take * variant.speed
                    t_obj = SegmentTask(
                        seg_index=seg_counter,
                        video=vid,
                        clip_num=clips_used,
                        input_path=dl_path,
                        output_path=seg_path,
                        start_sec=clip_offset,
                        duration_sec=take,
                        timeline_pos=timeline_pos,
                        overlay_image=intermission.image_path if (use_img and in_overlay) else None,
                        overlay_opacity=opacity,
                        variant=variant,
                        is_overlay=in_overlay,
                        audio_exists=clip_has_audio,
                        is_clip_start=False,
                        is_clip_end=False,
                    )
                    tasks.append(t_obj)
                    clip_tasks.append(t_obj)
                    timeline_pos += take
                    clip_offset += src_consumed
                    if use_img:
                        phase_remaining -= take
                else:
                    if remaining_to_end < 0.15:
                        timeline_pos = eff_target_limit
                        break
                    if use_img and phase_remaining < 0.15:
                        phase_remaining = 0.0
                    else:
                        break

                if timeline_pos >= eff_target_limit - 0.1:
                    break

                if use_img and phase_remaining <= 0.15:
                    in_phase1_now = timeline_pos < intermission.phase1_end_sec
                    if not in_overlay:
                        in_overlay = True
                        phase_remaining = (
                            intermission.phase1_duration_sec if in_phase1_now else intermission.phase2_duration_sec
                        )
                        overlays_count += 1
                    else:
                        in_overlay = False
                        phase_remaining = (
                            intermission.phase1_interval_sec if in_phase1_now else intermission.phase2_interval_sec
                        )

            if clip_tasks:
                clip_tasks[0].is_clip_start = True
                clip_tasks[-1].is_clip_end = True

            # Đẩy ngay các phân đoạn của clip vừa tải vào bể GPU/CPU encode (chạy song song với tải clip tiếp theo!)
            for t_obj in clip_tasks:
                submitted_futs.append(active_pool.submit(_run_segment, t_obj))
            _update_stream_progress(downloading_done=False)

        if rate_limited_abort or stopped or _effective_stop():
            local_abort.set()
            for pf in submitted_futs:
                pf.cancel()
            cancel_active_ffmpeg_processes()
            for pf in submitted_futs:
                if not pf.cancelled():
                    try:
                        pf.result()
                    except Exception:
                        pass
            if not rate_limited_abort:
                _log("Đã dừng theo yêu cầu người dùng.")
            _cleanup_temp_dir()
            return None

        # Chờ các phân đoạn cuối cùng đang encode dở hoàn tất
        for fut in as_completed(submitted_futs):
            try:
                fut.result()
            except Exception as e:
                _log(f"  [!] Lỗi luồng encode: {e}")
            _update_stream_progress(downloading_done=True)
            if _effective_stop():
                local_abort.set()
                cancel_active_ffmpeg_processes()
                for pf in submitted_futs:
                    pf.cancel()
                break
    finally:
        if owns_pool:
            active_pool.shutdown(wait=True, cancel_futures=True)

    if _effective_stop():
        _log("Đã dừng theo yêu cầu người dùng.")
        _cleanup_temp_dir()
        return None

    if not tasks:
        _log("[!] Không có phân đoạn nào được tạo thành công.")
        _cleanup_temp_dir()
        return None

    # --- PHA 3: GHÉP ĐÚNG THỨ TỰ & LƯU LỊCH SỬ (92% -> 100%) ---
    segment_paths = [encoded_ok[t.seg_index] for t in tasks if t.seg_index in encoded_ok]
    if not segment_paths:
        _log("[!] Không có phân đoạn nào được tạo thành công.")
        _cleanup_temp_dir()
        return None

    used_videos_in_build: List[ShortVideo] = []
    seen_used_ids: Set[str] = set()
    for t in tasks:
        if t.seg_index in encoded_ok and t.video.video_id not in seen_used_ids:
            seen_used_ids.add(t.video.video_id)
            used_videos_in_build.append(t.video)

    if pause_wait:
        pause_wait()
    if stop_check and stop_check():
        _log("Đã dừng theo yêu cầu người dùng.")
        _cleanup_temp_dir()
        return None

    final_output_path = output_path
    if resolve_output_path:
        try:
            resolved = resolve_output_path()
            if resolved:
                final_output_path = resolved
        except Exception:
            pass

    failed_segs = len(tasks) - len(segment_paths)
    if failed_segs > 0:
        _log(f"[CẢNH BÁO] Có {failed_segs}/{len(tasks)} phân đoạn lỗi encode đã bị bỏ qua.")

    _prog(93.0, f"Đang ghép {len(segment_paths)} phân đoạn thành file MP4 hoàn chỉnh...")
    merged = merge_clips(
        segment_paths,
        final_output_path,
        temp_dir=temp_dir,
        stop_check=stop_check,
        log=_log,
    )
    _cleanup_temp_dir()

    if merged:
        if used_videos_out is not None:
            used_videos_out.extend(used_videos_in_build)
        if mark_history:
            total_hist = mark_videos_as_used(work_dir, used_videos_in_build, final_output_path)
            _log(f"Đã lưu {len(used_videos_in_build)} video vừa ghép vào lịch sử chống trùng (tổng: {total_hist} video).")
        if auto_cleanup_downloads and used_videos_in_build:
            del_cnt, freed_b = cleanup_downloaded_videos(work_dir, [v.video_id for v in used_videos_in_build])
            if del_cnt > 0:
                _log(f"🧹 Đã tự xóa {del_cnt} clip nguồn đã ghép (giải phóng {freed_b / (1024 * 1024):.1f} MB).")
        if timeline_pos < target_duration_sec - 30.0:
            _log(
                f"[CẢNH BÁO] KHÔNG ĐỦ VIDEO cho đủ {format_mmss(target_duration_sec)} — "
                f"chỉ ghép được {format_mmss(timeline_pos)} ({len(used_videos_in_build)} clips). Hãy thêm kênh mới!"
            )
            _prog(
                100.0,
                f"⚠ Thiếu nguồn! Chỉ ghép được {format_mmss(timeline_pos)} / {format_mmss(target_duration_sec)}",
            )
        else:
            _prog(
                100.0,
                f"Hoàn thành! ({format_mmss(timeline_pos)}, {len(used_videos_in_build)} clips, {overlays_count} lần phủ ảnh)",
            )
        return final_output_path
    return None


def group_videos_by_channel(videos: List[ShortVideo]) -> List[Tuple[str, List[ShortVideo]]]:
    """
    Nhóm danh sách video đang chọn theo từng kênh riêng biệt (ưu tiên channel_id, fallback theo tên kênh),
    giữ nguyên thứ tự view giảm dần trong mỗi kênh và không trộn lẫn kênh này với kênh khác.
    """
    groups_map: Dict[str, Tuple[str, List[ShortVideo]]] = {}
    order: List[str] = []
    for v in videos:
        if not v.selected:
            continue
        ch_id = (v.channel_id or "").strip()
        ch_name = (v.channel or "").strip() or ch_id or "Unknown"
        key = ch_id.lower() if ch_id else ch_name.lower()
        if key not in groups_map:
            groups_map[key] = (ch_name, [])
            order.append(key)
        groups_map[key][1].append(v)
    return [groups_map[k] for k in order]


def build_per_channel_compilations(
    videos: List[ShortVideo],
    work_dir: str,
    resolve_output_path_for_channel: Callable[..., str],
    target_duration_sec: float = 3600.0,
    num_videos_per_channel: int = 1,
    per_channel_configs: Optional[Dict[str, Dict[str, Any]]] = None,
    layout: str = "9:16",
    fps: int = 30,
    normalize_audio: bool = True,
    intermission: Optional[IntermissionConfig] = None,
    transform: Optional[VideoTransformConfig] = None,
    cleanup_temp: bool = True,
    auto_cleanup_downloads: bool = False,
    mark_history: bool = True,
    skip_used: bool = True,
    max_workers: int = 4,
    use_gpu: bool = False,
    download_cfg: Optional[DownloadConfig] = None,
    merge_style: str = MERGE_STYLE_DEFAULT,
    log: Optional[LogCallback] = None,
    progress: Optional[ProgressCallback] = None,
    stop_check: Optional[Callable[[], bool]] = None,
    pause_wait: Optional[Callable[[], None]] = None,
    on_clip_used: Optional[Callable[[ShortVideo], None]] = None,
    on_video_created: Optional[Callable[[str, str], None]] = None,
    on_rate_limited: Optional[Callable[[str], None]] = None,
) -> List[str]:
    """
    Tách riêng từng kênh và chạy song song (mỗi kênh 1 luồng riêng biệt, tối đa theo max_workers).
    Mỗi kênh chỉ dùng clip của riêng kênh đó để xuất thành file MP4 riêng, không bao giờ trộn giữa các kênh.
    Hỗ trợ ghi đè cấu hình riêng theo từng kênh (thời lượng, số tập, thư mục lưu, tên file, kiểu ghép).
    """
    def _log(msg: str):
        if log:
            log(msg)

    def _prog(pct: float, status: str):
        if progress:
            progress(pct, status)

    groups = group_videos_by_channel(videos)
    if not groups:
        _log("[!] Không có kênh/video nào được chọn.")
        return []

    actual_use_gpu = bool(use_gpu and detect_nvenc_support())
    if use_gpu and not actual_use_gpu:
        _log("[CẢNH BÁO] Máy không hỗ trợ NVIDIA NVENC -> tự động chuyển sang CPU libx264.")

    total_budget = max(1, min(8, int(max_workers or 1)))
    channel_workers = max(1, min(len(groups), max(total_budget, 4)))
    default_eps = max(1, int(num_videos_per_channel or 1))
    default_style = normalize_merge_style(merge_style)
    enc_label = "GPU NVENC p1" if actual_use_gpu else "CPU libx264"

    cfg_map: Dict[str, Dict[str, Any]] = {}
    if per_channel_configs:
        for k, v in per_channel_configs.items():
            if isinstance(v, dict):
                norm_k = normalize_channel_shorts_url(k) or str(k).strip()
                cfg_map[norm_k.lower()] = v

    # Hỗ trợ callback 3 tham số, 4 tham số, và 5 tham số / keyword style_tag
    try:
        _sig = inspect.signature(resolve_output_path_for_channel)
        _all_params = list(_sig.parameters.values())
        _pos_params = [
            p for p in _all_params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        _has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in _all_params)
        _has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in _all_params)
        _resolver_takes_url = _has_varargs or (len(_pos_params) >= 4)
        _resolver_takes_style_kw = _has_varkw or ("style_tag" in _sig.parameters)
    except Exception:
        _resolver_takes_url = True
        _resolver_takes_style_kw = False

    def _append_tag_to_path(path: str, tag: str) -> str:
        if not tag:
            return path
        root, ext = os.path.splitext(path)
        return f"{root}_{tag}{ext}"

    def _resolve_out(ch_name: str, ch_url: str, ep_idx: int, total_eps: int, style_tag: str = "") -> str:
        if _resolver_takes_url:
            if _resolver_takes_style_kw:
                return resolve_output_path_for_channel(ch_name, ch_url, ep_idx, total_eps, style_tag=style_tag)
            return _append_tag_to_path(resolve_output_path_for_channel(ch_name, ch_url, ep_idx, total_eps), style_tag)
        return _append_tag_to_path(resolve_output_path_for_channel(ch_name, ep_idx, total_eps), style_tag)

    _log(
        f"🔀 Chế độ TÁCH RIÊNG TỪNG KÊNH (Streaming + Bể encode dùng chung): {len(groups)} kênh | "
        f"Chạy song song {channel_workers} kênh | Bể encode chung {total_budget} luồng ({enc_label}) | "
        f"mặc định {default_eps} tập/kênh | kiểu ghép mặc định: {MERGE_STYLE_DISPLAY_NAMES.get(default_style, default_style)}."
    )

    prog_lock = threading.Lock()
    ch_progress: Dict[int, float] = {i: 0.0 for i in range(len(groups))}
    finished_channels = 0
    created_files: List[str] = []
    created_lock = threading.Lock()
    rl_abort_event = threading.Event()
    rl_notify_lock = threading.Lock()
    rl_notified = False

    def _combined_stop_check() -> bool:
        return rl_abort_event.is_set() or bool(stop_check and stop_check())

    def _handle_rl(reason: str) -> None:
        nonlocal rl_notified
        rl_abort_event.set()
        cancel_active_ffmpeg_processes()
        with rl_notify_lock:
            if rl_notified:
                return
            rl_notified = True
        if on_rate_limited:
            try:
                on_rate_limited(reason)
            except Exception:
                pass

    def _update_overall_progress():
        with prog_lock:
            avg_pct = sum(ch_progress.values()) / max(1, len(groups))
            done_ch = finished_channels
        _prog(
            avg_pct,
            f"Đang chạy song song {channel_workers} kênh ({enc_label}) | "
            f"Hoàn tất {done_ch}/{len(groups)} kênh ({avg_pct:.0f}%)",
        )

    shared_enc_pool = ThreadPoolExecutor(max_workers=total_budget)

    def _run_channel(ch_idx: int, ch_name: str, ch_videos: List[ShortVideo]) -> List[str]:
        nonlocal finished_channels
        ch_created: List[str] = []
        remaining_vids = list(ch_videos)
        ch_url = next((v.source_url for v in ch_videos if v.source_url), "")
        ch_cfg = cfg_map.get(ch_url.lower()) if (cfg_map and ch_url) else None

        ch_target_sec = target_duration_sec
        ch_num_eps = default_eps
        ch_style = default_style
        if ch_cfg:
            if ch_cfg.get("target_minutes"):
                try:
                    ch_target_sec = max(1.0, float(ch_cfg["target_minutes"]) * 60.0)
                except (ValueError, TypeError):
                    pass
            if ch_cfg.get("num_videos"):
                try:
                    ch_num_eps = max(1, int(ch_cfg["num_videos"]))
                except (ValueError, TypeError):
                    pass
            if ch_cfg.get("merge_style"):
                ch_style = normalize_merge_style(ch_cfg.get("merge_style"))

        styles_to_run = expand_merge_styles(ch_style)
        multi_style = len(styles_to_run) > 1

        ch_log = lambda m, name=ch_name: _log(f"[{name}] {m}")
        if ch_cfg:
            ch_log(
                f"⚙ Dùng cấu hình RIÊNG: thời lượng={format_mmss(ch_target_sec)} | "
                f"số tập={ch_num_eps} | kiểu={MERGE_STYLE_DISPLAY_NAMES.get(ch_style, ch_style)}"
                + (f" | thư mục={ch_cfg.get('output_dir')}" if ch_cfg.get("output_dir") else "")
                + (f" | tên file={ch_cfg.get('filename')}" if ch_cfg.get("filename") else "")
            )

        for ep_idx in range(1, ch_num_eps + 1):
            if pause_wait:
                pause_wait()
            if _combined_stop_check():
                break
            if not remaining_vids:
                if ep_idx > 1:
                    ch_log(f"Hết clip mới của kênh ở tập {ep_idx}/{ch_num_eps}.")
                break

            ep_used_map: Dict[str, ShortVideo] = {}
            ep_created_paths: List[str] = []
            ep_pool = list(remaining_vids)

            for st_idx, st_code in enumerate(styles_to_run):
                if pause_wait:
                    pause_wait()
                if _combined_stop_check():
                    break

                st_tag = MERGE_STYLE_FILE_TAGS.get(st_code, st_code) if multi_style else ""
                out_path = _resolve_out(ch_name, ch_url, ep_idx, ch_num_eps, style_tag=st_tag)
                if multi_style:
                    ch_log(
                        f"📁 Tập {ep_idx}/{ch_num_eps} — Kiểu {st_idx + 1}/{len(styles_to_run)} "
                        f"({MERGE_STYLE_DISPLAY_NAMES.get(st_code, st_code)}) -> {out_path}"
                    )
                else:
                    ch_log(f"📁 Bắt đầu tập {ep_idx}/{ch_num_eps} -> {out_path}")

                def _ch_prog(
                    pct: float,
                    _status: str,
                    e_idx=ep_idx,
                    total_e=ch_num_eps,
                    s_idx=st_idx,
                    total_s=len(styles_to_run),
                ):
                    sub_done = (s_idx + (max(0.0, min(100.0, pct)) / 100.0)) / max(1, total_s)
                    ep_overall = ((e_idx - 1) + sub_done) / max(1, total_e) * 100.0
                    with prog_lock:
                        ch_progress[ch_idx] = ep_overall
                    _update_overall_progress()

                used_in_style: List[ShortVideo] = []

                def _on_used(v: ShortVideo):
                    if (not multi_style) and on_clip_used:
                        on_clip_used(v)

                res = build_timed_compilation(
                    videos=list(ep_pool),
                    output_path=out_path,
                    work_dir=work_dir,
                    target_duration_sec=ch_target_sec,
                    layout=layout,
                    fps=fps,
                    normalize_audio=normalize_audio,
                    intermission=intermission,
                    transform=transform,
                    cleanup_temp=cleanup_temp,
                    auto_cleanup_downloads=auto_cleanup_downloads and (not multi_style),
                    mark_history=mark_history and (not multi_style),
                    skip_used=skip_used,
                    max_workers=total_budget,
                    use_gpu=actual_use_gpu,
                    download_cfg=download_cfg,
                    merge_style=st_code,
                    used_videos_out=used_in_style,
                    log=ch_log,
                    progress=_ch_prog,
                    stop_check=_combined_stop_check,
                    pause_wait=pause_wait,
                    on_clip_used=_on_used,
                    resolve_output_path=lambda n=ch_name, u=ch_url, e=ep_idx, t=ch_num_eps, tg=st_tag: _resolve_out(
                        n, u, e, t, style_tag=tg
                    ),
                    on_rate_limited=_handle_rl,
                    external_encode_pool=shared_enc_pool,
                    external_pool_workers=total_budget,
                )

                if res:
                    ep_created_paths.append(res)
                    ch_created.append(res)
                    with created_lock:
                        created_files.append(res)
                    for uv in used_in_style:
                        ep_used_map[uv.video_id] = uv
                    if on_video_created:
                        try:
                            on_video_created(ch_name, res)
                        except Exception:
                            pass
                elif (not multi_style) or (st_idx == 0 and not ep_created_paths):
                    break

            if ep_created_paths:
                if multi_style:
                    used_list = list(ep_used_map.values())
                    if mark_history and used_list:
                        total_hist = mark_videos_as_used(work_dir, used_list, ep_created_paths[-1])
                        ch_log(
                            f"Đã lưu {len(used_list)} video dùng chung cho {len(ep_created_paths)} kiểu ghép "
                            f"vào lịch sử chống trùng (tổng: {total_hist} video)."
                        )
                    if auto_cleanup_downloads and used_list:
                        del_cnt, freed_b = cleanup_downloaded_videos(work_dir, [v.video_id for v in used_list])
                        if del_cnt > 0:
                            ch_log(
                                f"🧹 Đã tự xóa {del_cnt} clip nguồn sau khi xong {len(ep_created_paths)} kiểu ghép "
                                f"(giải phóng {freed_b / (1024 * 1024):.1f} MB)."
                            )
                    if on_clip_used:
                        for uv in used_list:
                            try:
                                on_clip_used(uv)
                            except Exception:
                                pass
                if skip_used:
                    used_all = load_used_video_ids(work_dir) | set(ep_used_map.keys())
                    remaining_vids = [v for v in remaining_vids if v.video_id not in used_all]
                else:
                    remaining_vids = [v for v in remaining_vids if v.video_id not in ep_used_map]
            else:
                break

        with prog_lock:
            ch_progress[ch_idx] = 100.0
            finished_channels += 1
        _update_overall_progress()
        return ch_created

    try:
        if channel_workers <= 1:
            for idx, (ch_name, ch_vids) in enumerate(groups):
                if _combined_stop_check():
                    break
                _run_channel(idx, ch_name, ch_vids)
        else:
            with ThreadPoolExecutor(max_workers=channel_workers) as ch_pool:
                futs = [
                    ch_pool.submit(_run_channel, idx, ch_name, ch_vids)
                    for idx, (ch_name, ch_vids) in enumerate(groups)
                ]
                for fut in as_completed(futs):
                    try:
                        fut.result()
                    except Exception as e:
                        _log(f"[!] Lỗi luồng kênh: {e}")
                    if _combined_stop_check():
                        cancel_active_ffmpeg_processes()
                        for pf in futs:
                            pf.cancel()
                        break
    finally:
        shared_enc_pool.shutdown(wait=True, cancel_futures=True)

    return created_files
