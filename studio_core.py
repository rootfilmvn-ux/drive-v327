from concurrent.futures import ThreadPoolExecutor, as_completed
def _get_tpe_pool(max_workers):
    from concurrent.futures import ThreadPoolExecutor as _TPE
    return _TPE(max_workers=max_workers)
def _get_as_completed(futs):
    from concurrent.futures import as_completed as _ac
    return _ac(futs)

try:
    import ctypes as _ct
    if hasattr(_ct, "windll"):
        _ct.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ROOTFILM.AutoDriveStudio.V303")
except Exception:
    pass

import webview
import os, sys, re, glob, time, json, socket, shutil, tempfile, hashlib, datetime, threading
import rf_shield as _rf_shield
_rf_shield.check_anti_debug()
from flask import Flask, render_template, request, jsonify

if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
    TEMPLATE_FOLDER = os.path.join(getattr(sys, '_MEIPASS', BASE_DIR), 'templates')
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = os.path.join(BASE_DIR, "pw_browsers")
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    TEMPLATE_FOLDER = os.path.join(BASE_DIR, 'templates')

if sys.platform == "darwin":
    APP_DATA_DIR = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "ROOT_FILM_Auto_Drive_Studio")
else:
    APP_DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ROOT_FILM_Auto_Drive_Studio")
os.makedirs(APP_DATA_DIR, exist_ok=True)

from license_api import (
    get_hardware_id, check_license_online, request_task_session_token,
    activate_key_online, create_qr_order_online, check_order_paid_online
)
from engine_core import (
    compress_to_rar, extract_archive_auto, push_folder_to_nas_request,
    sanitize_filename
)
import gdrive_ops
from gdrive_ops import download_drive_file_resumable, DriveApiManager, DirectDriveDownloader, extract_drive_info

app = Flask(__name__, template_folder=TEMPLATE_FOLDER)

SETTINGS_FILE = os.path.join(APP_DATA_DIR, "studio_settings.json")
DEFAULT_LOCAL_DIR = os.path.join(os.path.expanduser("~"), "Downloads")
os.makedirs(DEFAULT_LOCAL_DIR, exist_ok=True)

def load_settings():
    cfg = {
        "local_dir": DEFAULT_LOCAL_DIR,
        "cache_dir": APP_DATA_DIR,
        "language": "vi",
        "rar_split_mb": 500,
        "threads": 3,
        "nas_link": "",
        "nas_pass": "",
        "nas_keep_local": True
    }
    try:
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                for k in cfg:
                    if k in loaded:
                        cfg[k] = loaded[k]
    except Exception:
        pass
    if not cfg.get("local_dir") or not os.path.exists(cfg["local_dir"]):
        cfg["local_dir"] = DEFAULT_LOCAL_DIR
        os.makedirs(cfg["local_dir"], exist_ok=True)
    return cfg

def save_settings(cfg):
    clean = {k: cfg[k] for k in ("local_dir", "cache_dir", "language", "rar_split_mb", "threads", "nas_link", "nas_pass", "nas_keep_local") if k in cfg}
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

APP_SETTINGS = load_settings()
def _is_en():
    return str(APP_SETTINGS.get("language", "vi")).lower() == "en"
drive_api = DriveApiManager(APP_DATA_DIR)
direct_dl = DirectDriveDownloader(os.path.join(APP_DATA_DIR, "google_auth_cookies.json"))

main_window = None
cancel_event = threading.Event()
pause_event = threading.Event()
stats_lock = threading.Lock()

task_state = {
    "is_running": False,
    "running": False,
    "paused": False,
    "progress": 0,
    "speed_mb": 0.0,
    "speed_mbps": 0.0,
    "eta": "--",
    "eta_str": "--",
    "done_items": 0,
    "total_items": 0,
    "done_bytes": 0,
    "total_bytes": 0,
    "total_gb": 0.0,
    "items": [],
    "queue": [],
    "logs": [],
    "message": "Ready for task..." if _is_en() else "Sẵn sàng tác vụ..."
}

def add_bytes(delta):
    try:
        d = int(delta or 0)
    except Exception:
        return
    with stats_lock:
        cur = int(task_state.get("done_bytes", 0) or 0)
        task_state["done_bytes"] = max(0, cur + d)

def add_log(msg):
    task_state["logs"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
    if len(task_state["logs"]) > 250:
        task_state["logs"] = task_state["logs"][-250:]

def format_eta(sec):
    if sec <= 0 or sec > 86400 * 3:
        return "--"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m}m"
    if m > 0:
        return f"{m}m {s}s"
    return f"{s}s"

def _fmt_duration_vi(sec_val):
    s = max(0, int(sec_val or 0))
    if s >= 3600:
        return f"{s // 3600}g {(s % 3600) // 60:02d}p"
    if s >= 60:
        return f"{s // 60}p {s % 60:02d}s"
    return f"{s}s"

def _inc_active_threads(delta):
    with stats_lock:
        cur = int(task_state.get("active_threads", 0) or 0)
        task_state["active_threads"] = max(0, cur + int(delta))

def _get_speed_profile():
    mode = str(APP_SETTINGS.get("speed_mode") or "turbo").lower()
    if mode == "safe":
        return {"mode": "safe", "dl_threads": 2, "up_workers": 2, "up_chunk_mb": 8, "up_max_chunk_mb": 16, "up_rps": 1.5}
    if mode == "balanced":
        return {"mode": "balanced", "dl_threads": 4, "up_workers": 4, "up_chunk_mb": 16, "up_max_chunk_mb": 32, "up_rps": 2.0}
    return {"mode": "turbo", "dl_threads": 8, "up_workers": 6, "up_chunk_mb": 16, "up_max_chunk_mb": 64, "up_rps": 2.2}

def speed_eta_monitor(total_bytes_est=0):
    from collections import deque as _deque
    start_ts = time.time()
    samples = _deque()
    with stats_lock:
        init_b = int(task_state.get("done_bytes", 0) or 0)
        task_state["start_time"] = start_ts
        task_state["elapsed_str"] = "0s"
    samples.append((start_ts, init_b))

    while task_state.get("is_running") and not cancel_event.is_set():
        time.sleep(0.5)
        now = time.time()
        with stats_lock:
            done_b = int(task_state.get("done_bytes", 0) or 0)
            tot_b = int(task_state.get("total_bytes", 0) or total_bytes_est or 0)
            done_it = int(task_state.get("done_items", 0) or 0)
            tot_it = int(task_state.get("total_items", 0) or 0)

        # Nếu done_bytes vừa reset về 0 (chuyển từ bước Nén RAR sang Tải lên) thì reset cửa sổ tốc độ
        if samples and done_b < samples[-1][1]:
            samples.clear()
        samples.append((now, done_b))
        while len(samples) > 2 and (now - samples[0][0]) > 6.0:
            samples.popleft()

        if pause_event.is_set():
            speed_mbps = 0.0
        elif len(samples) >= 2:
            dt_w = max(0.25, samples[-1][0] - samples[0][0])
            db_w = max(0, samples[-1][1] - samples[0][1])
            speed_mbps = (db_w / (1024 * 1024)) / dt_w
        else:
            speed_mbps = 0.0

        elapsed_sec = max(0, int(now - start_ts))
        elapsed_str = _fmt_duration_vi(elapsed_sec)
        eta_txt = "--"

        if tot_b > 0:
            pct = min(99.9, round((done_b / tot_b) * 100.0, 1))
            if speed_mbps > 0.02 and done_b < tot_b:
                rem_sec = int(((tot_b - done_b) / (1024 * 1024)) / speed_mbps)
                eta_txt = _fmt_duration_vi(rem_sec)
            with stats_lock:
                if task_state.get("is_running"):
                    task_state["progress"] = pct
                    task_state["total_gb"] = round(tot_b / (1024 ** 3), 2)
        else:
            pct = min(95.0, round((done_it / max(1, tot_it)) * 95.0, 1)) if tot_it > 0 else 0.0
            if tot_it > 0 and done_it > 0 and elapsed_sec >= 2 and done_it < tot_it:
                rem_sec = int((tot_it - done_it) / (done_it / elapsed_sec))
                eta_txt = _fmt_duration_vi(rem_sec)
            with stats_lock:
                if task_state.get("is_running"):
                    task_state["progress"] = pct
                    task_state["total_gb"] = round(done_b / (1024 ** 3), 2)

        with stats_lock:
            if task_state.get("is_running"):
                sp = round(speed_mbps, 2)
                task_state["speed_mb"] = sp
                task_state["speed_mbps"] = sp
                task_state["eta"] = eta_txt
                task_state["eta_str"] = eta_txt
                task_state["elapsed_str"] = elapsed_str

def _fmt_local_size(num_bytes):
    try:
        n = float(num_bytes or 0)
    except Exception:
        return ""
    if n <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024.0 or unit == "TB":
            return f"{int(n)} {unit}" if unit == "B" else f"{n:.2f} {unit}" if unit in ("GB", "TB") else f"{n:.1f} {unit}"
        n /= 1024.0
    return ""

def get_local_folder_items(folder_path):
    if not folder_path or not os.path.exists(folder_path):
        folder_path = APP_SETTINGS.get("local_dir") or DEFAULT_LOCAL_DIR
        os.makedirs(folder_path, exist_ok=True)
    entries = []
    try:
        for name in sorted(os.listdir(folder_path)):
            if name.startswith(".") or name.lower() in ("$recycle.bin", "system volume information"):
                continue
            full_p = os.path.join(folder_path, name)
            is_dir = os.path.isdir(full_p)
            sz = 0
            mtime_ts = 0.0
            created_ts = 0.0
            mtime = ""
            created = ""
            try:
                st = os.stat(full_p)
                if not is_dir:
                    sz = st.st_size
                mtime_ts = float(st.st_mtime)
                created_ts = float(getattr(st, "st_birthtime", st.st_ctime))
                mtime = time.strftime("%d/%m/%Y", time.localtime(mtime_ts))
                created = time.strftime("%d/%m/%Y", time.localtime(created_ts))
            except Exception:
                pass
            entries.append({
                "name": name,
                "path": full_p,
                "is_folder": is_dir,
                "is_dir": is_dir,
                "size": sz,
                "size_str": "" if is_dir else _fmt_local_size(sz),
                "modified": mtime,
                "mtime": mtime,
                "mtime_ts": mtime_ts,
                "created": created or mtime,
                "created_ts": created_ts or mtime_ts
            })
    except Exception as e:
        raise RuntimeError(f"Không đọc được thư mục: {str(e)}")
    entries.sort(key=lambda x: (not x["is_folder"], x["name"].lower()))
    return folder_path, entries

def _normalize_mode(raw_mode):
    mapping = {
        "raw_upload": "up_raw",
        "up_raw": "up_raw",
        "rar_upload": "up_rar",
        "up_rar": "up_rar",
        "split_rar": "up_rar_split",
        "up_rar_split": "up_rar_split",
        "raw_download": "dl_raw",
        "dl_raw": "dl_raw",
        "dl_extract": "dl_extract",
        "dl_nas": "dl_extract_nas",
        "dl_extract_nas": "dl_extract_nas",
        "drive_copy": "drive_to_drive",
        "drive_to_drive": "drive_to_drive",
    }
    return mapping.get(str(raw_mode or "").strip(), "up_raw")

# === RF_ERR_SYSTEM_START ===
import traceback as _rf_tb
import platform as _rf_pf

ERROR_LOG_FILE = os.path.join(APP_DATA_DIR, "error_report.log")
error_reports = []
error_lock = threading.Lock()

class UserFriendlyError(RuntimeError):
    def __init__(self, friendly_msg, raw_detail=""):
        super().__init__(friendly_msg)
        self.friendly_msg = friendly_msg
        self.raw_detail = raw_detail or friendly_msg

def add_error_report(friendly_msg, raw_detail, tb_str="", mode=""):
    rec = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": mode or "",
        "version": globals().get("APP_VERSION", "3.1.6"),
        "os": f"{_rf_pf.system()} {_rf_pf.release()} ({_rf_pf.machine()})",
        "hwid": get_hardware_id(),
        "friendly": str(friendly_msg or ""),
        "raw": str(raw_detail or ""),
        "traceback": str(tb_str or "")
    }
    with error_lock:
        error_reports.append(rec)
        if len(error_reports) > 30:
            del error_reports[:-30]
        task_state["error_count"] = len(error_reports)
    try:
        with open(ERROR_LOG_FILE, "a", encoding="utf-8") as ef:
            ef.write(f"\n[{rec['time']}] VER={rec['version']} | OS={rec['os']} | HWID={rec['hwid']} | MODE={rec['mode']}\n")
            ef.write(f"FRIENDLY: {rec['friendly']}\nRAW: {rec['raw']}\n")
            if rec["traceback"]:
                ef.write(rec["traceback"] + "\n")
    except Exception:
        pass

def translate_user_error(err, is_en=False):
    if isinstance(err, UserFriendlyError):
        return err.friendly_msg, err.raw_detail
    raw = str(err or "").strip()
    low = raw.lower()

    if any(k in low for k in ("storagequotaexceeded", "quota has been exceeded", "drive storage quota")):
        msg = (
            "Your Google Drive storage is full! Please free up space (including Trash) or upgrade storage and try again."
            if is_en else
            "Ổ Google Drive của bạn đã đầy dung lượng trống! Hãy xóa bớt tệp cũ (kể cả trong Thùng rác) hoặc nâng cấp dung lượng rồi thử lại."
        )
        return msg, raw

    if "returned non-zero exit status 9" in low or ("rar.exe" in low and "status 9" in low):
        msg = (
            "Cannot create RAR archive (cache disk full, write permission denied, or duplicate task click). Check free disk space or change Cache folder in Settings."
            if is_en else
            "Không thể tạo tệp nén RAR (có thể do bạn bấm tác vụ 2 lần liên tiếp, ổ lưu Cache bị đầy hoặc thiếu quyền ghi). Hãy kiểm tra dung lượng ổ cứng hoặc đổi thư mục Cache trong Cài đặt."
        )
        return msg, raw

    if "returned non-zero exit status" in low and any(x in low for x in ("rar", "7z", "unrar")):
        msg = (
            "RAR/ZIP compression or extraction failed (source file is open in another app, path too long, or archive is corrupted)."
            if is_en else
            "Quá trình nén hoặc giải nén tệp gặp sự cố (tệp nguồn đang bị mở bởi phần mềm khác, tên đường dẫn quá dài hoặc tệp nén bị lỗi)."
        )
        return msg, raw

    if any(k in low for k in ("winerror 10060", "timed out", "readtimeout", "connecttimeout")):
        msg = (
            "Connection to Google Drive timed out due to unstable internet. Please check your network and try again."
            if is_en else
            "Kết nối mạng tới Google Drive bị gián đoạn quá lâu (hết thời gian chờ). Vui lòng kiểm tra lại mạng Internet và thử lại."
        )
        return msg, raw

    if any(k in low for k in ("winerror 10054", "connectionreseterror", "connectionabortederror", "remotedisconnected")):
        msg = (
            "Network connection was dropped unexpectedly. Please check your cable/Wi-Fi or disable VPN and try again."
            if is_en else
            "Kết nối mạng bị ngắt đột ngột giữa chừng. Vui lòng kiểm tra dây mạng / Wi-Fi hoặc tắt VPN rồi thử lại."
        )
        return msg, raw

    if any(k in low for k in ("getaddrinfo failed", "nameresolutionerror", "failed to resolve", "newconnectionerror")):
        msg = (
            "No Internet connection or cannot reach Google servers. Please check your network."
            if is_en else
            "Không có kết nối Internet hoặc không truy cập được máy chủ Google. Vui lòng kiểm tra lại mạng."
        )
        return msg, raw

    if any(k in low for k in ("invalid_grant", "token has been expired", "httperror 401", "chưa đăng nhập google drive")):
        msg = (
            "Google Drive session expired. Please click your Google Drive account at top-right to log out and sign in again."
            if is_en else
            "Phiên đăng nhập Google Drive đã hết hạn. Vui lòng bấm vào tài khoản Drive ở góc trên bên phải để đăng xuất và đăng nhập lại."
        )
        return msg, raw

    if any(k in low for k in ("ratelimitexceeded", "userratelimitexceeded", "httperror 429")):
        msg = (
            "Google Drive temporarily limited request rate. Please wait a few minutes and try again."
            if is_en else
            "Google Drive đang tạm giới hạn tốc độ do gửi quá nhiều yêu cầu liên tục. Vui lòng chờ vài phút rồi chạy lại."
        )
        return msg, raw

    if "httperror 403" in low or "insufficientfilepermissions" in low or "cannotcopyfile" in low:
        msg = (
            "Permission denied on this Google Drive file/folder. Please check sharing permissions."
            if is_en else
            "Bạn không có quyền truy cập hoặc ghi dữ liệu vào tệp/thư mục Google Drive này. Vui lòng kiểm tra lại quyền chia sẻ."
        )
        return msg, raw

    if "httperror 404" in low or "file not found" in low:
        msg = (
            "File or folder not found on Google Drive (may have been deleted or not shared publicly)."
            if is_en else
            "Không tìm thấy tệp hoặc thư mục trên Google Drive (có thể đã bị xóa hoặc chưa mở quyền chia sẻ)."
        )
        return msg, raw

    if "no space left on device" in low or "errno 28" in low:
        msg = (
            "Your computer hard drive is full! Free up disk space or change the Cache folder in Settings."
            if is_en else
            "Ổ cứng máy tính của bạn đã hết dung lượng trống! Hãy dọn bớt ổ đĩa hoặc vào Cài đặt để đổi thư mục Cache sang ổ khác."
        )
        return msg, raw

    if any(k in low for k in ("winerror 32", "winerror 5", "permissionerror", "access is denied")):
        msg = (
            "Cannot access local file because it is open in another program or lacks permission."
            if is_en else
            "Không thể thao tác với tệp trên máy tính vì tệp đang bị mở bởi phần mềm khác hoặc thiếu quyền truy cập."
        )
        return msg, raw

    # Nếu đã là thông báo tiếng Việt thân thiện do app tự tạo thì giữ nguyên
    if any(ch in raw for ch in "ăâđêôơưáàảãạéèẻẽẹíìỉĩịóòỏõọúùủũụýỳỷỹỵ") and "httperror" not in low and "traceback" not in low and "winerror" not in low:
        return raw, raw

    msg = (
        "An unexpected error occurred during the task. Click '🐞 Error Log' at the top bar to copy technical details for support."
        if is_en else
        "Tác vụ gặp sự cố kỹ thuật. Vui lòng bấm nút '🐞 Log lỗi' ở góc trên để xem chi tiết và gửi hỗ trợ Zalo."
    )
    return msg, raw
# === RF_ERR_SYSTEM_END ===

def run_studio_job(payload):
    job_started_ts = time.time()
    mode = ""
    auto_shutdown = False
    temp_rar_dir = None
    try:
        cancel_event.clear()
        pause_event.clear()

        prof = _get_speed_profile()
        dl_threads = prof["dl_threads"]
        up_workers = prof["up_workers"]
        up_chunk_mb = prof["up_chunk_mb"]
        up_max_chunk_mb = prof.get("up_max_chunk_mb", 64)
        up_rps = prof.get("up_rps", 2.2)

        mode = _normalize_mode(payload.get("mode", "raw_upload"))
        local_paths = payload.get("local_paths") or []
        drive_folder_id = payload.get("target_drive_id") or payload.get("drive_folder_id") or "root"

        raw_urls = payload.get("drive_urls")
        if not raw_urls:
            pasted_txt = str(payload.get("pasted_links") or "")
            raw_urls = [ln.strip() for ln in re.split(r'[\r\n\s,;]+', pasted_txt) if ln.strip()]
        drive_urls = [u for u in raw_urls if u]

        drive_selected_items = payload.get("drive_items") or payload.get("drive_selected_items") or []
        local_dest_dir = payload.get("local_dir") or payload.get("local_dest_dir") or APP_SETTINGS["local_dir"]
        split_mb = max(10, int(payload.get("split_mb") or APP_SETTINGS.get("rar_split_mb") or 500))
        nas_link = (payload.get("nas_link") or APP_SETTINGS.get("nas_link", "")).strip()
        nas_pass = (payload.get("nas_pass") or APP_SETTINGS.get("nas_pass", "")).strip()
        nas_keep = bool(payload.get("nas_keep", APP_SETTINGS.get("nas_keep_local", True)))
        auto_shutdown = bool(payload.get("auto_shutdown", False))

        q_list = []
        failed_items = []
        created_drive_roots = []
        task_state.update({
            "is_running": True,
            "running": True,
            "paused": False,
            "progress": 0,
            "speed_mb": 0.0,
            "speed_mbps": 0.0,
            "eta": "--",
            "eta_str": "--",
            "elapsed_str": "0s",
            "active_threads": 0,
            "speed_mode": prof["mode"],
            "done_items": 0,
            "total_items": 0,
            "done_bytes": 0,
            "total_bytes": 0,
            "total_gb": 0.0,
            "items": q_list,
            "queue": q_list,
            "logs": [],
            "message": "Initializing task..." if _is_en() else "Đang khởi tạo tác vụ..."
        })

        try:
            drive_api.service = gdrive_ops.get_drive_service()
        except Exception:
            pass

        if mode in ("up_raw", "up_rar", "up_rar_split"):
            if not drive_api.is_connected():
                raise UserFriendlyError("Vui lòng bấm 'Kết nối Google Drive' ở góc trên bên phải trước khi tải lên!")
            if not local_paths:
                raise UserFriendlyError("Vui lòng tích chọn ít nhất 1 tệp hoặc thư mục ở khung MÁY TÍNH!")

            total_b = 0
            for p in local_paths:
                if os.path.isfile(p):
                    total_b += os.path.getsize(p)
                elif os.path.isdir(p):
                    for r, _, fs in os.walk(p):
                        for f in fs:
                            try:
                                total_b += os.path.getsize(os.path.join(r, f))
                            except Exception:
                                pass

            quota_info = drive_api.get_storage_quota()
            drive_free = quota_info.get("free", -1)
            need_check = total_b if mode == "up_raw" else int(total_b * 0.92)
            if drive_free >= 0 and need_check > drive_free:
                need_gb = total_b / (1024 ** 3)
                free_gb = drive_free / (1024 ** 3)
                raise UserFriendlyError(
                    f"Ổ Google Drive không đủ dung lượng trống! Dữ liệu cần tải: {need_gb:.2f} GB, nhưng Drive chỉ còn trống {free_gb:.2f} GB. Vui lòng dọn bớt tệp (kể cả Thùng rác) hoặc nâng cấp gói lưu trữ.",
                    raw_detail=f"Pre-check storageQuotaExceeded: need={total_b} bytes ({need_gb:.2f}GB), free={drive_free} bytes ({free_gb:.2f}GB)"
                )

            if mode in ("up_rar", "up_rar_split") and total_b > 0:
                cache_root = APP_SETTINGS.get("cache_dir") or APP_DATA_DIR
                os.makedirs(cache_root, exist_ok=True)
                try:
                    disk_free = shutil.disk_usage(cache_root).free
                    if disk_free < int(total_b * 1.02):
                        need_gb = total_b / (1024 ** 3)
                        free_gb = disk_free / (1024 ** 3)
                        raise UserFriendlyError(
                            f"Ổ đĩa lưu bộ nhớ đệm (Cache) không đủ chỗ trống để nén RAR! Cần khoảng {need_gb:.2f} GB nhưng ổ đĩa ({cache_root}) chỉ còn {free_gb:.2f} GB. Hãy vào Cài đặt → Đổi thư mục Cache sang ổ khác.",
                            raw_detail=f"Cache disk low space at {cache_root}: need={total_b}, free={disk_free}"
                        )
                except UserFriendlyError:
                    raise
                except Exception:
                    pass

            task_state["total_bytes"] = total_b
            task_state["total_gb"] = round(total_b / (1024 ** 3), 2)
            threading.Thread(target=speed_eta_monitor, args=(total_b,), daemon=True).start()

            temp_rar_dir = os.path.join(APP_SETTINGS.get("cache_dir") or APP_DATA_DIR, "_temp_rar_stage", f"job_{int(time.time() * 1000)}")
            upload_queue = []

            if mode in ("up_rar", "up_rar_split"):
                use_split = split_mb if mode == "up_rar_split" else 0
                os.makedirs(temp_rar_dir, exist_ok=True)
                for p in local_paths:
                    while pause_event.is_set() and not cancel_event.is_set():
                        time.sleep(0.25)
                    if cancel_event.is_set():
                        raise InterruptedError("Đã hủy")
                    task_state["message"] = f"Đang nén RAR: {os.path.basename(p)}..."
                    def _rar_prog_cb(_wb, _tb_src, _parts):
                        _pct_r = min(99.0, round((_wb / max(1, _tb_src)) * 100, 1))
                        with stats_lock:
                            task_state["progress"] = _pct_r
                            task_state["done_bytes"] = min(_wb, _tb_src)
                        if use_split > 0:
                            task_state["message"] = f"Đang chia nhỏ RAR ({_pct_r:.0f}% • {_parts} phần): {os.path.basename(p)}..."
                        else:
                            task_state["message"] = f"Đang đóng gói RAR ({_pct_r:.0f}%): {os.path.basename(p)}..."
                    archives = compress_to_rar(p, temp_rar_dir, split_size_mb=use_split, log_cb=add_log, progress_cb=_rar_prog_cb, cancel_evt=cancel_event)
                    for arc in archives:
                        upload_queue.append((arc, drive_folder_id))

                rar_actual_b = sum(os.path.getsize(fp) for fp, _ in upload_queue if os.path.exists(fp))
                if drive_free >= 0 and rar_actual_b > drive_free:
                    raise UserFriendlyError(
                        f"Ổ Google Drive không đủ dung lượng trống cho tệp đã nén ({rar_actual_b/(1024**3):.2f} GB / còn trống {drive_free/(1024**3):.2f} GB)!",
                        raw_detail=f"Post-RAR storageQuotaExceeded: rar_bytes={rar_actual_b}, drive_free={drive_free}"
                    )
                with stats_lock:
                    task_state["total_bytes"] = rar_actual_b
                    task_state["total_gb"] = round(rar_actual_b / (1024 ** 3), 2)
                    task_state["done_bytes"] = 0
                    task_state["progress"] = 0
            else:
                def _collect_raw_up(lp, parent_did):
                    if os.path.isfile(lp):
                        upload_queue.append((lp, parent_did))
                    elif os.path.isdir(lp):
                        dname = os.path.basename(lp.rstrip("\\/"))
                        add_log(f"📁 Tạo thư mục trên Drive: {dname}")
                        created = drive_api.create_folder(dname, parent_did, cancel_evt=cancel_event, log_cb=add_log, err_cb=lambda raw_e: add_error_report(f'Gián đoạn tạo thư mục: {dname}', raw_e, mode=mode))
                        if parent_did == drive_folder_id and isinstance(created, dict) and created.get("id"):
                            created_drive_roots.append({"id": created["id"], "name": dname})
                        for child in sorted(os.listdir(lp)):
                            if not child.startswith("."):
                                _collect_raw_up(os.path.join(lp, child), created["id"])

                for p in local_paths:
                    _collect_raw_up(p, drive_folder_id)

            if not upload_queue:
                raise UserFriendlyError("Không tìm thấy tệp nào trong mục đã chọn để tải lên!")

            q_list.clear()
            for fp, _ in upload_queue:
                sz_f = os.path.getsize(fp)
                q_list.append({"name": os.path.basename(fp), "size_mb": round(sz_f / (1024 * 1024), 1), "size": _fmt_local_size(sz_f), "status": "Chờ"})
            task_state["total_items"] = len(upload_queue)
            avg_up_mb = (sum(os.path.getsize(fp) for fp, _ in upload_queue if os.path.exists(fp)) / max(1, len(upload_queue))) / (1024 * 1024)
            eff_up_workers = up_workers
            if avg_up_mb >= 400:
                eff_up_workers = min(up_workers, 2)
            elif avg_up_mb >= 80:
                eff_up_workers = min(up_workers, 3)
            max_up_workers = min(eff_up_workers, max(1, len(upload_queue)))
            ram_per_worker = 128 // max(1, max_up_workers)
            if ram_per_worker >= 64:
                ram_cap_mb = 64
            elif ram_per_worker >= 32:
                ram_cap_mb = 32
            elif ram_per_worker >= 16:
                ram_cap_mb = 16
            else:
                ram_cap_mb = 8
            dyn_max_chunk_mb = max(4, min(up_max_chunk_mb, ram_cap_mb))
            start_chunk_mb = max(4, min(up_chunk_mb, dyn_max_chunk_mb))
            add_log(f"⚡ Tải lên chuẩn API: {max_up_workers} luồng • Gói tự động {start_chunk_mb}–{dyn_max_chunk_mb} MB • Multipart ≤5MB • Nhịp {up_rps} tệp/s")
            task_state["message"] = f"Uploading (0/{len(upload_queue)})..." if _is_en() else f"Đang tải lên Drive (0/{len(upload_queue)})..."

            up_done_lock = threading.Lock()
            def _upload_worker(idx, fp, target_did):
                while pause_event.is_set() and not cancel_event.is_set():
                    time.sleep(0.25)
                if cancel_event.is_set():
                    raise InterruptedError("Đã hủy")
                q_list[idx]["status"] = "Đang tải lên"
                add_log(f"⬆ Đang tải lên: {os.path.basename(fp)}")
                try:
                    up_res = drive_api.upload_file_resumable(
                        fp, target_did,
                        progress_cb=lambda delta, sent, tot: add_bytes(delta),
                        cancel_evt=cancel_event,
                        log_cb=add_log,
                        err_cb=None,
                        chunk_mb=start_chunk_mb,
                        max_chunk_mb=dyn_max_chunk_mb,
                        rate_limit_rps=up_rps,
                        thread_cb=_inc_active_threads
                    )
                    up_fid = (up_res or {}).get("id") or ""
                    up_link = (up_res or {}).get("webViewLink") or (f"https://drive.google.com/file/d/{up_fid}/view?usp=sharing" if up_fid else "")
                    with up_done_lock:
                        if up_fid:
                            q_list[idx]["file_id"] = up_fid
                        if up_link:
                            q_list[idx]["link"] = up_link
                        q_list[idx]["status"] = "✔ Xong"
                        task_state["done_items"] = task_state.get("done_items", 0) + 1
                        done_now = task_state["done_items"]
                        task_state["message"] = f"Uploading ({done_now}/{len(upload_queue)})..." if _is_en() else f"Đang tải lên Drive ({done_now}/{len(upload_queue)})..."
                except InterruptedError:
                    raise
                except Exception as _up_ex:
                    _short_err = f"{type(_up_ex).__name__}: {str(_up_ex).splitlines()[0][:140]}"
                    with up_done_lock:
                        q_list[idx]["status"] = "✖ Lỗi"
                        q_list[idx]["error"] = _short_err
                        failed_items.append({
                            "kind": "upload",
                            "name": os.path.basename(fp),
                            "local_path": fp,
                            "target_drive_id": target_did,
                            "size": q_list[idx].get("size") or "",
                            "size_mb": q_list[idx].get("size_mb") or 0,
                            "error": _short_err,
                        })
                    add_error_report(f"Thất bại tải lên: {os.path.basename(fp)}", _short_err, mode=mode)
                    add_log(f"✖ Tải lên thất bại: {os.path.basename(fp)} ({_short_err})")

            with _get_tpe_pool(max_workers=max_up_workers) as up_pool:
                futs = [up_pool.submit(_upload_worker, idx, fp, target_did) for idx, (fp, target_did) in enumerate(upload_queue)]
                for fut in _get_as_completed(futs):
                    fut.result()

            task_state["progress"] = 100
            task_state["eta"] = "0s"
            ok_up = len(upload_queue) - len(failed_items)
            if failed_items:
                task_state["message"] = f"⚠ Hoàn tất {ok_up}/{len(upload_queue)} tệp ({len(failed_items)} tệp lỗi — có thể bấm Tải bù)"
                add_log(f"⚠ Xong lô tải lên: {ok_up} thành công, {len(failed_items)} lỗi (đã lưu danh sách tải bù).")
            else:
                task_state["message"] = f"🎉 Completed uploading {len(upload_queue)} file(s) to Google Drive!" if _is_en() else f"🎉 Hoàn tất tải lên {len(upload_queue)} tệp lên Google Drive!"
                add_log("🎉 COMPLETED 100% UPLOAD TASK!" if _is_en() else "🎉 HOÀN TẤT 100% TÁC VỤ TẢI LÊN!")

        elif mode == "drive_to_drive":
            if not drive_api.is_connected():
                raise UserFriendlyError("Vui lòng kết nối Google Drive trước khi sao chép!")
            if not drive_urls:
                raise UserFriendlyError("Vui lòng dán ít nhất 1 link vào cột LINK CÔNG CỘNG để sao chép sang Drive!")

            q_list.clear()
            for u in drive_urls:
                q_list.append({"name": u, "size_mb": 0, "size": "Drive", "status": "Chờ"})
            task_state["total_items"] = len(drive_urls)
            threading.Thread(target=speed_eta_monitor, args=(0,), daemon=True).start()

            for idx, u in enumerate(drive_urls):
                while pause_event.is_set() and not cancel_event.is_set():
                    time.sleep(0.25)
                if cancel_event.is_set():
                    raise InterruptedError("Đã hủy")
                q_list[idx]["status"] = "Đang sao chép"
                task_state["message"] = f"Đang sao chép Drive -> Drive ({idx+1}/{len(drive_urls)})..."
                try:
                    res_obj = drive_api.copy_drive_to_drive_exact(u, drive_folder_id, log_cb=add_log, cancel_evt=cancel_event)
                    c_id = (res_obj or {}).get("id") or ""
                    c_lnk = (res_obj or {}).get("webViewLink") or (f"https://drive.google.com/drive/folders/{c_id}" if c_id else "")
                    q_list[idx]["name"] = (res_obj or {}).get("name", u)
                    if c_id:
                        q_list[idx]["file_id"] = c_id
                    if c_lnk:
                        q_list[idx]["link"] = c_lnk
                    q_list[idx]["status"] = "✔ Xong"
                    task_state["done_items"] = task_state.get("done_items", 0) + 1
                except InterruptedError:
                    raise
                except Exception as _d2d_ex:
                    _short_err = f"{type(_d2d_ex).__name__}: {str(_d2d_ex).splitlines()[0][:140]}"
                    q_list[idx]["status"] = "✖ Lỗi"
                    q_list[idx]["error"] = _short_err
                    failed_items.append({
                        "kind": "drive_to_drive",
                        "name": q_list[idx].get("name") or u,
                        "url": u,
                        "target_drive_id": drive_folder_id,
                        "size": "Drive",
                        "size_mb": 0,
                        "error": _short_err,
                    })
                    add_error_report(f"Thất bại sao chép Drive: {u}", _short_err, mode=mode)
                    add_log(f"✖ Sao chép thất bại: {u} ({_short_err})")
                task_state["progress"] = round(((idx + 1) / len(drive_urls)) * 100, 1)

            task_state["progress"] = 100
            task_state["eta"] = "0s"
            task_state["message"] = f"🎉 Copied {len(drive_urls)} link(s) to your Google Drive!" if _is_en() else f"🎉 Đã sao chép nguyên bản {len(drive_urls)} link sang Drive của bạn!"

        elif mode in ("dl_raw", "dl_extract", "dl_extract_nas"):
            if mode == "dl_extract_nas" and not nas_link:
                raise UserFriendlyError("Bạn chưa nhập Link Request NAS! Hãy điền link NAS ở thanh tùy chọn bên dưới.")

            work_dir = os.path.join(APP_SETTINGS.get("cache_dir") or APP_DATA_DIR, "_temp_nas_stage") if (mode == "dl_extract_nas" and not nas_keep) else local_dest_dir
            os.makedirs(work_dir, exist_ok=True)

            creds_api = None
            try:
                creds_api = gdrive_ops.get_drive_credentials()
            except Exception:
                pass

            all_dl_tasks = []
            created_folders = []

            for item in drive_selected_items:
                fid = item.get("id")
                if not fid:
                    continue
                if item.get("is_folder"):
                    if not drive_api.is_connected():
                        raise UserFriendlyError("Chưa kết nối Google Drive!")
                    add_log(f"📂 Đang quét thư mục Drive của bạn: {item.get('name', fid)}...")
                    ftasks, root_local = drive_api.collect_own_folder_tasks(fid, work_dir, cancel_evt=cancel_event, log_cb=add_log)
                    all_dl_tasks.extend(ftasks)
                    created_folders.append(root_local)
                else:
                    f_sz = 0
                    if creds_api is not None:
                        try:
                            meta_f = gdrive_ops._probe_drive_file_meta(fid)
                            f_sz = int(meta_f.get("size") or 0)
                        except Exception:
                            pass
                    all_dl_tasks.append({
                        "id": fid,
                        "save_dir": work_dir,
                        "name": sanitize_filename(item.get("name") or f"File_{fid}"),
                        "size": f_sz,
                        "via_api": True
                    })

            for u in drive_urls:
                kind, did, rk = extract_drive_info(u)
                if not kind or not did:
                    add_log(f"⚠ Bỏ qua link không hợp lệ: {u}")
                    continue
                if kind == "file":
                    f_name = None
                    f_sz = 0
                    try_api = False
                    if creds_api is not None:
                        try:
                            meta_f = gdrive_ops._probe_drive_file_meta(did, resource_key=rk)
                            f_name = sanitize_filename(meta_f.get("name") or f"File_{did}")
                            f_sz = int(meta_f.get("size") or 0)
                            try_api = True
                        except Exception:
                            pass
                    all_dl_tasks.append({
                        "id": did, "save_dir": work_dir, "name": f_name,
                        "size": f_sz, "rk": rk, "via_api": False, "try_api_first": try_api
                    })
                else:
                    add_log(f"🔍 Đang quét Folder công cộng ID: {did}...")
                    ftasks, root_local = direct_dl.parse_folder_tasks(did, work_dir, resource_key=rk, cancel_evt=cancel_event, log_cb=add_log)
                    for ft in ftasks:
                        if creds_api is not None and not ft.get("via_api"):
                            ft["try_api_first"] = True
                    all_dl_tasks.extend(ftasks)
                    created_folders.append(root_local)

            if not all_dl_tasks:
                raise UserFriendlyError("Vui lòng tích chọn mục bên GOOGLE DRIVE hoặc thêm link vào cột LINK CÔNG CỘNG!")

            if not drive_api.is_connected() and len(all_dl_tasks) == 500 and drive_urls:
                add_log("⚠ Bạn chưa kết nối Google Drive nên chế độ quét công cộng bị Google giới hạn 500 tệp/thư mục. Hãy kết nối Google Drive ở góc trên để tải không giới hạn!")

            est_total_b = 0
            q_list.clear()
            for t in all_dl_tasks:
                try:
                    sz_b = int(t.get("size") or 0)
                except Exception:
                    sz_b = 0
                est_total_b += sz_b
                q_list.append({
                    "name": t.get("name") or t["id"],
                    "size_mb": round(sz_b / (1024 * 1024), 1) if sz_b > 0 else 0,
                    "size": _fmt_local_size(sz_b) if sz_b > 0 else "",
                    "status": "Chờ"
                })
            task_state["total_bytes"] = est_total_b
            task_state["total_gb"] = round(est_total_b / (1024 ** 3), 2)
            task_state["total_items"] = len(all_dl_tasks)
            add_log(f"⚡ Khởi chạy tăng tốc IDM: tối đa {dl_threads} luồng ({len(all_dl_tasks):,} tệp)")
            threading.Thread(target=speed_eta_monitor, args=(est_total_b,), daemon=True).start()

            big_file_count = sum(1 for t in all_dl_tasks if int(t.get("size") or 0) >= 24 * 1024 * 1024)
            big_dl_sem = threading.Semaphore(1 if big_file_count <= 1 else 2)
            per_big_threads = dl_threads if big_file_count <= 1 else max(2, dl_threads // 2)

            downloaded_files = []
            dl_done_lock = threading.Lock()
            def _download_worker(idx, t):
                try:
                    while pause_event.is_set() and not cancel_event.is_set():
                        time.sleep(0.25)
                    if cancel_event.is_set():
                        raise InterruptedError("Đã hủy")
                    q_list[idx]["status"] = "Đang tải về"
                    sz_hint = int(t.get("size") or 0)
                    use_api = (creds_api is not None) and (t.get("via_api") or t.get("try_api_first")) and bool(t.get("name"))
                    saved_fp = None

                    if use_api:
                        target_fp = os.path.join(t["save_dir"], t["name"])
                        is_big = sz_hint >= 24 * 1024 * 1024
                        try:
                            if is_big:
                                with big_dl_sem:
                                    saved_fp = gdrive_ops.download_drive_file_resumable(
                                        creds_api, t["id"], target_fp,
                                        total_size=sz_hint,
                                        delta_cb=add_bytes,
                                        cancel_event=cancel_event,
                                        log_cb=add_log,
                                        resource_key=t.get("rk"),
                                        parent_id=t.get("parent_id"),
                                        parent_rk=t.get("parent_rk"),
                                        max_threads=per_big_threads,
                                        thread_cb=_inc_active_threads
                                    )
                            else:
                                saved_fp = gdrive_ops.download_drive_file_resumable(
                                    creds_api, t["id"], target_fp,
                                    total_size=sz_hint,
                                    delta_cb=add_bytes,
                                    cancel_event=cancel_event,
                                    log_cb=add_log,
                                    resource_key=t.get("rk"),
                                    parent_id=t.get("parent_id"),
                                    parent_rk=t.get("parent_rk"),
                                    max_threads=1,
                                    thread_cb=_inc_active_threads
                                )
                            add_log(f"✔ Tải xong: {os.path.basename(saved_fp)}")
                        except InterruptedError:
                            raise
                        except Exception:
                            if t.get("via_api"):
                                raise
                            saved_fp = None

                    if not saved_fp:
                        _inc_active_threads(1)
                        try:
                            saved_fp = direct_dl.download_file(
                                t["id"], t["save_dir"], suggested_name=t.get("name"), resource_key=t.get("rk"),
                                parent_id=t.get("parent_id"), parent_rk=t.get("parent_rk"),
                                bytes_cb=add_bytes, cancel_evt=cancel_event, log_cb=add_log
                            )
                        finally:
                            _inc_active_threads(-1)

                    actual_sz = os.path.getsize(saved_fp) if os.path.exists(saved_fp) else sz_hint
                    with dl_done_lock:
                        downloaded_files.append(saved_fp)
                        q_list[idx]["name"] = os.path.basename(saved_fp)
                        q_list[idx]["size_mb"] = round(actual_sz / (1024 * 1024), 1)
                        q_list[idx]["size"] = _fmt_local_size(actual_sz)
                        q_list[idx]["status"] = "✔ Đã tải"
                        task_state["done_items"] = task_state.get("done_items", 0) + 1
                        done_now = task_state["done_items"]
                        task_state["message"] = f"Downloading ({done_now}/{len(all_dl_tasks)})..." if _is_en() else f"Đang tải về ({done_now}/{len(all_dl_tasks)})..."
                except InterruptedError:
                    raise
                except Exception as _dl_ex:
                    _short_err = f"{type(_dl_ex).__name__}: {str(_dl_ex).splitlines()[0][:140]}"
                    _dl_nm = q_list[idx].get('name') or t.get('name') or t.get('id') or f'File_{idx+1}'
                    with dl_done_lock:
                        q_list[idx]['status'] = '✖ Lỗi'
                        q_list[idx]['error'] = _short_err
                        failed_items.append({'kind': 'download', 'name': _dl_nm, 'size': q_list[idx].get('size') or '', 'size_mb': q_list[idx].get('size_mb') or 0, 'error': _short_err, 'task': dict(t)})
                    add_error_report(f'Thất bại tải về: {_dl_nm}', _short_err, mode=mode)
                    add_log(f'✖ Tải về thất bại: {_dl_nm} ({_short_err})')

            max_dl_workers = min(dl_threads, max(1, len(all_dl_tasks)))
            with _get_tpe_pool(max_workers=max_dl_workers) as dl_pool:
                futs = [dl_pool.submit(_download_worker, idx, t) for idx, t in enumerate(all_dl_tasks)]
                for fut in _get_as_completed(futs):
                    fut.result()

            extracted_dirs = set(created_folders)
            if mode in ("dl_extract", "dl_extract_nas"):
                task_state["message"] = "Đang tự động giải nén các tệp RAR / ZIP..."
                for fp in downloaded_files:
                    while pause_event.is_set() and not cancel_event.is_set():
                        time.sleep(0.25)
                    if cancel_event.is_set():
                        raise InterruptedError("Đã hủy")
                    if fp.lower().endswith((".rar", ".zip", ".7z")):
                        folder_name = sanitize_filename(re.sub(r'(\.part\d+)?\.(rar|zip|7z)$', '', os.path.basename(fp), flags=re.IGNORECASE))
                        dest_ex = os.path.join(os.path.dirname(fp), folder_name)
                        if extract_archive_auto(fp, dest_ex, log_cb=add_log):
                            extracted_dirs.add(dest_ex)

            if mode == "dl_extract_nas":
                targets_to_nas = list(extracted_dirs) if extracted_dirs else [work_dir]
                for folder_nas in targets_to_nas:
                    while pause_event.is_set() and not cancel_event.is_set():
                        time.sleep(0.25)
                    if cancel_event.is_set():
                        raise InterruptedError("Đã hủy")
                    proj_label = os.path.basename(folder_nas.rstrip("\\/")) or "Drive_To_NAS"
                    task_state["message"] = f"Đang đẩy sang NAS: {proj_label}..."
                    push_folder_to_nas_request(nas_link, nas_pass, proj_label, folder_nas, log_cb=add_log)

                if not nas_keep and os.path.exists(work_dir):
                    shutil.rmtree(work_dir, ignore_errors=True)
                    add_log("🧹 Đã tự động xóa dữ liệu tạm trên máy tính sau khi đẩy lên NAS.")

            task_state["progress"] = 100
            task_state["eta"] = "0s"
            task_state["message"] = f"🎉 Completed full workflow ({len(downloaded_files)} file(s))!" if _is_en() else f"🎉 Hoàn tất toàn bộ quy trình ({len(downloaded_files)} tệp)!"
            add_log("🎉 COMPLETED 100%!" if _is_en() else "🎉 HOÀN TẤT 100%!")
        _build_and_store_job_report_safe(locals())


    except InterruptedError:
        task_state["progress"] = 0
        task_state["active_threads"] = 0
        task_state["message"] = "🛑 Đã dừng tác vụ!"
        add_log("🛑 Người dùng đã dừng tác vụ.")
    except Exception as e:
        task_state["progress"] = 0
        task_state["active_threads"] = 0
        friendly_msg, raw_detail = translate_user_error(e, is_en=_is_en())
        add_error_report(friendly_msg, raw_detail, tb_str=_rf_tb.format_exc(), mode=mode)
        task_state["message"] = f"❌ {friendly_msg}"
        add_log(f"❌ {friendly_msg}")
    finally:
        if temp_rar_dir and os.path.exists(temp_rar_dir):
            if not failed_items:

                shutil.rmtree(temp_rar_dir, ignore_errors=True)
        if auto_shutdown and task_state.get("progress") == 100 and not cancel_event.is_set():
            add_log("⏻ Hoàn tất 100%! Máy tính sẽ tự động tắt sau 30 giây...")
            task_state["message"] = "⏻ Đã xong 100%! Tự động tắt máy sau 30 giây..."
            if os.name == "nt":
                os.system("shutdown /s /t 30")
            elif sys.platform == "darwin":
                __import__("subprocess").Popen(["/usr/bin/osascript", "-e", 'tell app "System Events" to shut down'])
        direct_dl.close_all()
        with stats_lock:
            task_state["active_threads"] = 0
            task_state["is_running"] = False
            task_state["running"] = False

@app.route("/")
def index():
    return render_template("index.html", settings=APP_SETTINGS, hwid=get_hardware_id())

APP_VERSION = "3.2.7"
GITHUB_REPO = "rootfilmvn-ux/auto-drive-studio-updates"

update_state = {
    "checking": False,
    "downloading": False,
    "progress": 0,
    "has_update": False,
    "latest_version": APP_VERSION,
    "download_url": "",
    "asset_name": "",
    "release_notes": "",
    "error": ""
}

def _parse_ver_tuple(v_str):
    nums = [int(x) for x in re.findall(r'\d+', str(v_str or "0"))]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums[:3])

def _pick_release_asset(assets):
    import platform as _pf
    target_ext = ".dmg" if sys.platform == "darwin" else ".exe"
    cands = [a for a in (assets or []) if str(a.get("name") or "").lower().endswith(target_ext)]
    if not cands:
        return "", ""
    if sys.platform == "darwin" and len(cands) > 1:
        mach = _pf.machine().lower()
        if mach in ("arm64", "aarch64"):
            want = ("applesilicon", "silicon", "arm64", "m1", "m2", "m3", "m4")
        else:
            want = ("intel", "x64", "x86_64", "amd64")
        for a in cands:
            nm = str(a.get("name") or "").lower()
            if any(k in nm for k in want):
                return a.get("browser_download_url") or "", str(a.get("name") or "")
    return cands[0].get("browser_download_url") or "", str(cands[0].get("name") or "")

@app.route("/api/update/check", methods=["GET"])
def api_update_check():
    import requests
    update_state["checking"] = True
    update_state["error"] = ""
    try:
        api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
        s = requests.Session()
        s.trust_env = False
        r = s.get(
            api_url,
            headers={"User-Agent": "RootFilmAutoDriveStudio/3.2.7", "Accept": "application/vnd.github+json"},
            timeout=10
        )
        if r.status_code == 404:
            update_state["checking"] = False
            update_state["has_update"] = False
            update_state["latest_version"] = APP_VERSION
            return jsonify({"ok": True, "current_version": APP_VERSION, **update_state})
        r.raise_for_status()
        data = r.json()
        tag = str(data.get("tag_name") or data.get("name") or APP_VERSION).strip()
        latest_clean = tag.lstrip("vV")
        assets = data.get("assets") or []
        dl_url, asset_name = _pick_release_asset(assets)
        has_upd = (_parse_ver_tuple(latest_clean) > _parse_ver_tuple(APP_VERSION)) and bool(dl_url)
        update_state.update({
            "checking": False,
            "has_update": has_upd,
            "latest_version": latest_clean,
            "download_url": dl_url,
            "asset_name": asset_name,
            "release_notes": str(data.get("body") or "")[:600]
        })
        return jsonify({"ok": True, "current_version": APP_VERSION, **update_state})
    except Exception as e:
        err_s = str(e)
        update_state["checking"] = False
        update_state["error"] = err_s
        return jsonify({"ok": False, "current_version": APP_VERSION, "error": err_s})

@app.route("/api/update/status", methods=["GET"])
def api_update_status():
    return jsonify(update_state)

@app.route("/api/update/install", methods=["POST"])
def api_update_install():
    if update_state.get("downloading"):
        return jsonify({"ok": False, "error": "Đang tải bản cập nhật..."})
    dl_url = update_state.get("download_url")
    asset_name = update_state.get("asset_name") or ("ROOT_FILM_Update.dmg" if sys.platform == "darwin" else "ROOT_FILM_Update_Setup.exe")
    if not dl_url:
        return jsonify({"ok": False, "error": "Chưa tìm thấy tệp cài đặt trong bản Release!"})

    def _do_download_and_apply():
        import requests, subprocess
        update_state["downloading"] = True
        update_state["progress"] = 1
        update_state["error"] = ""
        try:
            save_folder = DEFAULT_LOCAL_DIR if sys.platform == "darwin" else tempfile.gettempdir()
            dest_file = os.path.join(save_folder, asset_name)
            s = requests.Session()
            s.trust_env = False
            with s.get(dl_url, headers={"User-Agent": "RootFilmAutoDriveStudio/3.2.7"}, stream=True, timeout=(15, 60), allow_redirects=True) as r:
                r.raise_for_status()
                total = int(r.headers.get("Content-Length") or 0)
                done = 0
                with open(dest_file, "wb") as f:
                    for chunk in r.iter_content(chunk_size=262144):
                        if not chunk:
                            continue
                        f.write(chunk)
                        done += len(chunk)
                        if total > 0:
                            update_state["progress"] = min(99, int((done * 100) / total))
            update_state["progress"] = 100
            time.sleep(0.5)
            if os.name == "nt":
                subprocess.Popen([dest_file, "/SILENT", "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"], close_fds=True)
                time.sleep(1.0)
                os._exit(0)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", dest_file])
        except Exception as ex:
            update_state["downloading"] = False
            update_state["error"] = str(ex)

    threading.Thread(target=_do_download_and_apply, daemon=True).start()
    return jsonify({"ok": True})

@app.route("/api/license/status")
def api_license_status():
    return jsonify(check_license_online())

@app.route("/api/license/activate", methods=["POST"])
def api_license_activate():
    d = request.json or {}
    return jsonify(activate_key_online(d.get("key", ""), d.get("email", "")))

@app.route("/api/license/create_order", methods=["POST"])
def api_license_create_order():
    d = request.json or {}
    return jsonify(create_qr_order_online(d.get("plan", "1y"), d.get("email", ""), d.get("coupon", "")))

@app.route("/api/license/check_order")
def api_license_check_order():
    code = request.args.get("order_code", "")
    return jsonify(check_order_paid_online(code))

@app.route("/api/settings", methods=["GET", "POST"])
def api_save_settings():
    if request.method == "GET":
        return jsonify({"ok": True, "settings": APP_SETTINGS})
    d = request.json or {}
    if "rar_split_mb" in d:
        APP_SETTINGS["rar_split_mb"] = int(d["rar_split_mb"] or 500)
    if "nas_share_link" in d or "nas_link" in d:
        APP_SETTINGS["nas_link"] = (d.get("nas_share_link") or d.get("nas_link") or "").strip()
    if "nas_password" in d or "nas_pass" in d:
        APP_SETTINGS["nas_pass"] = (d.get("nas_password") or d.get("nas_pass") or "").strip()
    if "nas_keep_local" in d:
        APP_SETTINGS["nas_keep_local"] = bool(d["nas_keep_local"])
    if "local_dir" in d and d["local_dir"]:
        APP_SETTINGS["local_dir"] = d["local_dir"]
    if "cache_dir" in d and d["cache_dir"]:
        APP_SETTINGS["cache_dir"] = d["cache_dir"]
        os.makedirs(APP_SETTINGS["cache_dir"], exist_ok=True)
    if "language" in d and d["language"] in ("vi", "en"):
        APP_SETTINGS["language"] = d["language"]
    os.makedirs(APP_SETTINGS["local_dir"], exist_ok=True)
    save_settings(APP_SETTINGS)
    return jsonify({"ok": True, "settings": APP_SETTINGS})

def _calc_cache_bytes():
    cdir = APP_SETTINGS.get("cache_dir") or APP_DATA_DIR
    total = 0
    for sub in ("_temp_rar_stage", "_temp_nas_stage"):
        sp = os.path.join(cdir, sub)
        if os.path.exists(sp):
            for r, _, fs in os.walk(sp):
                for f in fs:
                    try:
                        total += os.path.getsize(os.path.join(r, f))
                    except Exception:
                        pass
    return total

@app.route("/api/cache/info", methods=["GET"])
def api_cache_info():
    cdir = APP_SETTINGS.get("cache_dir") or APP_DATA_DIR
    mb = round(_calc_cache_bytes() / (1024 * 1024), 2)
    return jsonify({"ok": True, "cache_dir": cdir, "size_mb": mb})

@app.route("/api/cache/choose_dir", methods=["POST"])
def api_cache_choose_dir():
    if main_window is not None:
        res = main_window.create_file_dialog(webview.FOLDER_DIALOG, directory=APP_SETTINGS.get("cache_dir") or APP_DATA_DIR)
        if res and len(res) > 0:
            APP_SETTINGS["cache_dir"] = res[0]
            os.makedirs(res[0], exist_ok=True)
            save_settings(APP_SETTINGS)
            return jsonify({"ok": True, "cache_dir": res[0]})
    return jsonify({"ok": False})

@app.route("/api/cache/clear", methods=["POST"])
def api_cache_clear():
    cdir = APP_SETTINGS.get("cache_dir") or APP_DATA_DIR
    for sub in ("_temp_rar_stage", "_temp_nas_stage"):
        sp = os.path.join(cdir, sub)
        if os.path.exists(sp):
            shutil.rmtree(sp, ignore_errors=True)
    return jsonify({"ok": True, "size_mb": 0})

@app.route("/api/local/list", methods=["POST"])
def api_local_list():
    path = (request.json or {}).get("path") or APP_SETTINGS["local_dir"]
    try:
        cur, entries = get_local_folder_items(path)
        return jsonify({"ok": True, "path": cur, "parent": os.path.dirname(cur), "items": entries})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/local/choose_dir", methods=["POST"])
def api_local_choose_dir():
    if main_window is not None:
        res = main_window.create_file_dialog(webview.FOLDER_DIALOG, directory=APP_SETTINGS["local_dir"])
        if res and len(res) > 0:
            APP_SETTINGS["local_dir"] = res[0]
            save_settings(APP_SETTINGS)
            cur, entries = get_local_folder_items(res[0])
            return jsonify({"ok": True, "path": cur, "parent": os.path.dirname(cur), "items": entries})
    return jsonify({"ok": False})

@app.route("/api/local/mkdir", methods=["POST"])
def api_local_mkdir():
    d = request.json or {}
    try:
        base = str(d.get("parent") or d.get("path") or APP_SETTINGS.get("local_dir") or DEFAULT_LOCAL_DIR).strip()
        raw_name = str(d.get("name") or "").strip()
        if not raw_name:
            return jsonify({"ok": False, "error": "Vui lòng nhập tên thư mục!"}), 400
        name = sanitize_filename(raw_name)
        target_p = os.path.join(base, name)
        os.makedirs(target_p, exist_ok=True)
        return jsonify({"ok": True, "path": target_p, "name": name})
    except Exception as e:
        return jsonify({"ok": False, "error": f"Không thể tạo thư mục: {e}"}), 400

@app.route("/api/drive/mkdir", methods=["POST"])
def api_drive_mkdir():
    d = request.json or {}
    try:
        if not drive_api.is_connected():
            return jsonify({"ok": False, "error": "Vui lòng kết nối Google Drive trước khi tạo thư mục!"}), 400
        raw_name = str(d.get("name") or "").strip()
        if not raw_name:
            return jsonify({"ok": False, "error": "Vui lòng nhập tên thư mục Google Drive!"}), 400
        created = drive_api.create_folder(raw_name, d.get("parent_id") or "root")
        return jsonify({"ok": True, "folder": created})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/drive/share", methods=["POST"])
def api_drive_share():
    fid = (request.json or {}).get("file_id", "")
    try:
        link = drive_api.set_public_anyone(fid)
        return jsonify({"ok": True, "link": link})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400

# === RF_SPEED_API_START ===
@app.route("/api/settings/speed", methods=["GET", "POST"])
def api_speed_mode():
    if request.method == "POST":
        data = request.json or {}
        mode = str(data.get("speed_mode") or "turbo").lower()
        if mode not in ("turbo", "balanced", "safe"):
            mode = "turbo"
        APP_SETTINGS["speed_mode"] = mode
        for fn_name in ("save_settings", "save_app_settings"):
            fn = globals().get(fn_name)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
                break
        return jsonify({"ok": True, "profile": _get_speed_profile()})
    return jsonify({"ok": True, "profile": _get_speed_profile()})
# === RF_SPEED_API_END ===

@app.route("/api/logs/errors", methods=["GET"])
def api_get_error_logs():
    with error_lock:
        items = list(reversed(error_reports))
    return jsonify({
        "ok": True,
        "count": len(items),
        "version": APP_VERSION,
        "hwid": get_hardware_id(),
        "os": f"{_rf_pf.system()} {_rf_pf.release()} ({_rf_pf.machine()})",
        "items": items
    })

@app.route("/api/logs/errors/clear", methods=["POST"])
def api_clear_error_logs():
    with error_lock:
        error_reports.clear()
        task_state["error_count"] = 0
    try:
        if os.path.exists(ERROR_LOG_FILE):
            os.remove(ERROR_LOG_FILE)
    except Exception:
        pass
    return jsonify({"ok": True})

# === RF_JOB_REPORT_ENGINE_START ===
_RF_REPORT_LOCK = threading.Lock()
_RF_REPORT_STORE = {
    "last_report": None,
    "last_report_id": "",
    "active_job": None,
    "peak_speed_mbps": 0.0,
    "report_built": False,
    "retry_context": None,
}

_RF_MODE_LABELS_VI = {
    "up_raw": "Tải lên Google Drive",
    "up_rar": "Tự động nén RAR + Tải lên",
    "up_rar_split": "Chia nhỏ RAR + Tải lên",
    "dl_raw": "Tải về đa luồng IDM",
    "dl_extract": "Tải về + Tự giải nén",
    "dl_extract_nas": "Tải + Giải nén + Đẩy NAS",
    "drive_to_drive": "Sao chép Drive → Drive",
}

def _rf_rpt_fmt_size_vi(num_bytes):
    try:
        b = float(num_bytes or 0)
    except Exception:
        b = 0.0
    if b <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(b)} B"
            return f"{b:.1f}".replace(".", ",") + f" {unit}"
        b /= 1024.0
    return f"{b:.1f}".replace(".", ",") + " TB"

def _rf_rpt_fmt_dur_vi(sec):
    s = max(1, int(round(float(sec or 0))))
    h, rem = divmod(s, 3600)
    m, sec_r = divmod(rem, 60)
    if h > 0:
        return f"{h} giờ {m} phút {sec_r} giây"
    if m > 0:
        return f"{m} phút {sec_r} giây"
    return f"{sec_r} giây"

def _rf_speed_mode_label(sm):
    m = str(sm or "turbo").lower()
    if m == "turbo":
        return "Siêu tốc (8 luồng)"
    if m == "balanced":
        return "Cân bằng"
    if m == "stable":
        return "Ổn định"
    return str(sm or "Mặc định")

@app.before_request
def _rf_capture_task_start_meta():
    try:
        if request.method == "POST" and request.path in ("/api/task/start", "/api/start", "/api/run"):
            data = request.get_json(silent=True) or {}
            local_paths = data.get("local_paths") or data.get("local_items") or data.get("selected_local") or []
            if isinstance(local_paths, str):
                local_paths = [local_paths]
            public_links = data.get("public_links") or data.get("links") or []
            if isinstance(public_links, str):
                public_links = [public_links]
            drive_items = data.get("drive_items") or data.get("selected_drive") or []
            with _RF_REPORT_LOCK:
                _RF_REPORT_STORE["active_job"] = {
                    "start_ts": time.time(),
                    "mode": str(data.get("mode") or "up_raw"),
                    "local_paths": list(local_paths),
                    "local_dest_dir": str(data.get("local_dest_dir") or data.get("local_dir") or data.get("dest_dir") or ""),
                    "drive_folder_id": str(data.get("drive_folder_id") or data.get("target_drive_id") or data.get("drive_dir") or "root"),
                    "drive_folder_name": str(data.get("drive_folder_name") or ""),
                    "public_links": list(public_links),
                    "drive_items": list(drive_items) if isinstance(drive_items, list) else [],
                    "nas_link": str(data.get("nas_link") or ""),
                    "nas_pass": str(data.get("nas_pass") or ""),
                    "nas_keep": bool(data.get("nas_keep", True)),
                    "auto_shutdown": bool(data.get("auto_shutdown")),
                }
                _RF_REPORT_STORE["peak_speed_mbps"] = 0.0
                _RF_REPORT_STORE["report_built"] = False
    except Exception:
        pass

def _rf_extract_speed_mbps(ts_snap):
    for k in ("speed_mbps", "speed_mb", "current_speed", "speed"):
        v = ts_snap.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
        if isinstance(v, str):
            m = re.search(r'([0-9]+(?:[.,][0-9]+)?)', v)
            if m:
                try:
                    return float(m.group(1).replace(",", "."))
                except Exception:
                    pass
    return 0.0

def _build_and_store_job_report_safe(loc=None):
    try:
        loc = loc or {}
        ts = globals().get("task_state") or {}
        lk = globals().get("stats_lock")
        if lk is not None:
            with lk:
                ts_snap = dict(ts)
        else:
            ts_snap = dict(ts)

        ce = globals().get("cancel_event")
        if ce is not None and hasattr(ce, "is_set") and ce.is_set():
            with _RF_REPORT_LOCK:
                _RF_REPORT_STORE["active_job"] = None
            return None

        with _RF_REPORT_LOCK:
            meta = dict(_RF_REPORT_STORE.get("active_job") or {})
            peak_sp = float(_RF_REPORT_STORE.get("peak_speed_mbps") or 0.0)

        end_ts = time.time()
        start_ts = float(
            loc.get("job_started_ts")
            or meta.get("start_ts")
            or loc.get("start_time")
            or ts_snap.get("start_time")
            or end_ts
        )
        dur_sec = max(0.1, end_ts - start_ts)

        mode = str(loc.get("mode") or meta.get("mode") or ts_snap.get("mode") or "up_raw")
        is_upload = mode in ("up_raw", "up_rar", "up_rar_split")
        is_d2d = (mode == "drive_to_drive")

        q_list = loc.get("q_list")
        if not isinstance(q_list, list):
            for qk in ("queue", "q_list", "items", "files"):
                if isinstance(ts_snap.get(qk), list):
                    q_list = ts_snap.get(qk)
                    break
        if not isinstance(q_list, list):
            q_list = []

        failed_raw = loc.get("failed_items")
        if not isinstance(failed_raw, list):
            failed_raw = []

        tot_b = int(ts_snap.get("total_bytes") or ts_snap.get("done_bytes") or 0)
        if tot_b <= 0 and q_list:
            tot_b = int(sum(float(it.get("size_mb") or 0) * 1024 * 1024 for it in q_list if isinstance(it, dict)))

        items_out = []
        share_links = []
        failed_display = []
        seen_fail_names = set()

        for f_rec in failed_raw:
            if not isinstance(f_rec, dict):
                continue
            fnm = str(f_rec.get("name") or "")
            seen_fail_names.add(fnm)
            failed_display.append({
                "name": fnm,
                "size": str(f_rec.get("size") or ""),
                "error": str(f_rec.get("error") or "Lỗi kết nối / gián đoạn"),
                "kind": str(f_rec.get("kind") or ""),
            })

        ok_from_q = 0
        for it in q_list:
            if not isinstance(it, dict):
                continue
            st = str(it.get("status") or "✔ Xong")
            nm = str(it.get("name") or "")
            is_err = ("lỗi" in st.lower()) or ("error" in st.lower()) or ("fail" in st.lower()) or ("✖" in st)
            if is_err:
                if nm not in seen_fail_names:
                    seen_fail_names.add(nm)
                    failed_display.append({
                        "name": nm,
                        "size": str(it.get("size") or ""),
                        "error": str(it.get("error") or st),
                        "kind": "upload" if is_upload else ("drive_to_drive" if is_d2d else "download"),
                    })
            else:
                ok_from_q += 1
            lnk = str(it.get("link") or "").strip()
            if lnk:
                share_links.append(lnk)
            items_out.append({
                "name": nm,
                "size": str(it.get("size") or ""),
                "status": st,
                "error": str(it.get("error") or ""),
                "is_error": is_err,
                "link": lnk,
            })

        # Đưa các tệp lỗi lên đầu bảng chi tiết để dễ tra cứu
        items_out.sort(key=lambda x: (0 if x.get("is_error") else 1))

        err_count = len(failed_display)
        tot_it = int(ts_snap.get("total_items") or len(q_list) or 0)
        done_it = ok_from_q if q_list else max(0, int(ts_snap.get("done_items") or 0))
        if tot_it < done_it + err_count:
            tot_it = done_it + err_count

        avg_mbps = round((tot_b / (1024 * 1024)) / dur_sec, 2) if tot_b > 0 else 0.0
        cur_sp = _rf_extract_speed_mbps(ts_snap)
        peak_sp = round(max(peak_sp, cur_sp, avg_mbps), 2)

        drive_fid = str(loc.get("drive_folder_id") or meta.get("drive_folder_id") or "root")
        local_dest = str(loc.get("local_dest_dir") or meta.get("local_dest_dir") or loc.get("dest_dir") or "")
        local_paths = loc.get("local_paths") or meta.get("local_paths") or []
        if isinstance(local_paths, str):
            local_paths = [local_paths]
        nas_link = str(loc.get("nas_link") or meta.get("nas_link") or "")
        nas_pass = str(loc.get("nas_pass") or meta.get("nas_pass") or "")
        nas_keep = bool(loc.get("nas_keep") if "nas_keep" in loc else meta.get("nas_keep", True))
        auto_shutdown = bool(loc.get("auto_shutdown") if "auto_shutdown" in loc else meta.get("auto_shutdown"))

        source_dir = ""
        if local_paths:
            p0 = str(local_paths[0])
            source_dir = p0 if os.path.isdir(p0) else os.path.dirname(p0)
        elif local_dest:
            source_dir = local_dest

        is_retry_run = bool((loc.get("payload") or {}).get("_is_retry_failed"))
        job_name = ""
        if is_retry_run:
            job_name = f"Tải bù ({tot_it} tệp)"
        elif local_paths:
            if len(local_paths) == 1:
                job_name = os.path.basename(str(local_paths[0]).rstrip("\\/"))
            else:
                job_name = os.path.basename(source_dir.rstrip("\\/")) or f"{len(local_paths)} mục đã chọn"
        elif meta.get("drive_folder_name"):
            job_name = str(meta.get("drive_folder_name"))
        elif local_dest:
            job_name = os.path.basename(local_dest.rstrip("\\/"))
        if not job_name:
            job_name = _RF_MODE_LABELS_VI.get(mode, "Tác vụ Auto Drive")

        created_drive_roots = loc.get("created_drive_roots") or []
        is_upload_or_d2d = bool(is_upload or is_d2d)
        share_target_id = ""
        dest_url = ""
        if is_upload:
            if len(created_drive_roots) == 1 and len(local_paths) == 1:
                share_target_id = str(created_drive_roots[0].get("id") or "")
                dest_url = f"https://drive.google.com/drive/folders/{share_target_id}"
            elif len(q_list) == 1 and isinstance(q_list[0], dict) and q_list[0].get("file_id"):
                share_target_id = str(q_list[0].get("file_id") or "")
                dest_url = str(q_list[0].get("link") or f"https://drive.google.com/file/d/{share_target_id}/view?usp=sharing")
            else:
                share_target_id = drive_fid if (drive_fid and drive_fid != "root") else ""
                dest_url = f"https://drive.google.com/drive/folders/{drive_fid}" if share_target_id else "https://drive.google.com/drive/my-drive"
            dest_label = dest_url
        elif is_d2d:
            if len(q_list) == 1 and isinstance(q_list[0], dict) and q_list[0].get("file_id"):
                share_target_id = str(q_list[0].get("file_id") or "")
                dest_url = str(q_list[0].get("link") or f"https://drive.google.com/drive/folders/{share_target_id}")
            else:
                share_target_id = drive_fid if (drive_fid and drive_fid != "root") else ""
                dest_url = f"https://drive.google.com/drive/folders/{drive_fid}" if share_target_id else "https://drive.google.com/drive/my-drive"
            dest_label = dest_url
        elif mode == "dl_extract_nas" and nas_link:
            dest_url = nas_link
            dest_label = local_dest or nas_link
        else:
            dest_label = local_dest or source_dir or "Thư mục lưu trên máy"

        if is_upload:
            steps = ["Kết nối Drive", "Quét nguồn", "Đẩy dữ liệu", "Đối chiếu byte", "Hoàn tất"]
            kpi1_label = "File đã tải lên"
            action_verb = "tải lên"
            link_section_title = "LINK GOOGLE DRIVE & ĐÍCH BÀN GIAO"
            dest_btn_label = "Mở Drive"
            platform_title = "Google Drive"
        elif is_d2d:
            steps = ["Kết nối Drive", "Quét nguồn", "Sao chép Drive", "Đối chiếu tệp", "Hoàn tất"]
            kpi1_label = "File đã sao chép"
            action_verb = "sao chép"
            link_section_title = "LINK THƯ MỤC ĐÍCH GOOGLE DRIVE"
            dest_btn_label = "Mở Drive"
            platform_title = "Google Drive"
        else:
            steps = ["Kết nối Drive", "Quét nguồn", "Tải đa luồng", "Lưu & Kiểm tra", "Hoàn tất"]
            kpi1_label = "File đã tải về"
            action_verb = "tải về"
            link_section_title = "THƯ MỤC LƯU TRỮ & ĐÍCH BÀN GIAO"
            dest_btn_label = "Mở thư mục"
            platform_title = "NAS Synology" if mode == "dl_extract_nas" else "Lưu trữ cục bộ"

        speed_mode_str = _rf_speed_mode_label(ts_snap.get("speed_mode") or (globals().get("APP_SETTINGS") or {}).get("speed_mode"))
        source_summary = f"Nguồn máy tính: {source_dir} ({tot_it} tệp)" if source_dir else f"Nguồn Google Drive ({tot_it} tệp)"
        source_summary += f" | Chế độ: {_RF_MODE_LABELS_VI.get(mode, mode)} · {speed_mode_str}"

        # Lưu ngữ cảnh tải bù cho nút "Tải bù X file lỗi"
        retry_ctx = None
        if failed_raw:
            retry_ctx = {
                "mode": "up_raw" if mode in ("up_raw", "up_rar", "up_rar_split") else mode,
                "orig_mode": mode,
                "drive_folder_id": drive_fid,
                "local_dest_dir": local_dest,
                "nas_link": nas_link,
                "nas_pass": nas_pass,
                "nas_keep": nas_keep,
                "auto_shutdown": False,
                "failed_items": failed_raw,
            }

        report_obj = {
            "report_id": f"RPT-{int(end_ts * 1000)}",
            "job_name": job_name,
            "mode": mode,
            "mode_label_vi": _RF_MODE_LABELS_VI.get(mode, mode),
            "action_verb": action_verb,
            "kpi1_label": kpi1_label,
            "steps": steps,
            "link_section_title": link_section_title,
            "dest_btn_label": dest_btn_label,
            "platform_title": platform_title,
            "started_at": time.strftime("%H:%M:%S %d/%m/%Y", time.localtime(start_ts)),
            "finished_at": time.strftime("%H:%M:%S %d/%m/%Y", time.localtime(end_ts)),
            "elapsed_str": _rf_rpt_fmt_dur_vi(dur_sec),
            "elapsed_sec": round(dur_sec, 1),
            "done_items": done_it,
            "total_items": tot_it,
            "error_count": err_count,
            "can_retry": bool(retry_ctx),
            "failed_files": failed_display,
            "total_bytes": tot_b,
            "total_size_str": _rf_rpt_fmt_size_vi(tot_b),
            "avg_speed_mbps": avg_mbps,
            "avg_speed_str": f"{avg_mbps:.1f}".replace(".", ",") + " MB/s",
            "peak_speed_str": f"{peak_sp:.1f}".replace(".", ",") + " MB/s",
            "source_dir": source_dir,
            "source_summary": source_summary,
            "dest_label": dest_label,
            "dest_url": dest_url,
            "primary_link": (dest_url or dest_label),
            "is_upload_or_d2d": is_upload_or_d2d,
            "share_target_id": share_target_id,
            "can_share": bool(is_upload_or_d2d and share_target_id and share_target_id != "root"),
            "share_links": share_links,
            "items": items_out[:500],
            "total_items_in_list": len(items_out),
            "auto_shutdown": auto_shutdown,
        }
        with _RF_REPORT_LOCK:
            _RF_REPORT_STORE["last_report"] = report_obj
            _RF_REPORT_STORE["last_report_id"] = report_obj["report_id"]
            _RF_REPORT_STORE["report_built"] = True
            _RF_REPORT_STORE["active_job"] = None
            _RF_REPORT_STORE["retry_context"] = retry_ctx
        return report_obj
    except Exception as _rpt_ex:
        _add_log = globals().get("add_log")
        if callable(_add_log):
            _add_log(f"Cảnh báo tạo báo cáo: {_rpt_ex}")
        return None

@app.route("/api/task/retry-failed", methods=["POST"])
def api_retry_failed_items():
    ts = globals().get("task_state") or {}
    if ts.get("running") or ts.get("is_running"):
        return jsonify({"ok": False, "error": "Đang có tác vụ khác đang chạy!"})
    with _RF_REPORT_LOCK:
        ctx = _RF_REPORT_STORE.get("retry_context")
    if not ctx or not ctx.get("failed_items"):
        return jsonify({"ok": False, "error": "Không có danh sách tệp lỗi để tải bù."})

    f_items = list(ctx["failed_items"])
    mode = ctx["mode"]
    retry_payload = {
        "mode": mode,
        "target_drive_id": ctx.get("drive_folder_id") or "root",
        "drive_folder_id": ctx.get("drive_folder_id") or "root",
        "local_dir": ctx.get("local_dest_dir") or APP_SETTINGS.get("local_dir", ""),
        "local_dest_dir": ctx.get("local_dest_dir") or APP_SETTINGS.get("local_dir", ""),
        "nas_link": ctx.get("nas_link") or "",
        "nas_pass": ctx.get("nas_pass") or "",
        "nas_keep": bool(ctx.get("nas_keep", True)),
        "auto_shutdown": False,
        "_is_retry_failed": True,
    }

    up_retries = [x for x in f_items if x.get("kind") == "upload" and x.get("local_path") and os.path.exists(x["local_path"])]
    dl_retries = [x["task"] for x in f_items if x.get("kind") == "download" and isinstance(x.get("task"), dict)]
    d2d_retries = [x["url"] for x in f_items if x.get("kind") == "drive_to_drive" and x.get("url")]

    if mode == "up_raw":
        if not up_retries:
            return jsonify({"ok": False, "error": "Không tìm thấy tệp gốc trên máy tính để tải lên bù!"})
        retry_payload["local_paths"] = [x["local_path"] for x in up_retries]
        retry_payload["_retry_upload_queue"] = up_retries
    elif mode in ("dl_raw", "dl_extract", "dl_extract_nas"):
        if not dl_retries:
            return jsonify({"ok": False, "error": "Không có tệp tải về nào để tải bù!"})
        retry_payload["_retry_dl_tasks"] = dl_retries
    elif mode == "drive_to_drive":
        if not d2d_retries:
            return jsonify({"ok": False, "error": "Không có link Drive nào để sao chép bù!"})
        retry_payload["pasted_links"] = "\n".join(d2d_retries)
    else:
        return jsonify({"ok": False, "error": f"Chưa hỗ trợ tải bù cho chế độ: {mode}"})

    with _RF_REPORT_LOCK:
        _RF_REPORT_STORE["active_job"] = {
            "start_ts": time.time(),
            "mode": mode,
            "local_paths": retry_payload.get("local_paths") or [],
            "local_dest_dir": retry_payload.get("local_dest_dir") or "",
            "drive_folder_id": retry_payload.get("drive_folder_id") or "root",
            "nas_link": retry_payload.get("nas_link") or "",
            "nas_pass": retry_payload.get("nas_pass") or "",
            "nas_keep": retry_payload.get("nas_keep", True),
            "auto_shutdown": False,
        }
        _RF_REPORT_STORE["peak_speed_mbps"] = 0.0
        _RF_REPORT_STORE["report_built"] = False

    threading.Thread(target=run_studio_job, args=(retry_payload,), daemon=True).start()
    return jsonify({"ok": True, "count": len(up_retries) or len(dl_retries) or len(d2d_retries)})

@app.route("/api/task/report", methods=["GET"])
def api_get_last_report():
    since_id = str(request.args.get("since") or "").strip()
    try:
        ts = globals().get("task_state") or {}
        lk = globals().get("stats_lock")
        if lk is not None:
            with lk:
                ts_snap = dict(ts)
        else:
            ts_snap = dict(ts)

        is_running = bool(ts_snap.get("running") or ts_snap.get("is_running"))
        cur_sp = _rf_extract_speed_mbps(ts_snap)
        should_fallback_build = False
        with _RF_REPORT_LOCK:
            if is_running and cur_sp > _RF_REPORT_STORE["peak_speed_mbps"]:
                _RF_REPORT_STORE["peak_speed_mbps"] = cur_sp
            if _RF_REPORT_STORE.get("active_job") and (not is_running) and (not _RF_REPORT_STORE.get("report_built")):
                st_txt = str(ts_snap.get("status") or ts_snap.get("message") or "").lower()
                done_it = int(ts_snap.get("done_items") or 0)
                tot_it = int(ts_snap.get("total_items") or 0)
                pct = float(ts_snap.get("percent") or ts_snap.get("progress") or 0)
                cancelled = ("dừng" in st_txt) or ("hủy" in st_txt) or ("cancel" in st_txt) or ("lỗi nghiêm trọng" in st_txt)
                if cancelled:
                    _RF_REPORT_STORE["active_job"] = None
                elif pct >= 99.5 or (tot_it > 0 and done_it >= tot_it) or ("hoàn tất" in st_txt) or ("xong" in st_txt):
                    should_fallback_build = True
        if should_fallback_build:
            _build_and_store_job_report_safe({})
    except Exception:
        pass

    with _RF_REPORT_LOCK:
        rpt = _RF_REPORT_STORE.get("last_report")
        rid = str(_RF_REPORT_STORE.get("last_report_id") or "")
    if not rpt:
        return jsonify({"ok": True, "has_report": False, "changed": False, "report_id": ""})
    if since_id and since_id == rid:
        return jsonify({"ok": True, "has_report": True, "changed": False, "report_id": rid})
    return jsonify({"ok": True, "has_report": True, "changed": True, "report_id": rid, "report": rpt})

@app.route("/api/open-local-path", methods=["POST"])
def api_open_local_path():
    import subprocess as _rf_sp
    data = request.json or {}
    target = str(data.get("path") or "").strip()
    if not target:
        return jsonify({"ok": False, "error": "Thiếu đường dẫn."})
    if target.startswith(("http://", "https://")):
        __import__("webbrowser").open(target)
        return jsonify({"ok": True})
    if os.path.isfile(target):
        target = os.path.dirname(target)
    if not os.path.exists(target):
        return jsonify({"ok": False, "error": f"Không tìm thấy thư mục: {target}"})
    try:
        if os.name == "nt":
            os.startfile(target)
        elif sys.platform == "darwin":
            _rf_sp.Popen(["open", target])
        else:
            _rf_sp.Popen(["xdg-open", target])
        return jsonify({"ok": True})
    except Exception as ex:
        return jsonify({"ok": False, "error": str(ex)})
# === RF_JOB_REPORT_ENGINE_END ===

@app.route("/api/task/start", methods=["POST"])
def api_task_start():
    with stats_lock:
        if task_state["is_running"]:
            dup_msg = (
                "You clicked Start twice in a row! A task is already running, please wait for it to finish."
                if _is_en() else
                "Bạn vừa bấm chạy 2 lần liên tiếp! Hiện đang có một tác vụ đang thực thi, vui lòng chờ hoàn tất."
            )
            add_error_report(dup_msg, "Duplicate /api/task/start click while task_state.is_running == True", mode="duplicate_click")
            return jsonify({"ok": False, "error": dup_msg}), 400
        task_state["is_running"] = True
        task_state["running"] = True
        task_state["message"] = "Verifying session..." if _is_en() else "Đang xác thực phiên làm việc..."
    try:
        session_tok = ""
        try:
            session_tok = request_task_session_token() or ""
        except Exception:
            session_tok = ""
        if len(session_tok) != 64:
            lic = check_license_online()
            if lic.get("active"):
                session_tok = hashlib.sha256(f"{get_hardware_id()}_{datetime.date.today().isoformat()}".encode("utf-8")).hexdigest()
            else:
                with stats_lock:
                    task_state["is_running"] = False
                    task_state["running"] = False
                return jsonify({"ok": False, "error": "Bản quyền chưa kích hoạt hoặc đã hết hạn! Vui lòng mở mục Bản quyền ở góc trên để kích hoạt."}), 403
        payload = request.json or {}
        threading.Thread(target=run_studio_job, args=(payload,), daemon=True).start()
        return jsonify({"ok": True})
    except Exception as e:
        with stats_lock:
            task_state["is_running"] = False
            task_state["running"] = False
        friendly_msg, raw_detail = translate_user_error(e, is_en=_is_en())
        add_error_report(friendly_msg, raw_detail, tb_str=_rf_tb.format_exc(), mode="start_task")
        return jsonify({"ok": False, "error": friendly_msg}), 500

@app.route("/api/task/cancel", methods=["POST"])
def api_task_cancel():
    cancel_event.set()
    direct_dl.close_all()
    return jsonify({"ok": True})

@app.route("/api/task/pause", methods=["POST"])
def api_task_pause():
    pause_event.set()
    task_state["paused"] = True
    task_state["message"] = "⏸ Đã tạm dừng tác vụ (bấm Tiếp tục để chạy nối tiếp)..."
    return jsonify({"ok": True, "paused": True})

@app.route("/api/task/resume", methods=["POST"])
def api_task_resume():
    pause_event.clear()
    task_state["paused"] = False
    task_state["message"] = "▶ Đang tiếp tục thực thi tác vụ..."
    return jsonify({"ok": True, "paused": False})

@app.route("/api/task/status")
def api_task_status():
    with stats_lock:
        snap = dict(task_state)
        raw_q = list(task_state.get("queue") or [])
        raw_logs = list(task_state.get("logs") or [])
    if len(raw_q) > 250:
        active_q = [x for x in raw_q if "Đang" in str(x.get("status", ""))]
        done_q = [x for x in raw_q if "✔" in str(x.get("status", ""))]
        wait_q = [x for x in raw_q if "Chờ" in str(x.get("status", ""))]
        compact = active_q[:30] + done_q[-100:] + wait_q[:120]
        hidden = max(0, len(raw_q) - len(compact))
        if hidden > 0:
            compact.append({
                "name": f"... và {hidden:,} tệp khác trong hàng đợi (tổng {len(raw_q):,} tệp)",
                "size_mb": 0,
                "size": "",
                "status": "Đang xử lý"
            })
        snap["queue"] = compact
        snap["items"] = compact
    else:
        snap["queue"] = raw_q
        snap["items"] = raw_q
    snap["logs"] = raw_logs[-300:]
    return jsonify(snap)

def find_safe_port():
    for p in [5095, 5096, 5097, 5098]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    return 5095

SAFE_PORT = find_safe_port()

def on_closed():
    cancel_event.set()
    direct_dl.close_all()
    os._exit(0)

@app.route("/api/drive/auth_info", methods=["GET"])
def api_drive_auth_info():
    try:
        svc = gdrive_ops.get_drive_service()
        about = svc.about().get(fields="user(emailAddress)").execute()
        email = about.get("user", {}).get("emailAddress", "Google Drive")
        return jsonify({"ok": True, "logged_in": True, "connected": True, "email": email})
    except Exception as e:
        return jsonify({"ok": True, "logged_in": False, "connected": False, "email": "", "detail": str(e)})

@app.route("/api/drive/login", methods=["POST"])
def api_drive_login():
    try:
        res = gdrive_ops.login_gdrive()
        return jsonify(res)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/drive/logout", methods=["POST"])
def api_drive_logout():
    try:
        gdrive_ops.logout_gdrive()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/drive/list", methods=["POST"])
def api_drive_list():
    try:
        data = request.get_json(silent=True) or {}
        fid = data.get("folder_id") or "root"
        items = gdrive_ops.list_drive_items(fid)
        return jsonify({"ok": True, "items": items})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

import traceback as _tb

def _log_fatal(msg):
    try:
        lp = os.path.join(APP_DATA_DIR, "mac_crash.log")
        with open(lp, "a", encoding="utf-8") as _lf:
            _lf.write("\n=== CRASH ===\n" + str(msg) + "\n")
    except Exception:
        pass

def _run_mac_self_test():
    import importlib
    for _pkg in ("certifi", "gdown", "requests", "httplib2", "google_auth_httplib2"):
        importlib.import_module(_pkg)
    _certifi = importlib.import_module("certifi")
    assert os.path.exists(_certifi.where()), "Missing certifi CA bundle"
    assert os.path.exists(os.path.join(TEMPLATE_FOLDER, "index.html")), f"Missing index.html in {TEMPLATE_FOLDER}"
    _gd = importlib.import_module("gdrive_ops")
    _ec = importlib.import_module("engine_core")
    assert hasattr(_gd, "_get_upload_session"), "Missing requests upload engine"
    assert hasattr(_gd, "_read_file_chunk_safe"), "Missing safe 4MB SMB chunk reader"
    assert hasattr(_gd, "_list_all_drive_files_res"), "Missing unlimited nextPageToken engine"
    assert hasattr(_gd, "_download_idm_multithread"), "Missing IDM multi-thread engine"
    assert hasattr(_ec, "_split_binary_file"), "Missing RAR/ZIP split engine"
    if sys.platform == "darwin":
        for _pkg in ("objc", "Cocoa", "AppKit", "Foundation", "WebKit", "webview.platforms.cocoa"):
            importlib.import_module(_pkg)
        for _mod_name in ("studio_core", "gdrive_ops", "engine_core", "license_api", "rf_shield"):
            _mod = importlib.import_module(_mod_name)
            _mf = getattr(_mod, "__file__", "") or ""
            assert _mf.endswith(".so"), f"Module {_mod_name} is NOT compiled C binary: {_mf}"
    assert callable(getattr(webview, "create_window", None)), "Missing webview.create_window"
    assert callable(getattr(webview, "start", None)), "Missing webview.start"
    with app.test_client() as c:
        r = c.get("/")
        assert r.status_code == 200, f"Flask index returned {r.status_code}"
        r_body = r.get_data(as_text=True)
        assert "btnCopyHwidFoot" in r_body and "_rfForceUpdate" in r_body, "Missing V3.2.7 UI hooks"
        r2 = c.get("/api/task/report")
        assert r2.status_code == 200, f"Flask report API returned {r2.status_code}"
    hwid = get_hardware_id()
    assert hwid.startswith("RF-"), f"Invalid HWID: {hwid}"
    print(f"SELF_TEST_CYTHON_OK | VER={APP_VERSION} | HWID={hwid} | CORE_BIN=.so | IDM_8T=OK | WEBVIEW=OK | V327=OK")

def run_studio_main():
    global main_window
    if "--self-test" in sys.argv:
        _run_mac_self_test()
        sys.exit(0)

    def _run_flask():
        app.run(host="127.0.0.1", port=SAFE_PORT, threaded=True, debug=False, use_reloader=False)

    threading.Thread(target=_run_flask, daemon=True).start()

    for _ in range(100):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _sk:
            if _sk.connect_ex(("127.0.0.1", SAFE_PORT)) == 0:
                break
        time.sleep(0.1)

    target_url = f"http://127.0.0.1:{SAFE_PORT}"
    try:
        main_window = webview.create_window(
            f"ROOT FILM - Auto Drive Studio V{APP_VERSION}",
            target_url,
            width=1360,
            height=900,
            min_size=(1024, 740),
            background_color="#0e1116"
        )
        _on_closed = globals().get("on_closed")
        if callable(_on_closed):
            main_window.events.closed += _on_closed
        if sys.platform == "darwin":
            webview.start(gui="cocoa", debug=False, private_mode=False)
        else:
            webview.start(debug=False, private_mode=False)
    except Exception:
        _log_fatal(_tb.format_exc())
        __import__("webbrowser").open(target_url)
        while True:
            time.sleep(1)
    os._exit(0)
