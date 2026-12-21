import os, sys, json, time, uuid, base64, hashlib, platform, subprocess, requests

_RAW_B64 = "aHR0cHM6Ly9zY3JpcHQuZ29vZ2xlLmNvbS9tYWNyb3Mvcy9BS2Z5Y2J4WVR2R2k2YngzWGZJYURValN5TWN2ZTdvRGJWUzMwb3pqaW0tQ1ZieW1OTURkbjFMX2ctRnhJREJOZTNSdDFET1ovZXhlYw=="
_CLIENT_SALT = "RF_V3_ULTRA_LOCK_2026_@9981"

def _get_api_url():
    return base64.b64decode(_RAW_B64).decode("utf-8").strip()

def _verify_sig(hwid, key_val, nonce, sig):
    expected = hashlib.sha256(f"{hwid}|{key_val}|{nonce}|{_CLIENT_SALT}".encode("utf-8")).hexdigest().upper()
    return str(sig).strip().upper() == expected

_CACHED_HWID = None
_BAD_HW_VALUES = {"", "to be filled by o.e.m.", "default string", "none"}

def _rf_get_anchor_dir():
    if sys.platform == "darwin":
        d = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "ROOT_FILM_Auto_Drive_Studio")
    else:
        d = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ROOT_FILM_Auto_Drive_Studio")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d

def _rf_read_win_machine_guid():
    try:
        import winreg
        for flag in (winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0), winreg.KEY_READ):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0, flag) as k:
                    val, _ = winreg.QueryValueEx(k, "MachineGuid")
                    s = str(val or "").strip()
                    if s:
                        return s
            except Exception:
                continue
    except Exception:
        pass
    return ""

def _rf_query_win_hardware_parts():
    """Đọc 3 thông số phần cứng cố định (UUID + BaseBoard + CPU) bằng CIM, khớp 100% với wmic cũ trên Win 10 và chạy ổn định trên Win 11."""
    ps_exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if not os.path.exists(ps_exe):
        ps_exe = "powershell"
    ps_script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$u=(Get-CimInstance -ClassName Win32_ComputerSystemProduct | Select-Object -First 1 -ExpandProperty UUID);"
        "$b=(Get-CimInstance -ClassName Win32_BaseBoard | Select-Object -First 1 -ExpandProperty SerialNumber);"
        "$c=(Get-CimInstance -ClassName Win32_Processor | Select-Object -First 1 -ExpandProperty ProcessorId);"
        "Write-Output ('U:' + [string]$u);"
        "Write-Output ('B:' + [string]$b);"
        "Write-Output ('C:' + [string]$c)"
    )
    for _att in range(2):
        try:
            out = subprocess.check_output(
                [ps_exe, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
                stdin=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=12,
                creationflags=0x08000000
            ).decode("utf-8", errors="ignore")
            kv = {}
            for line in out.splitlines():
                ln = line.strip()
                if len(ln) >= 2 and ln[1] == ":" and ln[0] in ("U", "B", "C"):
                    kv[ln[0]] = ln[2:].strip()
            parts = []
            for key in ("U", "B", "C"):
                v = kv.get(key, "").strip()
                if v and v.lower() not in _BAD_HW_VALUES:
                    parts.append(v)
            if parts:
                return parts
        except Exception:
            time.sleep(0.3)

    # Dự phòng 1: wmic (dành cho máy Win 10 bị chính sách chặn PowerShell)
    wmic_parts = []
    for c in ("wmic csproduct get uuid", "wmic baseboard get serialnumber", "wmic cpu get processorid"):
        try:
            out = subprocess.check_output(
                c, shell=True, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6, creationflags=0x08000000
            ).decode("utf-8", errors="ignore")
            lines = [x.strip() for x in out.splitlines() if x.strip() and not any(k in x.upper() for k in ("UUID", "SERIAL", "PROCESSORID"))]
            if lines and lines[0].lower() not in _BAD_HW_VALUES:
                wmic_parts.append(lines[0])
        except Exception:
            pass
    return wmic_parts

def _rf_query_mac_hardware_uuid():
    """Đọc IOPlatformUUID cố định trên bo mạch macOS bằng đường dẫn tuyệt đối."""
    ioreg_bin = "/usr/sbin/ioreg" if os.path.exists("/usr/sbin/ioreg") else "ioreg"
    try:
        out_mac = subprocess.check_output(
            [ioreg_bin, "-rd1", "-c", "IOPlatformExpertDevice"],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8
        ).decode("utf-8", errors="ignore")
        for line in out_mac.splitlines():
            if "IOPlatformUUID" in line:
                val = line.split("=")[-1].strip().strip('"').strip()
                if val:
                    return val
    except Exception:
        pass
    sp_bin = "/usr/sbin/system_profiler" if os.path.exists("/usr/sbin/system_profiler") else "system_profiler"
    try:
        out_sp = subprocess.check_output(
            [sp_bin, "SPHardwareDataType"],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10
        ).decode("utf-8", errors="ignore")
        for line in out_sp.splitlines():
            if "Hardware UUID" in line:
                val = line.split(":")[-1].strip()
                if val:
                    return val
    except Exception:
        pass
    return ""

def _rf_get_or_create_local_anchor():
    anchor_file = os.path.join(_rf_get_anchor_dir(), ".rf_device_id")
    try:
        if os.path.exists(anchor_file):
            val = open(anchor_file, "r", encoding="utf-8").read().strip()
            if len(val) >= 16:
                return val
    except Exception:
        pass
    val = str(uuid.uuid4()).upper()
    try:
        with open(anchor_file, "w", encoding="utf-8") as f:
            f.write(val)
    except Exception:
        pass
    return val

def get_hardware_id():
    global _CACHED_HWID
    if _CACHED_HWID:
        return _CACHED_HWID

    raw_parts = []
    if os.name == "nt":
        mguid = _rf_read_win_machine_guid()
        cache_file = os.path.join(_rf_get_anchor_dir(), ".rf_hw_cache.json")
        raw_parts = _rf_query_win_hardware_parts()

        if raw_parts:
            digest = hashlib.sha256("|".join(raw_parts).encode("utf-8")).hexdigest().upper()
            hwid = f"RF-{digest[:6]}-{digest[6:12]}-{digest[12:18]}"
            if mguid:
                try:
                    with open(cache_file, "w", encoding="utf-8") as cf:
                        json.dump({"mg": hashlib.sha256(mguid.encode("utf-8")).hexdigest(), "hwid": hwid}, cf)
                except Exception:
                    pass
            _CACHED_HWID = hwid
            return hwid

        # Nếu WMI/CIM tạm bận: chỉ khôi phục khi trùng đúng MachineGuid của chính máy này
        if mguid and os.path.exists(cache_file):
            try:
                cached = json.load(open(cache_file, "r", encoding="utf-8"))
                if cached.get("mg") == hashlib.sha256(mguid.encode("utf-8")).hexdigest() and str(cached.get("hwid", "")).startswith("RF-"):
                    _CACHED_HWID = cached["hwid"]
                    return _CACHED_HWID
            except Exception:
                pass

        # Dự phòng cố định bằng MachineGuid (tuyệt đối không dùng địa chỉ MAC)
        if mguid:
            raw_parts = [mguid]
    elif sys.platform == "darwin":
        mac_uuid = _rf_query_mac_hardware_uuid()
        if mac_uuid:
            raw_parts = [mac_uuid]

    if not raw_parts:
        raw_parts = [platform.machine(), _rf_get_or_create_local_anchor()]

    digest = hashlib.sha256("|".join(raw_parts).encode("utf-8")).hexdigest().upper()
    _CACHED_HWID = f"RF-{digest[:6]}-{digest[6:12]}-{digest[12:18]}"
    return _CACHED_HWID



def _call_apps_script(params_dict, timeout=15):
    url = _get_api_url()
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RootFilmStudio/3.0.1"})
    r = s.get(url, params=params_dict, timeout=timeout, allow_redirects=True)
    txt = (r.text or "").strip()
    if not txt or txt.startswith("<"):
        raise RuntimeError(f"Máy chủ Apps Script chưa trả về JSON (HTTP {r.status_code}).")
    return json.loads(txt)

def check_license_online():
    hwid = get_hardware_id()
    nonce = uuid.uuid4().hex[:16]
    try:
        data = _call_apps_script({"action": "check_license", "hwid": hwid, "nonce": nonce, "ts": int(time.time())}, timeout=12)
        data["hwid"] = hwid
        if data.get("ok") is True and data.get("active") is True:
            rem = int(data.get("remain_days", 0))
            key_val = str(data.get("key", "")).strip()
            sig = str(data.get("sig", "")).strip()
            if rem > 0 and key_val.startswith("RF-") and _verify_sig(hwid, key_val, nonce, sig):
                return data
        data["active"] = False
        return data
    except Exception as e:
        return {"ok": False, "active": False, "hwid": hwid, "error": str(e)}

def request_task_session_token():
    hwid = get_hardware_id()
    nonce = uuid.uuid4().hex[:16]
    try:
        data = _call_apps_script({"action": "start_session", "hwid": hwid, "nonce": nonce, "ts": int(time.time())}, timeout=12)
        tok = str(data.get("session_token", "")).strip()
        if data.get("ok") is True and len(tok) == 64:
            return tok
        return ""
    except Exception:
        return ""

def activate_key_online(key_str, email_str=""):
    hwid = get_hardware_id()
    try:
        return _call_apps_script({
            "action": "activate_key",
            "key": key_str.strip().upper(),
            "hwid": hwid,
            "email": email_str.strip(),
            "ts": int(time.time())
        }, timeout=15)
    except Exception as e:
        return {"ok": False, "error": f"Không thể kích hoạt Key: {str(e)}"}

def create_qr_order_online(plan_id, email_str, coupon_str=""):
    hwid = get_hardware_id()
    try:
        return _call_apps_script({
            "action": "create_order",
            "plan": plan_id,
            "email": email_str.strip(),
            "hwid": hwid,
            "coupon": coupon_str.strip().upper(),
            "ts": int(time.time())
        }, timeout=15)
    except Exception as e:
        return {"ok": False, "error": f"Lỗi tạo đơn hàng QR: {str(e)}"}

def check_order_paid_online(order_code):
    try:
        return _call_apps_script({"action": "check_order", "order_code": order_code.strip().upper()}, timeout=10)
    except Exception:
        return {"ok": False, "paid": False}



