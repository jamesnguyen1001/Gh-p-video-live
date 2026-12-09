"""Quản lý đăng nhập tài khoản YouTube bằng profile trình duyệt sạch (kiểu GPM) và tự đồng bộ cookie cho yt-dlp."""

import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

ACCOUNT_PROFILE_DIRNAME = "yt_account_profile"
ACCOUNT_COOKIES_FILENAME = "yt_account_cookies.txt"

_SYNC_LOCK = threading.Lock()
_LAST_FORCE_SYNC_MONO: float = 0.0
_FORCE_SYNC_COOLDOWN_SEC: float = 45.0

_YOUTUBE_AUTH_COOKIE_NAMES = {
    "SAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PAPISID",
    "LOGIN_INFO",
    "SID",
    "__Secure-3PSID",
    "__Secure-1PSID",
}

_ALLOWED_COOKIE_DOMAIN_SUFFIXES = (
    "youtube.com",
    "google.com",
    "googlevideo.com",
    "youtu.be",
    "googleusercontent.com",
)


def get_account_profile_dir(work_dir: str) -> str:
    return os.path.join(work_dir, ACCOUNT_PROFILE_DIRNAME)


def get_account_cookies_path(work_dir: str) -> str:
    return os.path.join(work_dir, ACCOUNT_COOKIES_FILENAME)


def find_chromium_browser() -> Optional[str]:
    """Tìm trình duyệt thật đã cài trên Windows (ưu tiên Google Chrome -> Brave -> Microsoft Edge)."""
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local_app = os.environ.get("LOCALAPPDATA", "")

    candidates = [
        os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        os.path.join(local_app, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path

    for name in ("chrome", "google-chrome", "brave", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def build_login_browser_cmd(browser_exe: str, profile_dir: str) -> List[str]:
    """
    Tạo lệnh mở trình duyệt SẠCH (không gắn bất kỳ cờ remote-debugging hay automation nào)
    để Google nhận diện là trình duyệt thật giống cơ chế profile sạch của GPM và không chặn đăng nhập.
    """
    return [
        browser_exe,
        f"--user-data-dir={os.path.abspath(profile_dir)}",
        "--profile-directory=Default",
        "--no-first-run",
        "--no-default-browser-check",
        "--start-maximized",
        "https://www.youtube.com",
    ]


def _is_relevant_cookie_domain(domain: str) -> bool:
    d = (domain or "").strip().lower().lstrip(".")
    if not d:
        return False
    return any(d == suf or d.endswith("." + suf) for suf in _ALLOWED_COOKIE_DOMAIN_SUFFIXES)


def has_youtube_auth_cookies(cookies: List[Dict[str, Any]]) -> bool:
    """Kiểm tra xem danh sách cookie có chứa phiên đăng nhập YouTube/Google thật hay không."""
    for c in cookies or []:
        name = str(c.get("name") or "")
        domain = str(c.get("domain") or "").lower()
        val = str(c.get("value") or "")
        if val and name in _YOUTUBE_AUTH_COOKIE_NAMES and ("youtube.com" in domain or "google.com" in domain):
            return True
    return False


def cookies_to_netscape(cookies: List[Dict[str, Any]]) -> str:
    """Chuyển danh sách cookie từ Chrome DevTools Protocol sang định dạng Netscape cookies.txt chuẩn cho yt-dlp."""
    lines = [
        "# Netscape HTTP Cookie File",
        "# Generated automatically by Tool_Video_Roblox yt_auth",
        "",
    ]
    for c in cookies or []:
        domain = str(c.get("domain") or "").strip()
        if not _is_relevant_cookie_domain(domain):
            continue
        name = str(c.get("name") or "")
        value = str(c.get("value") or "")
        if not name:
            continue
        include_subdomains = "TRUE" if domain.startswith(".") else "FALSE"
        path = str(c.get("path") or "/")
        secure = "TRUE" if c.get("secure") else "FALSE"
        raw_exp = c.get("expires", 0)
        try:
            exp_int = int(float(raw_exp))
            if exp_int < 0:
                exp_int = 0
        except (ValueError, TypeError):
            exp_int = 0
        lines.append(f"{domain}\t{include_subdomains}\t{path}\t{secure}\t{exp_int}\t{name}\t{value}")
    return "\n".join(lines) + "\n"


def _read_netscape_cookies_summary(cookies_path: str) -> Tuple[int, bool]:
    """Đọc nhanh file Netscape cookies.txt trả về (tổng_số_cookie, đã_có_cookie_đăng_nhập_chưa)."""
    if not os.path.isfile(cookies_path):
        return 0, False
    count = 0
    has_auth = False
    try:
        with open(cookies_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                parts = s.split("\t")
                if len(parts) >= 7:
                    count += 1
                    domain = parts[0].lower()
                    name = parts[5]
                    val = parts[6]
                    if val and name in _YOUTUBE_AUTH_COOKIE_NAMES and ("youtube.com" in domain or "google.com" in domain):
                        has_auth = True
    except Exception:
        return 0, False
    return count, has_auth


def get_account_status(work_dir: str, max_age_sec: float = 1800.0) -> Dict[str, Any]:
    """Trả về trạng thái đăng nhập hiện tại của tài khoản YouTube trong work_dir."""
    ck_path = get_account_cookies_path(work_dir)
    prof_dir = get_account_profile_dir(work_dir)
    count, has_auth = _read_netscape_cookies_summary(ck_path)
    mtime = 0.0
    if os.path.isfile(ck_path):
        try:
            mtime = os.path.getmtime(ck_path)
        except Exception:
            mtime = 0.0
    age_sec = max(0.0, time.time() - mtime) if mtime > 0 else float("inf")
    return {
        "logged_in": bool(has_auth),
        "has_profile": os.path.isdir(prof_dir),
        "cookies_path": ck_path,
        "cookie_count": count,
        "updated_at": time.strftime("%H:%M %d/%m", time.localtime(mtime)) if mtime > 0 else "",
        "age_sec": age_sec,
        "is_stale": (age_sec > max_age_sec) if has_auth else True,
    }


def _recv_exact(sock: socket.socket, n: int, prebuf: Optional[bytearray] = None) -> bytes:
    buf = bytearray()
    if prebuf:
        take = min(n, len(prebuf))
        buf.extend(prebuf[:take])
        del prebuf[:take]
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("WebSocket closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _ws_send_text(sock: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    mask = os.urandom(4)
    length = len(payload)
    header = bytearray([0x81])  # FIN + text frame
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + mask + masked)


def _ws_recv_message(sock: socket.socket, prebuf: Optional[bytearray] = None) -> str:
    fragments: List[bytes] = []
    while True:
        hdr = _recv_exact(sock, 2, prebuf)
        b0, b1 = hdr[0], hdr[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _recv_exact(sock, 2, prebuf))[0]
        elif length == 127:
            length = struct.unpack("!Q", _recv_exact(sock, 8, prebuf))[0]
        mask_key = _recv_exact(sock, 4, prebuf) if masked else b""
        payload = _recv_exact(sock, length, prebuf) if length > 0 else b""
        if masked:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

        if opcode == 0x8:  # close
            raise EOFError("WebSocket closed by browser")
        if opcode == 0x9:  # ping -> pong
            pong_mask = os.urandom(4)
            p_len = len(payload)
            p_hdr = bytes([0x8A, 0x80 | p_len]) + pong_mask
            p_body = bytes(b ^ pong_mask[i % 4] for i, b in enumerate(payload))
            sock.sendall(p_hdr + p_body)
            continue
        if opcode == 0xA:  # pong
            continue

        fragments.append(payload)
        if fin:
            return b"".join(fragments).decode("utf-8", errors="replace")


def _cdp_get_all_cookies(ws_url: str, timeout: float = 12.0) -> List[Dict[str, Any]]:
    """Kết nối CDP WebSocket cục bộ trên 127.0.0.1 và gọi Storage.getCookies (thuần Python stdlib)."""
    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 9222
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query

    key = base64.b64encode(os.urandom(16)).decode("ascii")
    expected_accept = base64.b64encode(
        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
    ).decode("ascii")

    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))

        raw_hdr = bytearray()
        while b"\r\n\r\n" not in raw_hdr:
            chunk = sock.recv(1024)
            if not chunk:
                raise ConnectionError("Không nhận được phản hồi nâng cấp WebSocket từ trình duyệt.")
            raw_hdr.extend(chunk)
        hdr_part, rest_part = bytes(raw_hdr).split(b"\r\n\r\n", 1)
        prebuf = bytearray(rest_part)
        header_text = hdr_part.decode("latin1")
        if "101" not in header_text.splitlines()[0] or expected_accept not in header_text:
            raise ConnectionError("Bắt tay WebSocket CDP không hợp lệ.")

        found_cookies: List[Dict[str, Any]] = []
        for req_id, method in ((1, "Storage.getCookies"), (2, "Network.getAllCookies")):
            _ws_send_text(sock, json.dumps({"id": req_id, "method": method, "params": {}}))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                msg_text = _ws_recv_message(sock, prebuf)
                data = json.loads(msg_text)
                if data.get("id") == req_id:
                    cookies = (data.get("result") or {}).get("cookies")
                    if isinstance(cookies, list) and cookies:
                        found_cookies = cookies
                    break
            if found_cookies:
                break

        # Gửi Browser.close nhẹ nhàng để Chrome flush sạch cookie/WAL trước khi đóng
        try:
            _ws_send_text(sock, json.dumps({"id": 99, "method": "Browser.close", "params": {}}))
        except Exception:
            pass
        return found_cookies
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def sync_cookies_from_profile(
    work_dir: str,
    browser_exe: Optional[str] = None,
    settle_sec: float = 1.8,
    timeout_sec: float = 15.0,
) -> Tuple[bool, str]:
    """
    Chạy ngầm Chrome/Edge headless trên profile đã đăng nhập để trích xuất toàn bộ cookie
    YouTube/Google đã giải mã sang yt_account_cookies.txt (vượt lỗi App-Bound Encryption trên Windows 11).
    """
    prof_dir = get_account_profile_dir(work_dir)
    if not os.path.isdir(prof_dir):
        return False, "Chưa có profile đăng nhập. Hãy bấm '🔑 Đăng nhập YouTube' trước."

    exe = browser_exe or find_chromium_browser()
    if not exe:
        return False, "Không tìm thấy trình duyệt Chrome hoặc Edge trên máy."

    port = _pick_free_port()
    cmd = [
        exe,
        "--headless=new",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={os.path.abspath(prof_dir)}",
        "--profile-directory=Default",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "https://www.youtube.com",
    ]

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    try:
        ws_url = ""
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return (
                    False,
                    "Trình duyệt không thể khởi chạy đồng bộ (hãy chắc chắn bạn đã đóng cửa sổ Chrome đăng nhập trước đó).",
                )
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.0) as resp:
                    ver = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    ws_url = str(ver.get("webSocketDebuggerUrl") or "")
                    if ws_url:
                        break
            except Exception:
                time.sleep(0.25)

        if not ws_url:
            return False, "Hết thời gian chờ kết nối đồng bộ cookie từ trình duyệt."

        if settle_sec > 0:
            time.sleep(settle_sec)

        cookies = _cdp_get_all_cookies(ws_url, timeout=10.0)
        if not cookies:
            return False, "Không đọc được cookie nào từ trình duyệt."

        ck_path = get_account_cookies_path(work_dir)
        has_auth = has_youtube_auth_cookies(cookies)
        _, had_valid_auth = _read_netscape_cookies_summary(ck_path)

        # Không ghi đè làm mất file cookie đăng nhập hợp lệ cũ nếu lần đồng bộ tạm thời chỉ trả cookie khách
        if (not has_auth) and had_valid_auth:
            return (
                False,
                "Phiên đồng bộ lần này không thấy cookie đăng nhập (đã giữ nguyên file cookie cũ). Hãy mở '🔑 Đăng nhập YouTube' để kiểm tra lại.",
            )

        netscape_text = cookies_to_netscape(cookies)
        tmp_path = f"{ck_path}.{threading.get_ident()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(netscape_text)
        os.replace(tmp_path, ck_path)

        if has_auth:
            yt_cnt = sum(1 for c in cookies if _is_relevant_cookie_domain(str(c.get("domain") or "")))
            return True, f"Đã đồng bộ phiên đăng nhập YouTube thành công ({yt_cnt} cookies)."
        return (
            False,
            "Đã đồng bộ nhưng CHƯA thấy phiên đăng nhập YouTube. Hãy mở '🔑 Đăng nhập YouTube' và đăng nhập tài khoản trước khi đóng cửa sổ.",
        )
    except Exception as e:
        return False, f"Lỗi đồng bộ cookie: {e}"
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def ensure_fresh_account_cookies(
    work_dir: str,
    max_age_sec: float = 1800.0,
    force: bool = False,
    log: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """Đảm bảo yt_account_cookies.txt tồn tại và còn mới (an toàn đa luồng, có cooldown khi force)."""
    global _LAST_FORCE_SYNC_MONO
    st = get_account_status(work_dir, max_age_sec=max_age_sec)
    if (not force) and st["logged_in"] and (not st["is_stale"]):
        return True, "Cookie còn mới."

    with _SYNC_LOCK:
        st = get_account_status(work_dir, max_age_sec=max_age_sec)
        if (not force) and st["logged_in"] and (not st["is_stale"]):
            return True, "Cookie còn mới."
        if force and _LAST_FORCE_SYNC_MONO > 0 and (time.monotonic() - _LAST_FORCE_SYNC_MONO) < _FORCE_SYNC_COOLDOWN_SEC:
            if st["logged_in"]:
                return True, "Vừa mới làm mới cookie xong."
        if not st["has_profile"]:
            return False, "Chưa đăng nhập tài khoản YouTube."
        if log:
            log("🔄 Đang tự động làm mới phiên đăng nhập YouTube ngầm (~2 giây)...")
        ok, msg = sync_cookies_from_profile(work_dir)
        if force:
            _LAST_FORCE_SYNC_MONO = time.monotonic()
        if log:
            log(f"  -> {'✅' if ok else '⚠'} {msg}")
        return ok, msg


def login_youtube_interactive(
    work_dir: str,
    log: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """
    Mở cửa sổ Chrome/Edge sạch (0 cờ automation/debug, giống GPM) để người dùng tự đăng nhập YouTube,
    chờ người dùng đóng cửa sổ đó lại rồi tự động đồng bộ cookie đã giải mã.
    """
    exe = find_chromium_browser()
    if not exe:
        return False, "Không tìm thấy trình duyệt Google Chrome hoặc Microsoft Edge trên máy."

    prof_dir = get_account_profile_dir(work_dir)
    os.makedirs(prof_dir, exist_ok=True)
    cmd = build_login_browser_cmd(exe, prof_dir)

    if log:
        log(f"🔑 Đang mở trình duyệt sạch ({os.path.basename(exe)}) để đăng nhập YouTube...")
        log("   -> Hãy đăng nhập tài khoản YouTube trên cửa sổ vừa mở, sau đó ĐÓNG cửa sổ trình duyệt đó lại.")

    proc = subprocess.Popen(cmd, cwd=work_dir)
    proc.wait()

    # Chờ 1 nhịp ngắn để trình duyệt nhả khóa file profile hoàn toàn trước khi đồng bộ ngầm
    time.sleep(1.0)
    with _SYNC_LOCK:
        ok, msg = sync_cookies_from_profile(work_dir, browser_exe=exe)
    if log:
        log(f"{'✅' if ok else '⚠'} {msg}")
    return ok, msg


def logout_account(work_dir: str) -> None:
    """Đăng xuất hoàn toàn: xóa file cookie và profile riêng của tool."""
    global _LAST_FORCE_SYNC_MONO
    with _SYNC_LOCK:
        _LAST_FORCE_SYNC_MONO = 0.0
        ck_path = get_account_cookies_path(work_dir)
        prof_dir = get_account_profile_dir(work_dir)
        if os.path.isfile(ck_path):
            try:
                os.remove(ck_path)
            except Exception:
                pass
        if os.path.isdir(prof_dir):
            shutil.rmtree(prof_dir, ignore_errors=True)
