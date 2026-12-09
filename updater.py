"""Module tự động cập nhật tool từ GitHub (không cần Git trên máy người nhận) và đẩy bản mới lên GitHub (trên máy chủ)."""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from typing import Any, Callable, Dict, List, Optional, Tuple

VERSION_FILENAME = "version.json"
UPDATE_CONFIG_FILENAME = "update_config.json"
DEFAULT_GITHUB_REPO = "jamesnguyen1001/Gh-p-video-live"
DEFAULT_GITHUB_BRANCH = "main"

# Whitelist file mã nguồn / runtime được phép cập nhật đè về máy người dùng.
# Tuyệt đối KHÔNG bao gồm settings.json, channels.txt, channel_configs.json, used_videos.json,
# yt_account_profile/, yt_account_cookies.txt, downloads/, output/, .venv/, bin/.
UPDATER_RUNTIME_FILES = (
    "app.py",
    "core.py",
    "yt_auth.py",
    "updater.py",
    "bootstrap.ps1",
    "run.bat",
    "Mo_Tool.vbs",
    "Cap_Nhat_YtDlp.bat",
    "requirements.txt",
    "version.json",
    "update_config.json",
    "HUONG_DAN_SU_DUNG.txt",
    "assets/intermission.png",
)

# Whitelist file sạch được phép git add khi đẩy lên Repo Public (bảo vệ 2 lớp chống lộ dữ liệu cá nhân).
PUBLISH_WHITELIST_FILES = UPDATER_RUNTIME_FILES + (
    ".gitignore",
    "build_release.ps1",
    "Dong_Goi_Gui_Ban.bat",
)


def parse_version(raw: Any) -> Tuple[int, ...]:
    s = str(raw or "").strip().lstrip("vV")
    nums = [int(x) for x in re.findall(r"\d+", s)]
    return tuple(nums) if nums else (0, 0, 0)


def is_newer_version(remote_ver: str, local_ver: str) -> bool:
    r = parse_version(remote_ver)
    l = parse_version(local_ver)
    max_len = max(len(r), len(l))
    r_pad = r + (0,) * (max_len - len(r))
    l_pad = l + (0,) * (max_len - len(l))
    return r_pad > l_pad


def bump_patch_version(raw: str) -> str:
    parts = list(parse_version(raw))
    while len(parts) < 3:
        parts.append(0)
    parts[2] += 1
    return f"{parts[0]}.{parts[1]}.{parts[2]}"


def normalize_repo_slug(raw: str) -> str:
    """Chuẩn hóa link GitHub (https://github.com/owner/repo) hoặc owner/repo về dạng 'owner/repo'."""
    s = (raw or "").strip().strip('"').strip("'").strip()
    if not s:
        return ""
    s = re.sub(r"^https?://(www\.)?github\.com/", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^git@github\.com:", "", s, flags=re.IGNORECASE)
    s = s.split("?")[0].split("#")[0].strip("/")
    if s.endswith(".git"):
        s = s[:-4]
    parts = [p for p in s.split("/") if p]
    if len(parts) < 2:
        return ""
    owner, repo = parts[0], parts[1]
    if not re.fullmatch(r"[\w.-]+", owner) or not re.fullmatch(r"[\w.-]+", repo):
        return ""
    return f"{owner}/{repo}"


def load_local_version_info(work_dir: str) -> Dict[str, Any]:
    path = os.path.join(work_dir, VERSION_FILENAME)
    default = {"version": "1.0.0", "updated_at": "", "notes": ""}
    if not os.path.isfile(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {
                "version": str(data.get("version") or "1.0.0").strip().lstrip("vV") or "1.0.0",
                "updated_at": str(data.get("updated_at") or "").strip(),
                "notes": str(data.get("notes") or "").strip(),
            }
    except Exception:
        pass
    return default


def save_local_version_info(work_dir: str, version: str, notes: str = "") -> Dict[str, Any]:
    clean_ver = str(version or "1.0.0").strip().lstrip("vV") or "1.0.0"
    info = {
        "version": clean_ver,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "notes": (notes or "").strip(),
    }
    path = os.path.join(work_dir, VERSION_FILENAME)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return info


def load_update_config(work_dir: str) -> Dict[str, str]:
    path = os.path.join(work_dir, UPDATE_CONFIG_FILENAME)
    repo = DEFAULT_GITHUB_REPO
    branch = DEFAULT_GITHUB_BRANCH
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                parsed = normalize_repo_slug(str(data.get("repo") or ""))
                if parsed:
                    repo = parsed
                b = str(data.get("branch") or "").strip()
                if b:
                    branch = b
        except Exception:
            pass
    return {"repo": repo, "branch": branch}


def save_update_config(work_dir: str, repo: str, branch: str = DEFAULT_GITHUB_BRANCH) -> Dict[str, str]:
    slug = normalize_repo_slug(repo) or DEFAULT_GITHUB_REPO
    br = (branch or DEFAULT_GITHUB_BRANCH).strip() or DEFAULT_GITHUB_BRANCH
    data = {"repo": slug, "branch": br}
    path = os.path.join(work_dir, UPDATE_CONFIG_FILENAME)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return data


def _http_get_bytes(url: str, timeout: float = 15.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Tool_Video_Roblox-Updater/1.0",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def check_for_update(work_dir: str, timeout: float = 10.0) -> Dict[str, Any]:
    """Kiểm tra phiên bản mới nhất từ GitHub (không cần Git, dùng raw.githubusercontent.com)."""
    local_info = load_local_version_info(work_dir)
    cfg = load_update_config(work_dir)
    repo = cfg["repo"]
    branch = cfg["branch"]

    raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{VERSION_FILENAME}?t={int(time.time())}"
    try:
        raw_bytes = _http_get_bytes(raw_url, timeout=timeout)
        remote_data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        remote_ver = str(remote_data.get("version") or "").strip().lstrip("vV")
        if not remote_ver:
            return {
                "ok": False,
                "has_update": False,
                "local_version": local_info["version"],
                "remote_version": "",
                "notes": "",
                "repo": repo,
                "branch": branch,
                "error": "File version.json trên GitHub không hợp lệ.",
            }
        has_upd = is_newer_version(remote_ver, local_info["version"])
        return {
            "ok": True,
            "has_update": has_upd,
            "local_version": local_info["version"],
            "remote_version": remote_ver,
            "updated_at": str(remote_data.get("updated_at") or ""),
            "notes": str(remote_data.get("notes") or ""),
            "repo": repo,
            "branch": branch,
            "error": "",
        }
    except urllib.error.HTTPError as e:
        err = (
            f"Chưa thấy bản phát hành trên GitHub ({repo}, HTTP {e.code}). "
            "Hãy đảm bảo chủ tool đã bấm '⬆ Đẩy lên GitHub' ít nhất 1 lần."
            if e.code == 404
            else f"Lỗi HTTP {e.code} khi kiểm tra cập nhật."
        )
        return {
            "ok": False,
            "has_update": False,
            "local_version": local_info["version"],
            "remote_version": "",
            "notes": "",
            "repo": repo,
            "branch": branch,
            "error": err,
        }
    except Exception as e:
        return {
            "ok": False,
            "has_update": False,
            "local_version": local_info["version"],
            "remote_version": "",
            "notes": "",
            "repo": repo,
            "branch": branch,
            "error": f"Không thể kết nối GitHub: {e}",
        }


def apply_update_from_zip_bytes(work_dir: str, zip_bytes: bytes) -> Dict[str, Any]:
    """Giải nén gói cập nhật từ GitHub và CHỈ ghi đè các file mã nguồn trong whitelist, giữ nguyên 100% dữ liệu người dùng."""
    whitelist_map = {p.replace("\\", "/").lower(): p.replace("\\", "/") for p in UPDATER_RUNTIME_FILES}

    req_path = os.path.join(work_dir, "requirements.txt")
    old_req = ""
    if os.path.isfile(req_path):
        try:
            with open(req_path, "r", encoding="utf-8", errors="ignore") as f:
                old_req = f.read().strip()
        except Exception:
            pass

    staged: List[Tuple[str, str, str, Optional[bytes]]] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            norm_name = member.filename.replace("\\", "/")
            # GitHub zip có 1 thư mục gốc dạng "<repo>-<branch>/..."
            parts = norm_name.split("/", 1)
            rel = parts[1] if len(parts) == 2 else parts[0]
            rel_key = rel.lower()
            if rel_key not in whitelist_map:
                continue

            canonical_rel = whitelist_map[rel_key]
            dest_path = os.path.join(work_dir, *canonical_rel.split("/"))
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            data = zf.read(member)
            orig_bytes: Optional[bytes] = None
            if os.path.isfile(dest_path):
                with open(dest_path, "rb") as orig_f:
                    orig_bytes = orig_f.read()
            tmp_path = f"{dest_path}.upd.tmp"
            with open(tmp_path, "wb") as out_f:
                out_f.write(data)
            staged.append((canonical_rel, tmp_path, dest_path, orig_bytes))

    updated_files: List[str] = []
    replaced: List[Tuple[str, Optional[bytes]]] = []
    try:
        for canonical_rel, tmp_path, dest_path, orig_bytes in staged:
            last_err: Optional[Exception] = None
            for attempt in range(3):
                try:
                    os.replace(tmp_path, dest_path)
                    last_err = None
                    break
                except PermissionError as pe:
                    last_err = pe
                    if attempt < 2:
                        time.sleep(0.25)
            if last_err is not None:
                raise last_err
            replaced.append((dest_path, orig_bytes))
            updated_files.append(canonical_rel)
    except Exception:
        # Rollback toàn bộ file đã ghi đè trước đó để không bao giờ để app ở trạng thái cập nhật nửa vời
        for dest_path, orig_bytes in reversed(replaced):
            try:
                if orig_bytes is None:
                    if os.path.exists(dest_path):
                        os.remove(dest_path)
                else:
                    with open(dest_path, "wb") as rf:
                        rf.write(orig_bytes)
            except Exception:
                pass
        raise
    finally:
        for _, tmp_path, _, _ in staged:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    new_req = ""
    if os.path.isfile(req_path):
        try:
            with open(req_path, "r", encoding="utf-8", errors="ignore") as f:
                new_req = f.read().strip()
        except Exception:
            pass

    new_info = load_local_version_info(work_dir)
    return {
        "updated_files": updated_files,
        "requirements_changed": bool(new_req and new_req != old_req),
        "new_version": new_info["version"],
        "notes": new_info.get("notes", ""),
    }


def download_and_apply_update(
    work_dir: str,
    log: Optional[Callable[[str], None]] = None,
    timeout: float = 30.0,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Tải bản mới nhất từ GitHub, cập nhật an toàn các file mã nguồn và cập nhật pip nếu requirements.txt đổi."""
    def _log(msg: str):
        if log:
            log(msg)

    cfg = load_update_config(work_dir)
    repo = cfg["repo"]
    branch = cfg["branch"]
    zip_url = f"https://codeload.github.com/{repo}/zip/refs/heads/{branch}"

    _log(f"⬇ Đang tải bản cập nhật từ GitHub ({repo} @ {branch})...")
    try:
        zip_bytes = _http_get_bytes(zip_url, timeout=timeout)
    except Exception as e:
        msg = f"Không tải được gói cập nhật từ GitHub: {e}"
        _log(f"  [!] {msg}")
        return False, msg, {}

    try:
        res = apply_update_from_zip_bytes(work_dir, zip_bytes)
    except Exception as e:
        msg = f"Lỗi giải nén/ghi đè bản cập nhật: {e}"
        _log(f"  [!] {msg}")
        return False, msg, {}

    if not res["updated_files"]:
        msg = "Gói tải về không chứa file mã nguồn hợp lệ nào."
        _log(f"  [!] {msg}")
        return False, msg, res

    if res["requirements_changed"]:
        venv_py = os.path.join(work_dir, ".venv", "Scripts", "python.exe")
        req_file = os.path.join(work_dir, "requirements.txt")
        if os.path.isfile(venv_py) and os.path.isfile(req_file):
            _log("📦 requirements.txt có thay đổi -> đang tự cập nhật thư viện trong .venv...")
            try:
                pip_res = subprocess.run(
                    [venv_py, "-m", "pip", "install", "--upgrade", "-r", req_file],
                    cwd=work_dir,
                    capture_output=True,
                    text=True,
                    timeout=180,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                if pip_res.returncode != 0:
                    _log(f"  [!] Cảnh báo cập nhật thư viện (mã {pip_res.returncode}): {(pip_res.stderr or '')[:200]}")
            except Exception as e:
                _log(f"  [!] Cảnh báo cập nhật thư viện: {e}")

    msg = f"Đã cập nhật thành công lên v{res['new_version']} ({len(res['updated_files'])} file)!"
    _log(f"✅ {msg}")
    return True, msg, res


def is_publisher_machine(work_dir: str) -> bool:
    """Chỉ hiện nút '⬆ Đẩy lên GitHub' trên máy chủ sở hữu mã nguồn (có thư mục .git)."""
    return os.path.isdir(os.path.join(work_dir, ".git"))


def _run_git(work_dir: str, args: List[str], timeout: float = 60.0) -> Tuple[int, str, str]:
    res = subprocess.run(
        ["git", *args],
        cwd=work_dir,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    return res.returncode, (res.stdout or "").strip(), (res.stderr or "").strip()


def publish_to_github(
    work_dir: str,
    new_version: str,
    notes: str = "",
    repo: Optional[str] = None,
    branch: Optional[str] = None,
    rebuild_portable_zip: bool = True,
    log: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """
    Đẩy bản cập nhật mới lên GitHub từ máy chủ (CHỈ git add whitelist file sạch, tuyệt đối không đẩy dữ liệu cá nhân).
    """
    def _log(msg: str):
        if log:
            log(msg)

    if shutil.which("git") is None:
        return False, "Máy chưa cài Git. Vui lòng cài Git for Windows để đẩy bản mới lên GitHub."

    cur_cfg = load_update_config(work_dir)
    slug = normalize_repo_slug(repo or cur_cfg["repo"])
    if not slug:
        return False, "Link/tên repo GitHub không hợp lệ (VD: jamesnguyen1001/Gh-p-video-live)."
    br = (branch or cur_cfg["branch"] or DEFAULT_GITHUB_BRANCH).strip() or DEFAULT_GITHUB_BRANCH
    clean_ver = str(new_version or "").strip().lstrip("vV")
    if not clean_ver:
        return False, "Vui lòng nhập số phiên bản hợp lệ (VD: 1.0.1)."

    save_update_config(work_dir, slug, br)
    save_local_version_info(work_dir, clean_ver, notes)

    remote_url = f"https://github.com/{slug}.git"
    if not os.path.isdir(os.path.join(work_dir, ".git")):
        rc, _, err = _run_git(work_dir, ["init", "-b", br])
        if rc != 0:
            return False, f"Lỗi git init: {err}"

    rc, cur_remote, _ = _run_git(work_dir, ["remote", "get-url", "origin"])
    if rc != 0:
        _run_git(work_dir, ["remote", "add", "origin", remote_url])
    elif cur_remote.strip() != remote_url:
        _run_git(work_dir, ["remote", "set-url", "origin", remote_url])

    _run_git(work_dir, ["branch", "-M", br])

    # BẢO VỆ 2 LỚP: xả sạch mọi file đang stage sẵn (tránh lọt file cá nhân) rồi CHỈ git add whitelist sạch
    _run_git(work_dir, ["reset"])
    existing_whitelist = [
        rel for rel in PUBLISH_WHITELIST_FILES if os.path.isfile(os.path.join(work_dir, *rel.split("/")))
    ]
    if not existing_whitelist:
        return False, "Không tìm thấy file mã nguồn nào để đẩy lên GitHub."

    _log(f"📤 Đang đóng gói {len(existing_whitelist)} file sạch (v{clean_ver}) để đẩy lên {slug}...")
    rc, _, err = _run_git(work_dir, ["add", "--", *existing_whitelist])
    if rc != 0:
        return False, f"Lỗi git add: {err}"

    rc_diff, _, _ = _run_git(work_dir, ["diff", "--cached", "--quiet"])
    if rc_diff != 0:
        commit_msg = f"Release v{clean_ver}: {notes.strip()}" if notes.strip() else f"Release v{clean_ver}"
        rc, _, err = _run_git(work_dir, ["commit", "-m", commit_msg])
        if rc != 0:
            return False, f"Lỗi git commit: {err}"

    _log(f"🚀 Đang push lên GitHub ({remote_url} -> {br})...")
    rc, out, err = _run_git(work_dir, ["push", "-u", "origin", br], timeout=120.0)
    if rc != 0:
        # Nếu remote có sẵn README/commit khởi tạo ban đầu mà local mới init -> thử pull --rebase rồi push lại
        combined = f"{out}\n{err}".lower()
        if any(tok in combined for tok in ("fetch first", "non-fast-forward", "rejected")):
            _log("  -> Repo GitHub đã có commit khởi tạo (VD: README), đang tự gộp (pull --rebase) rồi đẩy lại...")
            rc_rb, out_rb, err_rb = _run_git(
                work_dir, ["pull", "--rebase", "--allow-unrelated-histories", "origin", br], timeout=60.0
            )
            if rc_rb != 0:
                _run_git(work_dir, ["rebase", "--abort"])
                return False, f"Xung đột khi đồng bộ nhánh GitHub (đã tự hủy rebase an toàn):\n{err_rb or out_rb}"
            rc, out, err = _run_git(work_dir, ["push", "-u", "origin", br], timeout=120.0)
        if rc != 0:
            return False, f"Lỗi đẩy lên GitHub:\n{err or out}"

    if rebuild_portable_zip:
        build_ps1 = os.path.join(work_dir, "build_release.ps1")
        if os.path.isfile(build_ps1):
            try:
                b_res = subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", build_ps1],
                    cwd=work_dir,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                if b_res.returncode == 0:
                    _log("📦 Đã tự cập nhật lại file release\\Tool_Video_Roblox_Portable.zip!")
                else:
                    _log(f"  [!] Cảnh báo đóng gói ZIP thất bại (mã {b_res.returncode}).")
            except Exception as e:
                _log(f"  [!] Cảnh báo đóng gói ZIP: {e}")

    msg = f"Đã đẩy thành công bản v{clean_ver} lên GitHub ({slug})! Bạn của bạn giờ chỉ cần bấm '🔄 Cập nhật Tool'."
    _log(f"✅ {msg}")
    return True, msg


def restart_application(work_dir: str) -> None:
    """Khởi động lại tool bằng .venv\\Scripts\\pythonw.exe (ẩn CMD) ngay sau khi cập nhật xong."""
    venv_pyw = os.path.join(work_dir, ".venv", "Scripts", "pythonw.exe")
    app_py = os.path.join(work_dir, "app.py")
    launcher = venv_pyw if os.path.isfile(venv_pyw) else sys.executable
    subprocess.Popen(
        [launcher, app_py],
        cwd=work_dir,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
