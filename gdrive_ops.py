import os
import re
import sys
import json
import html
import inspect
import threading
import urllib.parse
import requests
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup
import gdown
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
import rf_shield

SCOPES = ["https://www.googleapis.com/auth/drive"]

def get_fixed_token_path():
    if sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "ROOT_FILM_Auto_Drive_Studio")
    else:
        base = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ROOT_FILM_Auto_Drive_Studio")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "token.json")

def sanitize_filename(name):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "")).strip().rstrip(".")
    return s or "unnamed"

def extract_drive_info(url):
    u = str(url or "").strip()
    rk_m = re.search(r'[?&]resourcekey=([a-zA-Z0-9_-]+)', u, re.IGNORECASE)
    rk = rk_m.group(1) if rk_m else None
    m_folder = re.search(r'/folders/([a-zA-Z0-9_-]{15,})', u)
    if m_folder:
        return "folder", m_folder.group(1), rk
    m_file = re.search(r'/file/d/([a-zA-Z0-9_-]{15,})', u)
    if m_file:
        return "file", m_file.group(1), rk
    m_id = re.search(r'[?&]id=([a-zA-Z0-9_-]{15,})', u)
    if m_id:
        return "file", m_id.group(1), rk
    if re.fullmatch(r'[a-zA-Z0-9_-]{20,}', u):
        return "file", u, rk
    return None, None, None

def get_drive_credentials():
    tpath = get_fixed_token_path()
    creds = None
    if os.path.exists(tpath):
        creds = Credentials.from_authorized_user_file(tpath, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open(tpath, "w", encoding="utf-8") as f:
                f.write(creds.to_json())
        else:
            raise RuntimeError("Chưa đăng nhập Google Drive!")
    return creds

# === RF_REQUESTS_UPLOAD_ENGINE_START ===
_TOKEN_LOCK = threading.Lock()
_UP_SESSION = None

def _get_ca_bundle():
    try:
        import certifi as _certifi
        p = _certifi.where()
        if p and os.path.exists(p):
            return p
    except Exception:
        pass
    return True

# === RF_FAST_TCP_ADAPTER_START ===
try:
    import http.client as _rf_hc
    _rf_hc.HTTPConnection.blocksize = 1024 * 1024
    _rf_hc.HTTPSConnection.blocksize = 1024 * 1024
except Exception:
    pass

_RF_SOCK_OPTS_CACHE = None

def _get_fast_socket_options():
    global _RF_SOCK_OPTS_CACHE
    if _RF_SOCK_OPTS_CACHE is not None:
        return _RF_SOCK_OPTS_CACHE
    import socket as _rf_sock
    import urllib3 as _rf_u3
    opts = list(getattr(_rf_u3.connection.HTTPConnection, "default_socket_options", []))
    if not any(len(o) >= 2 and o[0] == _rf_sock.IPPROTO_TCP and o[1] == _rf_sock.TCP_NODELAY for o in opts):
        opts.append((_rf_sock.IPPROTO_TCP, _rf_sock.TCP_NODELAY, 1))
    for sz in (4 * 1024 * 1024, 2 * 1024 * 1024, 1024 * 1024, 512 * 1024):
        try:
            with _rf_sock.socket(_rf_sock.AF_INET, _rf_sock.SOCK_STREAM) as _ts:
                _ts.setsockopt(_rf_sock.SOL_SOCKET, _rf_sock.SO_SNDBUF, sz)
                _ts.setsockopt(_rf_sock.SOL_SOCKET, _rf_sock.SO_RCVBUF, sz)
            opts.append((_rf_sock.SOL_SOCKET, _rf_sock.SO_SNDBUF, sz))
            opts.append((_rf_sock.SOL_SOCKET, _rf_sock.SO_RCVBUF, sz))
            break
        except Exception:
            continue
    _RF_SOCK_OPTS_CACHE = opts
    return opts

def _make_fast_http_adapter(pool_connections=16, pool_maxsize=16):
    from requests.adapters import HTTPAdapter as _BaseHTTPAdapter
    sock_opts = _get_fast_socket_options()
    class _FastTCPAdapter(_BaseHTTPAdapter):
        def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
            if sock_opts:
                pool_kwargs["socket_options"] = sock_opts
            return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
    return _FastTCPAdapter(pool_connections=pool_connections, pool_maxsize=pool_maxsize)
# === RF_FAST_TCP_ADAPTER_END ===

# === RF_UPLOAD_PACER_START ===
import os
import time
import threading

_CREATE_RATE_LOCK = threading.Lock()
_NEXT_CREATE_TS = 0.0

def _acquire_create_slot(max_rps=2.2, cancel_evt=None):
    """Giữ nhịp khởi tạo tệp mới dưới ngưỡng rate-limit của Google Drive API."""
    global _NEXT_CREATE_TS
    rps = max(0.5, min(3.0, float(max_rps or 2.2)))
    interval = 1.0 / rps
    while True:
        if cancel_evt and cancel_evt.is_set():
            raise InterruptedError("Đã hủy upload")
        with _CREATE_RATE_LOCK:
            now = time.monotonic()
            if now >= _NEXT_CREATE_TS:
                _NEXT_CREATE_TS = now + interval
                return
            wait_s = _NEXT_CREATE_TS - now
        time.sleep(min(0.25, wait_s))
# === RF_UPLOAD_PACER_END ===

_UP_SESSION_TLS = threading.local()

def _get_upload_session(reset=False):
    s = getattr(_UP_SESSION_TLS, "session", None)
    if reset and s is not None:
        try:
            s.close()
        except Exception:
            pass
        s = None
        _UP_SESSION_TLS.session = None
    if s is None:
        s = requests.Session()
        adapter = _make_fast_http_adapter(pool_connections=4, pool_maxsize=4)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _UP_SESSION_TLS.session = s
    return s

def _read_file_chunk_safe(local_path, offset, total_len, slice_bytes=4 * 1024 * 1024):
    """Đọc tệp an toàn theo mảnh 4MB chống lỗi OSError [Errno 22] trên ổ mạng SMB/NAS (Z:\\)."""
    last_ex = None
    for _att in range(1, 5):
        try:
            buf = bytearray()
            rem = int(total_len)
            with open(local_path, "rb") as _fh:
                _fh.seek(offset)
                while rem > 0:
                    part = _fh.read(min(slice_bytes, rem))
                    if not part:
                        break
                    buf.extend(part)
                    rem -= len(part)
            return bytes(buf)
        except OSError as _oe:
            last_ex = _oe
            if _att >= 4:
                raise
            time.sleep(0.4 * _att)
    raise last_ex

def _get_fresh_access_token(force_refresh=False):
    with _TOKEN_LOCK:
        creds = get_drive_credentials()
        if force_refresh or not getattr(creds, "token", None) or getattr(creds, "expired", False) or not getattr(creds, "valid", True):
            from google.auth.transport.requests import Request as _GAuthReq
            creds.refresh(_GAuthReq())
            try:
                tok_file = globals().get("TOKEN_FILE") or globals().get("GDRIVE_TOKEN_FILE")
                if tok_file:
                    with open(tok_file, "w", encoding="utf-8") as _tf:
                        _tf.write(creds.to_json())
            except Exception:
                pass
        return creds.token
# === RF_REQUESTS_UPLOAD_ENGINE_END ===

_CACHED_DISCOVERY_DOC = None
_DISCOVERY_LOCK = threading.Lock()

def _is_fatal_drive_error(ex):
    s = str(ex or "").lower()
    fatal_markers = (
        "storagequotaexceeded",
        "quota has been exceeded",
        "invalid_grant",
        "token has been expired",
        "no space left on device",
        "insufficientfilepermissions",
        "cannotcopyfile",
        "file not found",
        "httperror 404",
        "httperror 401",
    )
    if any(k in s for k in fatal_markers):
        return True
    if "httperror 403" in s and not any(r in s for r in ("ratelimitexceeded", "userratelimitexceeded", "backenderror")):
        return True
    return False

def _sleep_backoff_exp(attempt, cancel_evt=None, cap_sec=120):
    import time as _t
    wait_sec = min(cap_sec, 2 ** min(attempt, 7))
    end_ts = _t.time() + wait_sec
    while _t.time() < end_ts:
        if cancel_evt and cancel_evt.is_set():
            raise InterruptedError("Đã hủy tác vụ.")
        _t.sleep(min(0.5, max(0.05, end_ts - _t.time())))
    return wait_sec

def _build_authed_http(creds, timeout=120):
    try:
        import httplib2
        import google_auth_httplib2
        return google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=timeout))
    except Exception:
        return None

# === RF_PAGINATION_HELPER_START ===
def _list_all_drive_files_res(svc, **list_kwargs):
    """Tự động lật trang bằng nextPageToken để lấy không giới hạn số lượng tệp/thư mục."""
    all_files = []
    page_token = None
    kw = dict(list_kwargs)
    kw["pageSize"] = 1000
    f_str = str(kw.get("fields") or "files(id, name, mimeType, size)")
    if "nextPageToken" not in f_str:
        kw["fields"] = f"nextPageToken, {f_str}"
    kw.setdefault("supportsAllDrives", True)
    kw.setdefault("includeItemsFromAllDrives", True)

    while True:
        if page_token:
            kw["pageToken"] = page_token
        else:
            kw.pop("pageToken", None)
        res = None
        last_ex = None
        for att in range(1, 10):
            try:
                res = svc.files().list(**kw).execute()
                break
            except Exception as ex:
                if _is_fatal_drive_error(ex):
                    raise
                last_ex = ex
                if att >= 9:
                    raise
                _sleep_backoff_exp(att, cap_sec=30)
        if res is None and last_ex is not None:
            raise last_ex
        batch = res.get("files") or []
        all_files.extend(batch)
        page_token = res.get("nextPageToken")
        if not page_token:
            break
    return {"files": all_files}
# === RF_PAGINATION_HELPER_END ===

def get_drive_service(*args, **kwargs):
    global _CACHED_DISCOVERY_DOC
    creds = get_drive_credentials()
    authed_http = _build_authed_http(creds, timeout=120)

    try:
        if authed_http is not None:
            return build("drive", "v3", http=authed_http, cache_discovery=False, static_discovery=True)
        return build("drive", "v3", credentials=creds, cache_discovery=False, static_discovery=True)
    except Exception:
        pass

    with _DISCOVERY_LOCK:
        if _CACHED_DISCOVERY_DOC is None:
            last_ex = None
            for att in range(1, 10):
                try:
                    r = requests.get("https://www.googleapis.com/discovery/v1/apis/drive/v3/rest", timeout=30)
                    r.raise_for_status()
                    _CACHED_DISCOVERY_DOC = r.text
                    break
                except Exception as ex:
                    last_ex = ex
                    _sleep_backoff_exp(att, cap_sec=30)
            if _CACHED_DISCOVERY_DOC is None and last_ex is not None:
                raise last_ex

    from googleapiclient.discovery import build_from_document
    if authed_http is not None:
        return build_from_document(_CACHED_DISCOVERY_DOC, http=authed_http)
    return build_from_document(_CACHED_DISCOVERY_DOC, credentials=creds)

def login_gdrive(*args, **kwargs):
    tpath = get_fixed_token_path()
    cfg = rf_shield.get_embedded_client_secret_dict()
    if not cfg:
        raise RuntimeError("Không tìm thấy cấu hình OAuth trong rf_shield!")
    flow = InstalledAppFlow.from_client_config(cfg, SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent")
    with open(tpath, "w", encoding="utf-8") as f:
        f.write(creds.to_json())
    svc = build("drive", "v3", credentials=creds, static_discovery=False)
    about = svc.about().get(fields="user(emailAddress)").execute()
    email = about.get("user", {}).get("emailAddress", "Google Drive")
    return {"ok": True, "logged_in": True, "connected": True, "email": email}

def logout_gdrive(*args, **kwargs):
    tpath = get_fixed_token_path()
    if os.path.exists(tpath):
        os.remove(tpath)
    return True

def _fmt_size(sz):
    try:
        b = int(sz)
        for u in ["B", "KB", "MB", "GB", "TB"]:
            if b < 1024:
                return f"{b:.1f} {u}" if u != "B" else f"{b} B"
            b /= 1024.0
    except Exception:
        pass
    return ""

def list_drive_items(folder_id="root"):
    svc = get_drive_service()
    q = f"'{folder_id}' in parents and trashed = false"
    res = _list_all_drive_files_res(svc, 
        q=q, pageSize=1000,
        fields="files(id, name, mimeType, size, modifiedTime, createdTime)",
        orderBy="folder,name",
        supportsAllDrives=True, includeItemsFromAllDrives=True
    )
    items = []
    for f in res.get("files", []):
        raw_sz = f.get("size", "")
        try:
            sz_num = int(raw_sz) if raw_sz not in ("", None) else 0
        except Exception:
            sz_num = 0
        items.append({
            "id": f.get("id"),
            "name": f.get("name"),
            "mimeType": f.get("mimeType"),
            "size": raw_sz,
            "size_num": sz_num,
            "size_str": _fmt_size(raw_sz),
            "modifiedTime": f.get("modifiedTime", ""),
            "createdTime": f.get("createdTime", "") or f.get("modifiedTime", "")
        })
    return items

class DriveApiManager:
    def __init__(self, *args, **kwargs):
        self._service = None
        self.creds = None

    @property
    def service(self):
        if self._service is None:
            self._service = get_drive_service()
        return self._service

    @service.setter
    def service(self, val):
        self._service = val

    def is_connected(self):
        try:
            _ = self.service
            return True
        except Exception:
            return False

    def set_public_anyone(self, file_id):
        fid = str(file_id or "").strip()
        if not fid or fid == "root":
            raise RuntimeError("Không thể chia sẻ công khai thư mục gốc My Drive! Hãy chọn hoặc tải lên vào 1 thư mục cụ thể.")
        if not self.is_connected():
            raise RuntimeError("Chưa kết nối Google Drive API!")
        svc = get_drive_service()
        self.service = svc
        try:
            svc.permissions().create(
                fileId=fid,
                body={"type": "anyone", "role": "reader"},
                supportsAllDrives=True
            ).execute()
        except Exception as _pe:
            _s = str(_pe).lower()
            if not any(k in _s for k in ("already", "duplicate", "409")):
                try:
                    _perms = svc.permissions().list(fileId=fid, fields="permissions(type,role)", supportsAllDrives=True).execute().get("permissions") or []
                    if not any(p.get("type") == "anyone" for p in _perms):
                        raise
                except Exception:
                    raise RuntimeError(f"Không thể bật quyền chia sẻ công khai: {_pe}")
        meta = svc.files().get(
            fileId=fid, fields="id, name, mimeType, webViewLink", supportsAllDrives=True
        ).execute()
        is_folder = (meta.get("mimeType") == "application/vnd.google-apps.folder")
        default_url = f"https://drive.google.com/drive/folders/{fid}?usp=sharing" if is_folder else f"https://drive.google.com/file/d/{fid}/view?usp=sharing"
        return meta.get("webViewLink") or default_url

    def get_storage_quota(self):
        try:
            svc = get_drive_service()
            about = svc.about().get(fields="storageQuota").execute()
            q = about.get("storageQuota") or {}
            limit = int(q.get("limit") or 0)
            usage = int(q.get("usage") or 0)
            free = max(0, limit - usage) if limit > 0 else -1
            return {"limit": limit, "usage": usage, "free": free}
        except Exception:
            return {"limit": 0, "usage": 0, "free": -1}

    def create_folder(self, name, parent_id="root", cancel_evt=None, log_cb=None, err_cb=None):
        max_retries = 100
        last_err = None
        ca_bundle = _get_ca_bundle()
        url = "https://www.googleapis.com/drive/v3/files"
        params = {"fields": "id, name, webViewLink", "supportsAllDrives": "true"}
        meta = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id or "root"]
        }
        for attempt in range(1, max_retries + 1):
            if cancel_evt and cancel_evt.is_set():
                raise InterruptedError("Đã hủy tạo thư mục")
            try:
                token = _get_fresh_access_token(force_refresh=(attempt > 1))
                r = _get_upload_session().post(
                    url,
                    params=params,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json; charset=UTF-8",
                        "User-Agent": "RootFilmAutoDriveStudio/3.2.7"
                    },
                    json=meta,
                    timeout=(30, 60),
                    verify=ca_bundle
                )
                if r.status_code in (200, 201):
                    return r.json()
                if r.status_code == 401 and attempt < max_retries:
                    _get_fresh_access_token(force_refresh=True)
                    continue
                err_obj = RuntimeError(f"HttpError {r.status_code}: {(r.text or '')[:300]}")
                if _is_fatal_drive_error(err_obj):
                    raise err_obj
                raise err_obj
            except InterruptedError:
                raise
            except Exception as ex:
                if _is_fatal_drive_error(ex):
                    raise
                last_err = ex
                short_err = f"{type(ex).__name__}: {str(ex).splitlines()[0][:120]}"
                if attempt == 1 and err_cb:
                    try:
                        err_cb(short_err)
                    except Exception:
                        pass
                if attempt >= max_retries:
                    raise
                wait_sec = min(120, 2 ** min(attempt, 7))
                if log_cb:
                    log_cb(f"⚠ Gián đoạn khi tạo thư mục '{name}' [{short_err}] → tự thử lại sau {wait_sec}s (lần {attempt}/{max_retries})...")
                _sleep_backoff_exp(attempt, cancel_evt=cancel_evt, cap_sec=120)
        raise last_err

    def upload_file_resumable(self, local_path, parent_id, progress_cb=None, cancel_evt=None, log_cb=None, err_cb=None, chunk_mb=16, thread_cb=None, max_chunk_mb=64, rate_limit_rps=2.2):
        import json as _json
        import mimetypes as _mt
        fname = os.path.basename(local_path)
        fsize = os.path.getsize(local_path)
        mime = (_mt.guess_type(local_path)[0] or "application/octet-stream")
        ca_bundle = _get_ca_bundle()
        max_retries = 12

        ceiling_mb = max(4, min(64, int(max_chunk_mb or 64)))
        cur_chunk_mb = max(4, min(ceiling_mb, int(chunk_mb or 16)))
        reported_bytes = 0
        upload_uri = None
        offset = 0
        last_err = None

        if thread_cb:
            thread_cb(1)
        try:
            # 1) Tệp rỗng 0 byte
            if fsize == 0:
                for attempt in range(1, max_retries + 1):
                    if cancel_evt and cancel_evt.is_set():
                        raise InterruptedError("Đã hủy upload")
                    try:
                        sess = _get_upload_session(reset=(attempt > 1))
                        _acquire_create_slot(rate_limit_rps, cancel_evt=cancel_evt)
                        token = _get_fresh_access_token(force_refresh=(attempt > 1))
                        r = sess.post(
                            "https://www.googleapis.com/drive/v3/files",
                            params={"fields": "id, name, webViewLink", "supportsAllDrives": "true"},
                            headers={
                                "Authorization": f"Bearer {token}",
                                "Content-Type": "application/json; charset=UTF-8",
                                "User-Agent": "RootFilmAutoDriveStudio/3.2.7"
                            },
                            json={"name": fname, "parents": [parent_id or "root"]},
                            timeout=(30, 60),
                            verify=ca_bundle
                        )
                        if r.status_code in (200, 201):
                            return r.json()
                        if r.status_code == 401 and attempt < max_retries:
                            _get_fresh_access_token(force_refresh=True)
                            continue
                        raise RuntimeError(f"HttpError {r.status_code}: {(r.text or '')[:300]}")
                    except InterruptedError:
                        raise
                    except Exception as ex:
                        _get_upload_session(reset=True)
                        if _is_fatal_drive_error(ex):
                            raise
                        last_err = ex
                        if attempt >= max_retries:
                            raise
                        _sleep_backoff_exp(attempt, cancel_evt=cancel_evt, cap_sec=30)
                raise last_err

            # 2) Multipart Upload cho tệp nhỏ <= 5 MB
            if fsize <= 5 * 1024 * 1024:
                meta_bytes = _json.dumps(
                    {"name": fname, "parents": [parent_id or "root"]},
                    ensure_ascii=False
                ).encode("utf-8")
                file_bytes = _read_file_chunk_safe(local_path, 0, fsize)
                boundary = f"rf_mp_{int(time.time() * 1000)}_{threading.get_ident()}"
                mp_body = (
                    f"--{boundary}\r\n"
                    f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
                ).encode("utf-8") + meta_bytes + (
                    f"\r\n--{boundary}\r\n"
                    f"Content-Type: {mime}\r\n\r\n"
                ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

                for attempt in range(1, max_retries + 1):
                    if cancel_evt and cancel_evt.is_set():
                        raise InterruptedError("Đã hủy upload")
                    try:
                        sess = _get_upload_session(reset=(attempt > 1))
                        _acquire_create_slot(rate_limit_rps, cancel_evt=cancel_evt)
                        token = _get_fresh_access_token(force_refresh=(attempt > 1))
                        r = sess.post(
                            "https://www.googleapis.com/upload/drive/v3/files",
                            params={"uploadType": "multipart", "supportsAllDrives": "true", "fields": "id, name, webViewLink"},
                            headers={
                                "Authorization": f"Bearer {token}",
                                "Content-Type": f"multipart/related; boundary={boundary}",
                                "Content-Length": str(len(mp_body)),
                                "User-Agent": "RootFilmAutoDriveStudio/3.2.7"
                            },
                            data=mp_body,
                            timeout=(30, 120),
                            verify=ca_bundle
                        )
                        if r.status_code in (200, 201):
                            if progress_cb and fsize != reported_bytes:
                                progress_cb(fsize - reported_bytes, fsize, fsize)
                                reported_bytes = fsize
                            return r.json()
                        if r.status_code == 401 and attempt < max_retries:
                            _get_fresh_access_token(force_refresh=True)
                            continue
                        raise RuntimeError(f"HttpError {r.status_code} (multipart): {(r.text or '')[:300]}")
                    except InterruptedError:
                        raise
                    except Exception as ex:
                        _get_upload_session(reset=True)
                        if _is_fatal_drive_error(ex):
                            raise
                        last_err = ex
                        short_err = f"{type(ex).__name__}: {str(ex).splitlines()[0][:120]}"
                        if attempt >= max_retries:
                            if err_cb:
                                try: err_cb(short_err)
                                except Exception: pass
                            raise RuntimeError(f"Tải lên '{fname}' thất bại sau {max_retries} lần thử lại: {short_err}")
                        wait_sec = min(30, 2 ** min(attempt, 5))
                        if log_cb and attempt in (1, 3, 6):
                            log_cb(f"⚠ Tự nối lại ({fname}) [{short_err}] → thử lại sau {wait_sec}s...")
                        _sleep_backoff_exp(attempt, cancel_evt=cancel_evt, cap_sec=30)
                raise last_err

            # 3) Resumable Upload với Dynamic Auto-Chunk (4 -> 64 MB) & đọc tệp an toàn
            for attempt in range(1, max_retries + 1):
                if cancel_evt and cancel_evt.is_set():
                    raise InterruptedError("Đã hủy upload")
                try:
                    sess = _get_upload_session(reset=(attempt > 1))
                    token = _get_fresh_access_token(force_refresh=(attempt > 1))

                    if upload_uri is not None and attempt > 1:
                        probe = sess.put(
                            upload_uri,
                            headers={
                                "Authorization": f"Bearer {token}",
                                "Content-Length": "0",
                                "Content-Range": f"bytes */{fsize}",
                                "User-Agent": "RootFilmAutoDriveStudio/3.2.7"
                            },
                            data=b"",
                            timeout=(30, 60),
                            verify=ca_bundle
                        )
                        if probe.status_code in (200, 201):
                            if progress_cb and fsize != reported_bytes:
                                progress_cb(fsize - reported_bytes, fsize, fsize)
                                reported_bytes = fsize
                            return probe.json()
                        elif probe.status_code == 308:
                            rng = probe.headers.get("Range") or probe.headers.get("range") or ""
                            offset = int(rng.split("-")[-1]) + 1 if (rng and "-" in rng) else 0
                            if progress_cb and offset != reported_bytes:
                                progress_cb(offset - reported_bytes, offset, fsize)
                                reported_bytes = offset
                        elif probe.status_code in (404, 410):
                            upload_uri = None
                            offset = 0
                            if progress_cb and reported_bytes > 0:
                                progress_cb(-reported_bytes, 0, fsize)
                                reported_bytes = 0
                        elif probe.status_code == 401:
                            token = _get_fresh_access_token(force_refresh=True)
                            upload_uri = None
                            offset = 0

                    if upload_uri is None:
                        _acquire_create_slot(rate_limit_rps, cancel_evt=cancel_evt)
                        init_r = sess.post(
                            "https://www.googleapis.com/upload/drive/v3/files",
                            params={"uploadType": "resumable", "supportsAllDrives": "true", "fields": "id, name, webViewLink"},
                            headers={
                                "Authorization": f"Bearer {token}",
                                "Content-Type": "application/json; charset=UTF-8",
                                "X-Upload-Content-Type": mime,
                                "X-Upload-Content-Length": str(fsize),
                                "User-Agent": "RootFilmAutoDriveStudio/3.2.7"
                            },
                            json={"name": fname, "parents": [parent_id or "root"]},
                            timeout=(30, 60),
                            verify=ca_bundle
                        )
                        if init_r.status_code == 401:
                            token = _get_fresh_access_token(force_refresh=True)
                            raise RuntimeError("Token hết hạn, đang làm mới phiên đăng nhập")
                        if init_r.status_code not in (200, 201):
                            raise RuntimeError(f"HttpError {init_r.status_code} (init): {(init_r.text or '')[:300]}")
                        upload_uri = init_r.headers.get("Location") or init_r.headers.get("location")
                        if not upload_uri:
                            raise RuntimeError("Google Drive không trả về địa chỉ phiên tải lên (Location).")
                        offset = 0

                    while offset < fsize:
                        if cancel_evt and cancel_evt.is_set():
                            raise InterruptedError("Đã hủy upload")
                        c_bytes = cur_chunk_mb * 1024 * 1024
                        chunk = _read_file_chunk_safe(local_path, offset, min(c_bytes, fsize - offset))
                        if not chunk:
                            break
                        end = offset + len(chunk) - 1
                        read_timeout = max(150, cur_chunk_mb * 10)

                        t_c0 = time.perf_counter()
                        put_r = sess.put(
                            upload_uri,
                            headers={
                                "Authorization": f"Bearer {token}",
                                "Content-Type": mime,
                                "Content-Length": str(len(chunk)),
                                "Content-Range": f"bytes {offset}-{end}/{fsize}",
                                "User-Agent": "RootFilmAutoDriveStudio/3.2.7"
                            },
                            data=chunk,
                            timeout=(30, read_timeout),
                            verify=ca_bundle
                        )
                        dt_c = max(0.05, time.perf_counter() - t_c0)

                        if put_r.status_code in (200, 201):
                            if progress_cb and fsize != reported_bytes:
                                progress_cb(fsize - reported_bytes, fsize, fsize)
                                reported_bytes = fsize
                            return put_r.json()
                        elif put_r.status_code == 308:
                            rng = put_r.headers.get("Range") or put_r.headers.get("range") or ""
                            offset = int(rng.split("-")[-1]) + 1 if (rng and "-" in rng) else (end + 1)
                            if progress_cb and offset != reported_bytes:
                                progress_cb(offset - reported_bytes, offset, fsize)
                                reported_bytes = offset

                            sent_mb = len(chunk) / (1024 * 1024)
                            inst_mbps = sent_mb / dt_c
                            if inst_mbps >= 10.0 and dt_c < 2.5 and cur_chunk_mb < ceiling_mb:
                                cur_chunk_mb = min(ceiling_mb, cur_chunk_mb * 2)
                            elif inst_mbps >= 4.0 and dt_c < 2.0 and cur_chunk_mb < min(ceiling_mb, 32):
                                cur_chunk_mb = min(ceiling_mb, 32, cur_chunk_mb * 2)
                            elif (dt_c > 7.5 or inst_mbps < 2.5) and cur_chunk_mb > 4:
                                cur_chunk_mb = max(4, cur_chunk_mb // 2)
                        elif put_r.status_code in (404, 410):
                            upload_uri = None
                            offset = 0
                            raise RuntimeError(f"HttpError {put_r.status_code}: Phiên upload hết hạn, tạo lại phiên mới")
                        elif put_r.status_code == 401:
                            token = _get_fresh_access_token(force_refresh=True)
                            raise RuntimeError("HttpError 401: Làm mới token Google Drive")
                        else:
                            raise RuntimeError(f"HttpError {put_r.status_code} (chunk): {(put_r.text or '')[:300]}")

                except InterruptedError:
                    raise
                except Exception as ex:
                    _get_upload_session(reset=True)
                    if _is_fatal_drive_error(ex):
                        raise
                    last_err = ex
                    short_err = f"{type(ex).__name__}: {str(ex).splitlines()[0][:120]}"
                    if cur_chunk_mb > 4:
                        cur_chunk_mb = max(4, cur_chunk_mb // 2)
                    if attempt >= max_retries:
                        if err_cb:
                            try: err_cb(short_err)
                            except Exception: pass
                        raise RuntimeError(f"Tải lên '{fname}' thất bại sau {max_retries} lần thử lại: {short_err}")
                    wait_sec = min(30, 2 ** min(attempt, 5))
                    if log_cb and attempt in (1, 3, 6):
                        log_cb(f"⚠ Tự nối lại ({fname}) [{short_err}] → thử lại sau {wait_sec}s (hạ gói {cur_chunk_mb}MB)...")
                    _sleep_backoff_exp(attempt, cancel_evt=cancel_evt, cap_sec=30)
            raise last_err
        finally:
            if thread_cb:
                thread_cb(-1)

    def collect_own_folder_tasks(self, folder_id, parent_dir, cancel_evt=None, log_cb=None):
        meta = self.service.files().get(fileId=folder_id, fields="id, name", supportsAllDrives=True).execute()
        cur_dir = os.path.join(parent_dir, sanitize_filename(meta.get("name") or f"Folder_{folder_id[:8]}"))
        os.makedirs(cur_dir, exist_ok=True)
        tasks = []
        q = f"'{folder_id}' in parents and trashed = false"
        children = _list_all_drive_files_res(self.service, 
            q=q, pageSize=1000, fields="files(id, name, mimeType, size)",
            supportsAllDrives=True, includeItemsFromAllDrives=True
        ).get("files", [])
        for ch in children:
            if cancel_evt and cancel_evt.is_set():
                break
            if ch.get("mimeType") == "application/vnd.google-apps.folder":
                if log_cb:
                    log_cb(f"📂 Quét thư mục con Drive: {ch['name']}")
                sub_t, _ = self.collect_own_folder_tasks(ch["id"], cur_dir, cancel_evt=cancel_evt, log_cb=log_cb)
                tasks.extend(sub_t)
            else:
                tasks.append({
                    "id": ch["id"],
                    "save_dir": cur_dir,
                    "name": sanitize_filename(ch["name"]),
                    "size": int(ch.get("size") or 0),
                    "via_api": True
                })
        return tasks, cur_dir

    def copy_drive_to_drive_exact(self, source_url, dest_parent_id="root", log_cb=None, cancel_evt=None):
        if not self.is_connected():
            raise RuntimeError("Chưa kết nối Google Drive API!")
        kind, src_id, _ = extract_drive_info(source_url)
        if not kind or not src_id:
            raise RuntimeError("Link Google Drive nguồn không hợp lệ!")
        meta = self.service.files().get(fileId=src_id, fields="id, name, mimeType", supportsAllDrives=True).execute()
        if meta.get("mimeType") != "application/vnd.google-apps.folder":
            if log_cb:
                log_cb(f"Đang sao chép file: {meta['name']}")
            return self.service.files().copy(
                fileId=src_id,
                body={"name": meta["name"], "parents": [dest_parent_id or "root"]},
                fields="id, name, webViewLink",
                supportsAllDrives=True
            ).execute()

        def _clone_tree(s_fid, s_name, target_parent):
            if cancel_evt and cancel_evt.is_set():
                raise InterruptedError("Đã hủy sao chép")
            if log_cb:
                log_cb(f"Tạo thư mục đích (tên gốc): {s_name}")
            new_dir = self.create_folder(s_name, target_parent)
            q = f"'{s_fid}' in parents and trashed = false"
            children = _list_all_drive_files_res(self.service, 
                q=q, pageSize=1000, fields="files(id, name, mimeType)",
                supportsAllDrives=True, includeItemsFromAllDrives=True
            ).get("files", [])
            for ch in children:
                if cancel_evt and cancel_evt.is_set():
                    raise InterruptedError("Đã hủy sao chép")
                if ch.get("mimeType") == "application/vnd.google-apps.folder":
                    _clone_tree(ch["id"], ch["name"], new_dir["id"])
                else:
                    if log_cb:
                        log_cb(f"Sao chép: {ch['name']}")
                    self.service.files().copy(
                        fileId=ch["id"],
                        body={"name": ch["name"], "parents": [new_dir["id"]]},
                        fields="id, name, webViewLink",
                        supportsAllDrives=True
                    ).execute()
            return new_dir

        return _clone_tree(src_id, meta["name"], dest_parent_id or "root")


def _download_url_segmented(session_factory, url, headers_base, dest_path, total_size, delta_cb=None, cancel_evt=None, log_cb=None, num_workers=4):
    """Tải song song 4 luồng HTTP Range cho file >= 32MB, tự động nối lại 50 lần với độ trễ tăng dần."""
    import time as _t
    from concurrent.futures import ThreadPoolExecutor
    part_path = dest_path + ".part"
    with open(part_path, "wb") as f:
        f.truncate(total_size)

    file_lock = threading.Lock()
    seg_size = (total_size + num_workers - 1) // num_workers
    ranges = []
    for i in range(num_workers):
        st = i * seg_size
        ed = min(total_size - 1, (i + 1) * seg_size - 1)
        if st <= ed:
            ranges.append((i + 1, st, ed))

    def _fetch_range(seg_idx, st, ed):
        pos = st
        attempt = 0
        max_retries = 100
        while pos <= ed:
            if cancel_evt and cancel_evt.is_set():
                raise InterruptedError("Đã hủy tải")
            s = session_factory()
            try:
                hdrs = dict(headers_base or {})
                hdrs["Range"] = f"bytes={pos}-{ed}"
                with s.get(url, headers=hdrs, stream=True, timeout=(15, 45), allow_redirects=True) as r:
                    if r.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {r.status_code}")
                    if r.status_code == 200 and pos > st:
                        raise RuntimeError("Server không hỗ trợ tiếp tục Range")
                    for chunk in r.iter_content(chunk_size=1024 * 1024):
                        if cancel_evt and cancel_evt.is_set():
                            raise InterruptedError("Đã hủy tải")
                        if not chunk:
                            continue
                        rem_allow = (ed - pos) + 1
                        data_slice = chunk[:rem_allow] if len(chunk) > rem_allow else chunk
                        with file_lock:
                            with open(part_path, "r+b") as fp:
                                fp.seek(pos)
                                fp.write(data_slice)
                        clen = len(data_slice)
                        pos += clen
                        if delta_cb:
                            delta_cb(clen)
                        if pos > ed:
                            break
            except Exception:
                if cancel_evt and cancel_evt.is_set():
                    raise
                attempt += 1
                if attempt > max_retries:
                    raise RuntimeError(f"Mất kết nối luồng #{seg_idx} sau {max_retries} lần thử nối lại!")
                wait_sec = min(120, 2 ** min(attempt, 7))
                if log_cb:
                    log_cb(f"⚠ Luồng #{seg_idx} gián đoạn → tự nối lại sau {wait_sec}s (lần {attempt}/{max_retries})...")
                _t.sleep(wait_sec)
            finally:
                try:
                    s.close()
                except Exception:
                    pass

    with ThreadPoolExecutor(max_workers=len(ranges)) as ex:
        futs = [ex.submit(_fetch_range, idx, st, ed) for idx, st, ed in ranges]
        for fut in futs:
            fut.result()

    if os.path.exists(dest_path):
        try:
            os.remove(dest_path)
        except Exception:
            pass
    os.replace(part_path, dest_path)


class DirectDriveDownloader:
    def __init__(self, cookie_file):
        self.cookie_file = cookie_file
        self.sessions_lock = threading.Lock()
        self.active_sessions = set()

    def load_cookies(self):
        try:
            if os.path.exists(self.cookie_file):
                with open(self.cookie_file, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            pass
        return []

    def create_session(self):
        s = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=2)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        s.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,vi;q=0.8"
        })
        for c in self.load_cookies():
            try:
                s.cookies.set(c["name"], c["value"], domain=c.get("domain", ".google.com"), path=c.get("path", "/"))
            except Exception:
                pass
        with self.sessions_lock:
            self.active_sessions.add(s)
        return s

    def close_session(self, s):
        if s is None:
            return
        with self.sessions_lock:
            self.active_sessions.discard(s)
        try:
            s.close()
        except Exception:
            pass

    def close_all(self):
        with self.sessions_lock:
            lst = list(self.active_sessions)
            self.active_sessions.clear()
        for s in lst:
            try:
                s.close()
            except Exception:
                pass

    def read_limited_html(self, resp, max_bytes=262144):
        buf = bytearray()
        try:
            for chunk in resp.iter_content(chunk_size=16384):
                if chunk:
                    buf.extend(chunk)
                    if len(buf) >= max_bytes:
                        break
        except Exception:
            pass
        finally:
            try:
                resp.close()
            except Exception:
                pass
        return buf.decode("utf-8", errors="ignore")

    def check_quota(self, html_text):
        soup = BeautifulSoup(html_text, "html.parser")
        if soup.find("form", {"id": "download-form"}):
            return False
        txt = soup.get_text(" ", strip=True).lower()
        return any(p in txt for p in ["too many users have viewed or downloaded", "quota exceeded", "không thể xem hoặc tải tệp này xuống"])

    def resolve_stream(self, session, file_id, resource_key=None, range_header=None, cancel_evt=None):
        req_headers = {"Range": range_header} if range_header else {}
        rk_param = f"&resourcekey={resource_key}" if resource_key else ""
        try:
            r_v = session.get(f"https://drive.google.com/file/d/{file_id}/view?usp=sharing{rk_param}", stream=True, timeout=12)
            self.read_limited_html(r_v, 65536)
        except Exception:
            pass

        candidates = [
            f"https://drive.usercontent.google.com/download?id={file_id}&export=download&authuser=0&confirm=t{rk_param}",
            f"https://drive.google.com/uc?export=download&id={file_id}&confirm=t{rk_param}",
            f"https://drive.google.com/uc?export=download&id={file_id}{rk_param}"
        ]
        real_quota = False
        access_denied = False

        for u in candidates:
            if cancel_evt and cancel_evt.is_set():
                return None, "cancelled"
            try:
                resp = session.get(u, headers=req_headers, stream=True, timeout=(12, 30), allow_redirects=True)
                ctype = resp.headers.get("Content-Type", "").lower()
                cd = resp.headers.get("Content-Disposition", "")
                if resp.status_code in (200, 206) and (cd or "text/html" not in ctype):
                    return resp, "ok"
                if resp.status_code in (401, 403):
                    access_denied = True
                html_text = self.read_limited_html(resp)
                if self.check_quota(html_text):
                    real_quota = True

                soup = BeautifulSoup(html_text, "html.parser")
                form = soup.find("form", {"id": "download-form"}) or soup.find("form")
                if form and form.get("action"):
                    action = urllib.parse.urljoin(u, form.get("action"))
                    method = (form.get("method") or "get").lower()
                    params = {inp.get("name"): inp.get("value", "") for inp in form.find_all("input") if inp.get("name")}
                    params.setdefault("id", file_id)
                    params.setdefault("export", "download")
                    params.setdefault("confirm", "t")
                    if resource_key:
                        params.setdefault("resourcekey", resource_key)
                    fh = dict(req_headers)
                    fh["Referer"] = u
                    resp2 = session.post(action, data=params, headers=fh, stream=True, timeout=(15, 35)) if method == "post" else session.get(action, params=params, headers=fh, stream=True, timeout=(15, 35))
                    if resp2.status_code in (200, 206) and (resp2.headers.get("Content-Disposition") or "text/html" not in resp2.headers.get("Content-Type", "").lower()):
                        return resp2, "ok"
                    if self.check_quota(self.read_limited_html(resp2)):
                        real_quota = True
            except Exception:
                pass

        if real_quota:
            return None, "quota"
        if access_denied:
            return None, "denied"
        return None, "error"

    def _parse_folder_via_api(self, folder_id, parent_dir, resource_key=None, depth=0, cancel_evt=None, log_cb=None):
        if (cancel_evt and cancel_evt.is_set()) or depth > 50:
            return [], parent_dir

        svc = get_drive_service()
        hdrs = {}
        if resource_key:
            hdrs["X-Goog-Drive-Resource-Keys"] = f"{folder_id}/{resource_key}"

        req_meta = svc.files().get(
            fileId=folder_id,
            fields="id, name, resourceKey",
            supportsAllDrives=True
        )
        if hdrs:
            req_meta.headers.update(hdrs)
        meta = req_meta.execute()

        folder_name = sanitize_filename(meta.get("name") or f"Folder_{folder_id[:8]}")
        cur_dir = os.path.join(parent_dir, folder_name)
        os.makedirs(cur_dir, exist_ok=True)

        q = f"'{folder_id}' in parents and trashed = false"
        all_children = []
        page_token = None
        while True:
            if cancel_evt and cancel_evt.is_set():
                raise InterruptedError("Đã hủy quét thư mục")
            list_kw = dict(
                q=q,
                pageSize=1000,
                fields="nextPageToken, files(id, name, mimeType, size, resourceKey)",
                orderBy="folder,name",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True
            )
            if page_token:
                list_kw["pageToken"] = page_token

            res = None
            last_ex = None
            for att in range(1, 10):
                try:
                    req_list = svc.files().list(**list_kw)
                    if hdrs:
                        req_list.headers.update(hdrs)
                    res = req_list.execute()
                    break
                except Exception as ex:
                    if _is_fatal_drive_error(ex):
                        raise
                    last_ex = ex
                    if att >= 9:
                        raise
                    _sleep_backoff_exp(att, cancel_evt=cancel_evt, cap_sec=30)
            if res is None and last_ex is not None:
                raise last_ex

            all_children.extend(res.get("files") or [])
            page_token = res.get("nextPageToken")
            if not page_token:
                break

        if log_cb:
            log_cb(f"📂 Thư mục '{folder_name}': tìm thấy {len(all_children):,} mục")

        tasks = []
        for ch in all_children:
            if cancel_evt and cancel_evt.is_set():
                raise InterruptedError("Đã hủy quét thư mục")
            mime = ch.get("mimeType") or ""
            fid = ch.get("id")
            if not fid:
                continue
            if mime == "application/vnd.google-apps.folder":
                sub_tasks, _ = self._parse_folder_via_api(
                    fid,
                    cur_dir,
                    resource_key=ch.get("resourceKey"),
                    depth=depth + 1,
                    cancel_evt=cancel_evt,
                    log_cb=log_cb
                )
                tasks.extend(sub_tasks)
            elif mime.startswith("application/vnd.google-apps."):
                continue
            else:
                try:
                    sz_i = int(ch.get("size") or 0)
                except Exception:
                    sz_i = 0
                tasks.append({
                    "id": fid,
                    "save_dir": cur_dir,
                    "name": sanitize_filename(ch.get("name") or f"File_{fid}"),
                    "size": sz_i,
                    "rk": ch.get("resourceKey"),
                    "parent_id": folder_id,
                    "parent_rk": resource_key,
                    "via_api": False
                })
        return tasks, cur_dir

    def parse_folder_tasks(self, folder_id, parent_dir, resource_key=None, depth=0, cancel_evt=None, log_cb=None):
        if (cancel_evt and cancel_evt.is_set()) or depth > 50:
            return [], parent_dir
        try:
            return self._parse_folder_via_api(folder_id, parent_dir, resource_key=resource_key, depth=depth, cancel_evt=cancel_evt, log_cb=log_cb)
        except Exception:
            pass
        s = self.create_session()
        try:
            rk_q = f"?resourcekey={resource_key}" if resource_key else ""
            folder_url = f"https://drive.google.com/drive/folders/{folder_id}{rk_q}"
            resp = s.get(folder_url, timeout=20)
            if resp.status_code != 200:
                raise RuntimeError(f"Không thể mở Folder ID {folder_id} (HTTP {resp.status_code})")
            unescaped = html.unescape(resp.text)
            soup = BeautifulSoup(resp.text, "html.parser")

            folder_name = f"Folder_{folder_id[:8]}"
            t_tag = soup.find("title")
            if t_tag and t_tag.text:
                cand = re.sub(r'\s*-\s*Google\s*Drive\s*$', '', t_tag.text, flags=re.IGNORECASE).strip()
                if cand and "google drive" not in cand.lower() and "sign" not in cand.lower():
                    folder_name = sanitize_filename(cand)

            cur_dir = os.path.join(parent_dir, folder_name)
            os.makedirs(cur_dir, exist_ok=True)
            discovered = {}

            emb_url = f"https://drive.google.com/embeddedfolderview?id={folder_id}{'&resourcekey=' + resource_key if resource_key else ''}#list"
            try:
                r_e = s.get(emb_url, timeout=15)
                if r_e.status_code == 200:
                    es = BeautifulSoup(r_e.text, "html.parser")
                    for entry in es.select(".flip-entry"):
                        eid = entry.get("id", "").replace("entry-", "").strip()
                        tel = entry.select_one(".flip-entry-title")
                        ename = sanitize_filename(tel.text.strip()) if tel else f"Item_{eid}"
                        lel = entry.find("a", href=True)
                        href = lel["href"] if lel else ""
                        is_sub = ("/folders/" in href) or bool(entry.select_one(".flip-entry-list-icon .folder"))
                        if eid:
                            discovered[eid] = (ename, is_sub, None)
            except Exception:
                pass

            if not discovered:
                pat = re.compile(r'\["([a-zA-Z0-9_-]{25,45})"\s*,\s*\["[^"]*"\]\s*,\s*"([^"]+)"\s*,\s*"([^"]+)"')
                for m in pat.finditer(unescaped):
                    iid, iname, mime = m.group(1), m.group(2), m.group(3)
                    if iid != folder_id:
                        discovered[iid] = (sanitize_filename(iname), "folder" in mime.lower(), None)
        finally:
            self.close_session(s)

        if not discovered:
            sig = inspect.signature(gdown.download_folder)
            kw = {"url": folder_url, "output": cur_dir, "quiet": True, "use_cookies": False}
            if "remaining_ok" in sig.parameters:
                kw["remaining_ok"] = True
            if "skip_download" in sig.parameters:
                kw["skip_download"] = True
                items = gdown.download_folder(**kw)
                tasks = []
                for it in (items or []):
                    fid = getattr(it, "id", None) or it[0]
                    lp = getattr(it, "local_path", None) or it[2]
                    tasks.append({"id": fid, "save_dir": os.path.dirname(lp), "name": os.path.basename(lp), "rk": resource_key, "parent_id": folder_id, "parent_rk": resource_key})
                return tasks, cur_dir

        tasks = []
        for iid, (iname, is_sub, irk) in discovered.items():
            if cancel_evt and cancel_evt.is_set():
                break
            if is_sub:
                if log_cb:
                    log_cb(f"📂 Quét thư mục con: {iname}")
                sub_t, _ = self.parse_folder_tasks(iid, cur_dir, resource_key=irk, depth=depth + 1, cancel_evt=cancel_evt, log_cb=log_cb)
                tasks.extend(sub_t)
            else:
                tasks.append({"id": iid, "save_dir": cur_dir, "name": iname, "rk": irk, "parent_id": folder_id, "parent_rk": resource_key})
        return tasks, cur_dir

    def download_file(self, file_id, save_dir, suggested_name=None, resource_key=None, parent_id=None, parent_rk=None, bytes_cb=None, cancel_evt=None, log_cb=None):
        os.makedirs(save_dir, exist_ok=True)
        s = self.create_session()
        try:
            resp, reason = self.resolve_stream(s, file_id, resource_key=resource_key, cancel_evt=cancel_evt)
            if resp is None and resource_key:
                resp, reason = self.resolve_stream(s, file_id, resource_key=None, cancel_evt=cancel_evt)
            if resp is None:
                try:
                    creds = get_drive_credentials()
                    extra_hdrs = {}
                    rk_pairs = []
                    if parent_id and parent_rk:
                        rk_pairs.append(f"{parent_id}/{parent_rk}")
                    if resource_key:
                        rk_pairs.append(f"{file_id}/{resource_key}")
                    if rk_pairs:
                        extra_hdrs["X-Goog-Drive-Resource-Keys"] = ",".join(rk_pairs)
                    svc = build("drive", "v3", credentials=creds, static_discovery=False)
                    req_meta = svc.files().get(fileId=file_id, fields="name,size", supportsAllDrives=True)
                    if extra_hdrs:
                        req_meta.headers.update(extra_hdrs)
                    meta = req_meta.execute()
                    fname = sanitize_filename(suggested_name or meta.get("name") or f"GDrive_{file_id}.bin")
                    final_path = os.path.join(save_dir, fname)
                    download_drive_file_resumable(
                        creds, file_id, final_path,
                        total_size=int(meta.get("size") or 0),
                        delta_cb=bytes_cb,
                        cancel_event=cancel_evt,
                        log_cb=log_cb,
                        extra_headers=extra_hdrs
                    )
                    if log_cb:
                        log_cb(f"✔ Tải xong (API): {fname}")
                    return final_path
                except Exception:
                    pass
                try:
                    fname_gd = sanitize_filename(suggested_name or f"GDrive_{file_id}.bin")
                    out_gd = os.path.join(save_dir, fname_gd)
                    gdown_url = f"https://drive.google.com/uc?id={file_id}" + (f"&resourcekey={resource_key}" if resource_key else "")
                    res_gd = gdown.download(gdown_url, out_gd, quiet=True, fuzzy=True)
                    if res_gd and os.path.exists(res_gd) and os.path.getsize(res_gd) > 0:
                        if bytes_cb:
                            bytes_cb(os.path.getsize(res_gd))
                        if log_cb:
                            log_cb(f"✔ Tải xong: {os.path.basename(res_gd)}")
                        return res_gd
                except Exception:
                    pass

                if reason == "quota":
                    raise RuntimeError(f"File '{suggested_name or file_id}' chạm giới hạn tải 24h! Hãy dùng tính năng '7. Sao chép Drive → Drive' rồi tải từ Drive của bạn.")
                raise RuntimeError(f"Không lấy được luồng tải cho '{suggested_name or file_id}' ({reason}).")

            cd = resp.headers.get("Content-Disposition", "")
            fname = sanitize_filename(suggested_name or f"GDrive_{file_id}.bin")
            if cd:
                m_u = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.IGNORECASE)
                m_s = re.search(r'filename="([^"]+)"', cd, re.IGNORECASE)
                if m_u:
                    fname = sanitize_filename(urllib.parse.unquote(m_u.group(1)))
                elif m_s:
                    fname = sanitize_filename(m_s.group(1))

            final_path = os.path.join(save_dir, fname)
            temp_path = final_path + ".part"
            total_sz = int(resp.headers.get("Content-Length", 0))

            if total_sz > 0 and os.path.exists(final_path) and os.path.getsize(final_path) == total_sz:
                resp.close()
                if bytes_cb:
                    bytes_cb(total_sz)
                return final_path

            accept_ranges = resp.headers.get("Accept-Ranges", "").lower() == "bytes"
            final_url = resp.url
            if total_sz >= 32 * 1024 * 1024 and accept_ranges and final_url:
                resp.close()
                _download_url_segmented(
                    self.create_session, final_url, {}, final_path, total_sz,
                    delta_cb=bytes_cb, cancel_evt=cancel_evt, log_cb=log_cb, num_workers=4
                )
                if log_cb:
                    log_cb(f"✔ Tải xong (4 luồng): {fname}")
                return final_path

            with open(temp_path, "wb", buffering=16 * 1024 * 1024) as fp:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if cancel_evt and cancel_evt.is_set():
                        resp.close()
                        raise InterruptedError("Đã hủy tải")
                    if chunk:
                        fp.write(chunk)
                        if bytes_cb:
                            bytes_cb(len(chunk))
            resp.close()
            if os.path.exists(final_path):
                try:
                    os.remove(final_path)
                except Exception:
                    pass
            os.rename(temp_path, final_path)
            if log_cb:
                log_cb(f"✔ Tải xong: {fname}")
            return final_path
        finally:
            self.close_session(s)


# === RF_IDM_ENGINE_V322_START ===
_DL_SESSION = None
_DL_SESSION_LOCK = threading.Lock()

def _get_download_session():
    global _DL_SESSION
    with _DL_SESSION_LOCK:
        if _DL_SESSION is None:
            s = requests.Session()
            adapter = _make_fast_http_adapter(pool_connections=32, pool_maxsize=32)
            s.mount("https://", adapter)
            s.mount("http://", adapter)
            _DL_SESSION = s
        return _DL_SESSION

class _StreamingChunkReader:
    """Đọc gói upload dạng streaming để thanh tiến độ & tốc độ nhảy liên tục từng giây."""
    def __init__(self, data_bytes, on_read=None, cancel_evt=None, step=262144):
        self._mv = memoryview(data_bytes)
        self._pos = 0
        self._len = len(data_bytes)
        self._on_read = on_read
        self._cancel_evt = cancel_evt
        self._step = step
        self.sent = 0

    def __len__(self):
        return self._len

    def read(self, size=-1):
        if self._cancel_evt and self._cancel_evt.is_set():
            raise InterruptedError("Đã hủy upload")
        if self._pos >= self._len:
            return b""
        n = self._step if (size is None or size < 0) else min(size, self._step)
        part = self._mv[self._pos : self._pos + n].tobytes()
        ln = len(part)
        self._pos += ln
        self.sent += ln
        if self._on_read and ln:
            self._on_read(ln)
        return part

def _build_rk_header(file_id, resource_key=None, parent_id=None, parent_rk=None):
    parts = []
    if resource_key and file_id:
        parts.append(f"{file_id}/{resource_key}")
    if parent_rk and parent_id:
        parts.append(f"{parent_id}/{parent_rk}")
    return ",".join(parts)

def _probe_drive_file_meta(file_id, resource_key=None, parent_id=None, parent_rk=None):
    token = _get_fresh_access_token(force_refresh=False)
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "RootFilmAutoDriveStudio/3.2.7"
    }
    rk_hdr = _build_rk_header(file_id, resource_key, parent_id, parent_rk)
    if rk_hdr:
        headers["X-Goog-Drive-Resource-Keys"] = rk_hdr
    r = _get_download_session().get(
        f"https://www.googleapis.com/drive/v3/files/{file_id}",
        params={"fields": "id,name,size,mimeType,resourceKey", "supportsAllDrives": "true"},
        headers=headers,
        timeout=(20, 45),
        verify=_get_ca_bundle()
    )
    if r.status_code == 401:
        token = _get_fresh_access_token(force_refresh=True)
        headers["Authorization"] = f"Bearer {token}"
        r = _get_download_session().get(
            f"https://www.googleapis.com/drive/v3/files/{file_id}",
            params={"fields": "id,name,size,mimeType,resourceKey", "supportsAllDrives": "true"},
            headers=headers,
            timeout=(20, 45),
            verify=_get_ca_bundle()
        )
    if r.status_code != 200:
        raise RuntimeError(f"HttpError {r.status_code}: {(r.text or '')[:200]}")
    return r.json()

def _download_single_stream_api(file_id, local_path, total_size=0, delta_cb=None, cancel_event=None, log_cb=None, resource_key=None, parent_id=None, parent_rk=None, thread_cb=None):
    sess = _get_download_session()
    ca_bundle = _get_ca_bundle()
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}"
    params = {"alt": "media", "supportsAllDrives": "true", "acknowledgeAbuse": "true"}
    rk_hdr = _build_rk_header(file_id, resource_key, parent_id, parent_rk)
    tmp_path = local_path + ".rfpart"
    os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
    downloaded = 0
    max_retries = 80

    if thread_cb:
        thread_cb(1)
    try:
        for attempt in range(1, max_retries + 1):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Đã hủy tải xuống")
            try:
                token = _get_fresh_access_token(force_refresh=(attempt > 1))
                headers = {
                    "Authorization": f"Bearer {token}",
                    "User-Agent": "RootFilmAutoDriveStudio/3.2.7"
                }
                if rk_hdr:
                    headers["X-Goog-Drive-Resource-Keys"] = rk_hdr
                if downloaded > 0:
                    headers["Range"] = f"bytes={downloaded}-"

                with sess.get(url, params=params, headers=headers, stream=True, timeout=(30, 120), verify=ca_bundle) as r:
                    if r.status_code == 401 and attempt < max_retries:
                        _get_fresh_access_token(force_refresh=True)
                        continue
                    if r.status_code == 416 and total_size > 0 and downloaded >= total_size:
                        break
                    if r.status_code not in (200, 206):
                        err_obj = RuntimeError(f"HttpError {r.status_code}: {(r.text or '')[:250]}")
                        if _is_fatal_drive_error(err_obj):
                            raise err_obj
                        raise err_obj

                    if r.status_code == 200 and downloaded > 0:
                        if delta_cb:
                            delta_cb(-downloaded)
                        downloaded = 0

                    mode_f = "ab" if (r.status_code == 206 and downloaded > 0) else "wb"
                    with open(tmp_path, mode_f) as fh:
                        for chunk in r.iter_content(chunk_size=512 * 1024):
                            if cancel_event and cancel_event.is_set():
                                raise InterruptedError("Đã hủy tải xuống")
                            if not chunk:
                                continue
                            fh.write(chunk)
                            ln = len(chunk)
                            downloaded += ln
                            if delta_cb:
                                delta_cb(ln)
                if total_size > 0 and downloaded < total_size:
                    raise RuntimeError(f"Tải chưa đủ dung lượng ({downloaded}/{total_size} bytes)")
                os.replace(tmp_path, local_path)
                return local_path
            except InterruptedError:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass
                raise
            except Exception as ex:
                if _is_fatal_drive_error(ex):
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except Exception:
                            pass
                    raise
                if attempt >= max_retries:
                    raise
                wait_sec = min(60, 2 ** min(attempt, 6))
                if log_cb and attempt in (1, 3, 6):
                    log_cb(f"⚠ Gián đoạn tải '{os.path.basename(local_path)}' → tự nối lại sau {wait_sec}s...")
                _sleep_backoff_exp(attempt, cancel_evt=cancel_event, cap_sec=60)
    finally:
        if thread_cb:
            thread_cb(-1)
    return local_path

def _download_idm_multithread(file_id, local_path, total_size, num_threads=8, delta_cb=None, cancel_event=None, log_cb=None, resource_key=None, parent_id=None, parent_rk=None, thread_cb=None):
    """Tải đa luồng kiểu IDM (4-8 luồng ghi thẳng vào đúng vị trí trong 1 tệp duy nhất)."""
    from concurrent.futures import ThreadPoolExecutor as _IDMPool, as_completed as _idm_done

    sess = _get_download_session()
    ca_bundle = _get_ca_bundle()
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}"
    params = {"alt": "media", "supportsAllDrives": "true", "acknowledgeAbuse": "true"}
    rk_hdr = _build_rk_header(file_id, resource_key, parent_id, parent_rk)
    tmp_path = local_path + ".rfpart"
    os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)

    # Cấp phát sẵn kích thước tệp đích (tránh tốn gấp đôi ổ cứng & không cần bước ghép file)
    with open(tmp_path, "wb") as pf:
        try:
            pf.truncate(total_size)
        except Exception:
            pf.seek(total_size - 1)
            pf.write(b"\0")

    num_segs = max(2, min(int(num_threads), total_size // (8 * 1024 * 1024)))
    seg_size = total_size // num_segs
    ranges = []
    for i in range(num_segs):
        s_start = i * seg_size
        s_end = (total_size - 1) if i == num_segs - 1 else ((i + 1) * seg_size - 1)
        ranges.append((i, s_start, s_end))

    if log_cb:
        log_cb(f"⚡ Tăng tốc IDM ({num_segs} luồng): {os.path.basename(local_path)} ({total_size / (1024*1024):.1f} MB)")

    abort_evt = threading.Event()
    fallback_single = [False]

    def _seg_worker(seg_idx, seg_start, seg_end):
        cur = seg_start
        max_retries = 60
        if thread_cb:
            thread_cb(1)
        try:
            for attempt in range(1, max_retries + 1):
                if (cancel_event and cancel_event.is_set()) or abort_evt.is_set():
                    return
                if cur > seg_end:
                    return
                try:
                    token = _get_fresh_access_token(force_refresh=(attempt > 1))
                    headers = {
                        "Authorization": f"Bearer {token}",
                        "Range": f"bytes={cur}-{seg_end}",
                        "User-Agent": "RootFilmAutoDriveStudio/3.2.7"
                    }
                    if rk_hdr:
                        headers["X-Goog-Drive-Resource-Keys"] = rk_hdr

                    with sess.get(url, params=params, headers=headers, stream=True, timeout=(30, 120), verify=ca_bundle) as r:
                        if r.status_code == 401 and attempt < max_retries:
                            _get_fresh_access_token(force_refresh=True)
                            continue
                        if r.status_code == 200:
                            # Máy chủ không chấp nhận Range -> chuyển về 1 luồng
                            fallback_single[0] = True
                            abort_evt.set()
                            return
                        if r.status_code != 206:
                            err_obj = RuntimeError(f"HttpError {r.status_code}: {(r.text or '')[:220]}")
                            if _is_fatal_drive_error(err_obj):
                                abort_evt.set()
                                raise err_obj
                            raise err_obj

                        with open(tmp_path, "r+b") as fh:
                            fh.seek(cur)
                            for chunk in r.iter_content(chunk_size=512 * 1024):
                                if (cancel_event and cancel_event.is_set()) or abort_evt.is_set():
                                    return
                                if not chunk:
                                    continue
                                rem = (seg_end - cur) + 1
                                if len(chunk) > rem:
                                    chunk = chunk[:rem]
                                fh.write(chunk)
                                ln = len(chunk)
                                cur += ln
                                if delta_cb:
                                    delta_cb(ln)
                                if cur > seg_end:
                                    break
                    if cur > seg_end:
                        return
                    raise RuntimeError(f"Đoạn #{seg_idx+1} thiếu byte ({cur}/{seg_end})")
                except InterruptedError:
                    abort_evt.set()
                    raise
                except Exception as ex:
                    if _is_fatal_drive_error(ex):
                        abort_evt.set()
                        raise
                    if attempt >= max_retries:
                        abort_evt.set()
                        raise
                    _sleep_backoff_exp(attempt, cancel_evt=cancel_event, cap_sec=45)
        finally:
            if thread_cb:
                thread_cb(-1)

    try:
        with _IDMPool(max_workers=num_segs) as pool:
            futs = [pool.submit(_seg_worker, i, st, en) for i, st, en in ranges]
            for fut in _idm_done(futs):
                fut.result()

        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Đã hủy tải xuống")

        if fallback_single[0]:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            return _download_single_stream_api(
                file_id, local_path, total_size=total_size,
                delta_cb=delta_cb, cancel_event=cancel_event, log_cb=log_cb,
                resource_key=resource_key, parent_id=parent_id, parent_rk=parent_rk,
                thread_cb=thread_cb
            )

        os.replace(tmp_path, local_path)
        return local_path
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise

def download_drive_file_resumable(creds, file_id, local_path, total_size=0, delta_cb=None, cancel_event=None, log_cb=None, resource_key=None, parent_id=None, parent_rk=None, max_threads=8, thread_cb=None):
    """Tự động chọn tải đa luồng IDM (tệp >= 24 MB) hoặc tải 1 luồng siêu nhẹ (tệp nhỏ)."""
    if total_size <= 0:
        try:
            meta = _probe_drive_file_meta(file_id, resource_key=resource_key, parent_id=parent_id, parent_rk=parent_rk)
            total_size = int(meta.get("size") or 0)
        except Exception:
            total_size = 0

    if total_size >= 24 * 1024 * 1024 and int(max_threads or 1) >= 2:
        return _download_idm_multithread(
            file_id, local_path, total_size,
            num_threads=int(max_threads),
            delta_cb=delta_cb,
            cancel_event=cancel_event,
            log_cb=log_cb,
            resource_key=resource_key,
            parent_id=parent_id,
            parent_rk=parent_rk,
            thread_cb=thread_cb
        )
    return _download_single_stream_api(
        file_id, local_path, total_size=total_size,
        delta_cb=delta_cb,
        cancel_event=cancel_event,
        log_cb=log_cb,
        resource_key=resource_key,
        parent_id=parent_id,
        parent_rk=parent_rk,
        thread_cb=thread_cb
    )
# === RF_IDM_ENGINE_V322_END ===
