import sys
import os, re, sys, time, json, html, shutil, zipfile, inspect, threading, subprocess, urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup
import gdown

def sanitize_filename(name):
    if not name:
        return "Untitled"
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip()
    cleaned = cleaned.rstrip(". ")
    return cleaned or "Untitled"

def _get_app_bin_dirs():
    dirs = []
    if getattr(sys, "frozen", False):
        dirs.append(os.path.dirname(sys.executable))
        mp = getattr(sys, "_MEIPASS", "")
        if mp:
            dirs.append(mp)
    dirs.append(os.path.dirname(os.path.abspath(__file__)))
    return [d for d in dirs if d and os.path.isdir(d)]

def find_winrar_cli():
    bin_names = ["Rar.exe", "WinRAR.exe"] if os.name == "nt" else ["rar"]
    for d in _get_app_bin_dirs():
        for bn in bin_names:
            cand = os.path.join(d, bn)
            if os.path.exists(cand):
                return cand
    candidates = [
        r"C:\Program Files\WinRAR\Rar.exe",
        r"C:\Program Files (x86)\WinRAR\Rar.exe",
        r"C:\Program Files\WinRAR\WinRAR.exe",
        r"C:\Program Files (x86)\WinRAR\WinRAR.exe",
        "/opt/homebrew/bin/rar",
        "/usr/local/bin/rar",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return shutil.which("rar") or shutil.which("winrar") or ""

def find_unrar_cli():
    bin_names = ["UnRAR.exe", "Rar.exe", "WinRAR.exe", "7z.exe"] if os.name == "nt" else ["unrar", "rar", "7zz", "7z"]
    for d in _get_app_bin_dirs():
        for bn in bin_names:
            cand = os.path.join(d, bn)
            if os.path.exists(cand):
                return cand
    candidates = [
        r"C:\Program Files\WinRAR\UnRAR.exe",
        r"C:\Program Files (x86)\WinRAR\UnRAR.exe",
        r"C:\Program Files\WinRAR\WinRAR.exe",
        r"C:\Program Files\7-Zip\7z.exe",
        "/opt/homebrew/bin/unrar",
        "/usr/local/bin/unrar",
        "/opt/homebrew/bin/7zz",
        "/opt/homebrew/bin/7z",
        "/usr/local/bin/7z",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return shutil.which("unrar") or shutil.which("7zz") or shutil.which("7z") or ""

def _split_binary_file(file_path, part_bytes):
    parts = []
    idx = 1
    with open(file_path, "rb") as src_f:
        while True:
            rem = int(part_bytes)
            part_path = f"{file_path}.{idx:03d}"
            written = 0
            with open(part_path, "wb") as out_f:
                while rem > 0:
                    chunk = src_f.read(min(4 * 1024 * 1024, rem))
                    if not chunk:
                        break
                    out_f.write(chunk)
                    written += len(chunk)
                    rem -= len(chunk)
            if written == 0:
                try:
                    os.remove(part_path)
                except Exception:
                    pass
                break
            parts.append(part_path)
            idx += 1
    if len(parts) >= 2:
        try:
            os.remove(file_path)
        except Exception:
            pass
        return parts
    for p in parts:
        try:
            os.remove(p)
        except Exception:
            pass
    return [file_path]

def _natural_sort_key(fn):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', fn)]

def compress_to_rar(source_path, out_dir, split_size_mb=0, log_cb=None, progress_cb=None, cancel_evt=None):
    rar_exe = find_winrar_cli()
    os.makedirs(out_dir, exist_ok=True)
    base_name = sanitize_filename(os.path.basename(source_path.rstrip("\\/")))
    split_mb = max(0, int(split_size_mb or 0))
    pkg_dir = os.path.join(out_dir, f"pkg_{int(time.time() * 1000)}_{base_name[:28]}")
    os.makedirs(pkg_dir, exist_ok=True)

    # Tính tổng dung lượng nguồn để hiện % tiến độ đóng gói RAR theo thời gian thực
    src_total_b = 0
    if os.path.isfile(source_path):
        try:
            src_total_b = os.path.getsize(source_path)
        except Exception:
            src_total_b = 0
    elif os.path.isdir(source_path):
        for _r, _, _fs in os.walk(source_path):
            for _f in _fs:
                try:
                    src_total_b += os.path.getsize(os.path.join(_r, _f))
                except Exception:
                    pass

    popen_kw = {}
    if os.name == "nt":
        popen_kw["creationflags"] = 0x08000000

    if rar_exe:
        archive_path = os.path.join(pkg_dir, f"{base_name}.rar")
        cpu_threads = min(16, max(2, os.cpu_count() or 4))
        # Dùng -m0 (Store) để gom & chia phần ở tốc độ tối đa ổ cứng (không phí CPU nén lại ảnh/video)
        cmd = [rar_exe, "a", "-ep1", "-r", "-m0", f"-mt{cpu_threads}", "-y"]
        if split_mb > 0:
            cmd.append(f"-v{split_mb}m")
        cmd.extend([archive_path, source_path])
        if log_cb:
            mode_txt = f"chia nhỏ {split_mb}MB/phần • tốc độ cao" if split_mb > 0 else "nguyên khối • tốc độ cao"
            log_cb(f"🗜 Đang đóng gói RAR ({mode_txt}): {base_name}...")

        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **popen_kw)
        last_parts = 0
        while proc.poll() is None:
            if cancel_evt and cancel_evt.is_set():
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                shutil.rmtree(pkg_dir, ignore_errors=True)
                raise InterruptedError("Đã hủy đóng gói RAR")
            try:
                cur_files = [fn for fn in os.listdir(pkg_dir) if not fn.startswith(".")]
                written_b = sum(
                    os.path.getsize(os.path.join(pkg_dir, fn))
                    for fn in cur_files
                    if os.path.isfile(os.path.join(pkg_dir, fn))
                )
                part_cnt = len(cur_files)
                if progress_cb:
                    progress_cb(written_b, max(1, src_total_b), part_cnt)
                if log_cb and split_mb > 0 and part_cnt > last_parts:
                    last_parts = part_cnt
                    log_cb(f"✂ Đang chia nhỏ RAR: đã tạo phần #{part_cnt} ({written_b / (1024 ** 3):.2f} GB)...")
            except Exception:
                pass
            time.sleep(0.35)

        _, stderr_b = proc.communicate()
        if proc.returncode != 0:
            shutil.rmtree(pkg_dir, ignore_errors=True)
            err_msg = (stderr_b or b"").decode("utf-8", errors="replace").strip()[:300]
            raise RuntimeError(f"WinRAR báo lỗi (code {proc.returncode}): {err_msg}")

        produced = []
        for fn in sorted(os.listdir(pkg_dir), key=_natural_sort_key):
            low = fn.lower()
            if fn.startswith(base_name) and (low.endswith(".rar") or re.search(r'\.r\d{2,}$', low)):
                produced.append(os.path.join(pkg_dir, fn))

        if split_mb > 0 and len(produced) == 1 and os.path.getsize(produced[0]) > int(split_mb * 1024 * 1024 * 1.15):
            produced = _split_binary_file(produced[0], split_mb * 1024 * 1024)
        if progress_cb:
            progress_cb(max(1, src_total_b), max(1, src_total_b), len(produced))
        if log_cb:
            if split_mb > 0:
                log_cb(f"✔ Đã chia nhỏ xong thành {len(produced)} phần ({split_mb} MB/phần): {base_name}")
            else:
                log_cb(f"✔ Đã đóng gói xong RAR: {os.path.basename(produced[0]) if produced else base_name}")
        return produced
    else:
        if log_cb:
            if split_mb > 0:
                log_cb(f"🗜 Không có WinRAR, đóng gói ZIP64 & chia nhỏ {split_mb}MB/phần: {base_name}...")
            else:
                log_cb(f"⚠ Máy chưa cài WinRAR, chuyển sang đóng gói ZIP64: {base_name}...")
        res_zip = os.path.join(pkg_dir, f"{base_name}.zip")
        written_src = 0
        with zipfile.ZipFile(res_zip, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            if os.path.isdir(source_path):
                parent_root = os.path.dirname(source_path.rstrip("\\/"))
                for r_dir, _, fs in os.walk(source_path):
                    for f_nm in fs:
                        if cancel_evt and cancel_evt.is_set():
                            raise InterruptedError("Đã hủy đóng gói ZIP")
                        full_f = os.path.join(r_dir, f_nm)
                        rel_f = os.path.relpath(full_f, parent_root)
                        zf.write(full_f, rel_f)
                        try:
                            written_src += os.path.getsize(full_f)
                        except Exception:
                            pass
                        if progress_cb:
                            progress_cb(written_src, max(1, src_total_b), 1)
            else:
                zf.write(source_path, os.path.basename(source_path))
                if progress_cb:
                    progress_cb(max(1, src_total_b), max(1, src_total_b), 1)
        if split_mb > 0 and os.path.getsize(res_zip) > split_mb * 1024 * 1024:
            parts = _split_binary_file(res_zip, split_mb * 1024 * 1024)
            if log_cb:
                log_cb(f"✔ Đã chia nhỏ ZIP thành {len(parts)} phần ({split_mb} MB/phần): {base_name}")
            return parts
        return [res_zip]


def extract_archive_auto(archive_path, dest_dir, log_cb=None):
    os.makedirs(dest_dir, exist_ok=True)
    low = archive_path.lower()
    if re.search(r'\.zip\.(0*([2-9]|[1-9]\d+))$', low):
        return True
    if low.endswith(".zip.001"):
        base_zip = archive_path[:-4]
        if log_cb:
            log_cb(f"📂 Đang ghép & giải nén ZIP chia nhỏ: {os.path.basename(archive_path)}")
        joined_zip = os.path.join(dest_dir, "_joined_" + os.path.basename(base_zip))
        try:
            with open(joined_zip, "wb") as out_f:
                idx = 1
                while True:
                    p = f"{base_zip}.{idx:03d}"
                    if not os.path.exists(p):
                        break
                    with open(p, "rb") as in_f:
                        shutil.copyfileobj(in_f, out_f, 4 * 1024 * 1024)
                    idx += 1
            with zipfile.ZipFile(joined_zip, "r") as zf:
                zf.extractall(dest_dir)
            return True
        finally:
            try:
                if os.path.exists(joined_zip):
                    os.remove(joined_zip)
            except Exception:
                pass
    if low.endswith(".zip"):
        if log_cb:
            log_cb(f"📂 Đang giải nén ZIP: {os.path.basename(archive_path)}")
        with zipfile.ZipFile(archive_path, "r") as zf:
            zf.extractall(dest_dir)
        return True
    elif low.endswith(".rar") or low.endswith(".7z") or re.search(r'\.r\d{2,}$', low):
        if re.search(r'\.part0*([2-9]|[1-9]\d+)\.rar$', low) or re.search(r'\.r\d{2,}$', low):
            return True
        unrar_exe = find_unrar_cli()
        if not unrar_exe:
            if log_cb:
                log_cb(f"⚠ Không tìm thấy WinRAR/7-Zip để giải nén: {os.path.basename(archive_path)}")
            return False
        if log_cb:
            log_cb(f"📂 Đang giải nén RAR: {os.path.basename(archive_path)}")
        run_kw = {"check": True, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            run_kw["creationflags"] = 0x08000000
        if "7z" in os.path.basename(unrar_exe).lower():
            cmd = [unrar_exe, "x", archive_path, f"-o{dest_dir}", "-y"]
        else:
            cmd = [unrar_exe, "x", "-o+", "-y", archive_path, dest_dir + os.sep]
        subprocess.run(cmd, **run_kw)
        return True
    return False


def push_folder_to_nas_request(nas_link, nas_password, uploader_name, local_folder, log_cb=None):
    from playwright.sync_api import sync_playwright
    if log_cb:
        log_cb(f"☁ Đang đẩy dữ liệu sang Link Request NAS: {uploader_name}")
    pw = sync_playwright().start()
    browser = pw.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled", "--ignore-certificate-errors"])
    try:
        context = browser.new_context(ignore_https_errors=True, viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.goto(nas_link, wait_until="networkidle", timeout=25000)
        time.sleep(0.8)

        pwd_input = page.locator("input[type='password']").first
        if pwd_input.count() > 0 and pwd_input.is_visible():
            if not nas_password:
                raise RuntimeError("Link Request NAS có đặt mật khẩu! Vui lòng nhập mật khẩu NAS trong Cài đặt.")
            pwd_input.fill(nas_password)
            pwd_input.press("Enter")
            time.sleep(1.5)

        if page.locator("input[type='file']").count() == 0:
            add_btn = page.locator("button:has-text('Add Files'), button:has-text('Thêm tệp')").first
            if add_btn.count() > 0:
                add_btn.click()
                time.sleep(0.6)

        all_files = []
        for r, _, fs in os.walk(local_folder):
            for f in fs:
                if not f.startswith("."):
                    all_files.append(os.path.join(r, f))

        if not all_files:
            raise RuntimeError("Không có tệp nào sau giải nén để đẩy lên NAS.")

        file_inputs = page.locator("input[type='file']")
        dir_inp = None
        norm_inp = None
        for i in range(file_inputs.count()):
            inp = file_inputs.nth(i)
            if inp.get_attribute("webkitdirectory") is not None or inp.get_attribute("directory") is not None:
                dir_inp = inp
            else:
                norm_inp = inp

        if dir_inp is not None and os.path.isdir(local_folder):
            dir_inp.set_input_files(local_folder)
        elif norm_inp is not None:
            norm_inp.set_input_files(all_files)
        else:
            file_inputs.first.set_input_files(all_files)

        time.sleep(1.2)
        name_inp = page.locator("input[placeholder*='required']:visible, input[placeholder*='name']:visible, input[type='text']:visible").first
        name_inp.wait_for(state="visible", timeout=20000)
        name_inp.fill(f"{uploader_name} ({len(all_files)} files)")
        time.sleep(0.4)

        up_btn = page.locator("button:has-text('Upload'), button:has-text('Tải lên')").last
        up_btn.click()

        for _ in range(600):
            time.sleep(1.0)
            txt = page.locator("body").inner_text(timeout=2000).lower()
            if any(k in txt for k in ["upload complete", "uploaded successfully", "tải lên hoàn tất", "đã tải lên thành công", "upload another"]):
                if log_cb:
                    log_cb(f"✔ Đã đẩy xong {len(all_files)} file lên NAS!")
                return True
        raise RuntimeError("Hết thời gian chờ khi đẩy dữ liệu lên NAS.")
    finally:
        try:
            browser.close()
        except Exception:
            pass
        try:
            pw.stop()
        except Exception:
            pass