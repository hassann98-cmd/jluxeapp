"""Read-only Mahak SQL connection string reader from running Mahak process memory.

Only used on Windows when Windows Authentication and Mahak's default SQL login
are both rejected, or when the user explicitly clicks "Auto-detect from open Mahak".
- Strictly read-only: PROCESS_VM_READ | PROCESS_QUERY_INFORMATION.
- Only targets MahakApp.exe / Mahak.exe.
- Never logs the password; only returns it to be stored locally in data/config.json.
"""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
import re
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

SCAN_ARG = "--mahak-scan"
PROCESS_NAMES = ("mahakapp.exe", "mahak.exe")
_PROVIDER_UTF16 = "Provider=SQLOLEDB".encode("utf-16-le")
_WINDOW_BYTES = 1200

_ADO_PAIR_RE = re.compile(r"([A-Za-z ]+)=('([^']{0,64})'|\"([^\"]{0,64})\")")


def is_windows() -> bool:
    return sys.platform == "win32"


def find_mahak_pids(process_names: Tuple[str, ...] = PROCESS_NAMES) -> List[int]:
    """Find PIDs of running MahakApp.exe / Mahak.exe via Toolhelp32 (stdlib ctypes)."""
    if not is_windows():
        return []

    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    TH32CS_SNAPPROCESS = 0x00000002

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_int32),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    snapshot = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot in (-1, 0xFFFFFFFFFFFFFFFF, 0):
        return []

    pids: List[int] = []
    targets = {n.casefold() for n in process_names}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            exe_name = (entry.szExeFile or "").casefold()
            if exe_name in targets:
                pids.append(int(entry.th32ProcessID))
            ok = k32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snapshot)
    return pids


class MemoryReader:
    """Read-only virtual memory iterator using OpenProcess + VirtualQueryEx + ReadProcessMemory."""

    PROCESS_VM_READ = 0x0010
    PROCESS_QUERY_INFORMATION = 0x0400
    MEM_COMMIT = 0x1000
    READABLE = (0x02, 0x04, 0x08, 0x20, 0x40)  # PAGE_READONLY, PAGE_READWRITE, PAGE_WRITECOPY, PAGE_EXECUTE_READ, PAGE_EXECUTE_READWRITE

    def __init__(self, pid: int) -> None:
        self._k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        self._handle = self._k32.OpenProcess(
            self.PROCESS_VM_READ | self.PROCESS_QUERY_INFORMATION,
            False,
            int(pid),
        )

    @property
    def ok(self) -> bool:
        return bool(self._handle)

    def regions(self):
        if not self._handle:
            return

        class MBI(ctypes.Structure):
            _fields_ = [
                ("BaseAddress", ctypes.c_void_p),
                ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", ctypes.c_uint32),
                ("__pad1", ctypes.c_uint32),
                ("RegionSize", ctypes.c_size_t),
                ("State", ctypes.c_uint32),
                ("Protect", ctypes.c_uint32),
                ("Type", ctypes.c_uint32),
            ]

        mbi = MBI()
        addr = 0x10000
        max_addr = 0x7FFFFFFF  # Mahak is 32-bit; covers user-mode space safely
        max_region = 64 * 1024 * 1024

        while addr < max_addr:
            got = self._k32.VirtualQueryEx(
                self._handle,
                ctypes.c_void_p(addr),
                ctypes.byref(mbi),
                ctypes.sizeof(mbi),
            )
            if not got:
                break
            region_size = int(mbi.RegionSize or 0)
            if region_size <= 0:
                break
            protect = int(mbi.Protect or 0) & 0xFF
            if int(mbi.State or 0) == self.MEM_COMMIT and protect in self.READABLE:
                size = min(region_size, max_region)
                buf = ctypes.create_string_buffer(size)
                read_bytes = ctypes.c_size_t(0)
                if self._k32.ReadProcessMemory(
                    self._handle,
                    ctypes.c_void_p(mbi.BaseAddress),
                    buf,
                    size,
                    ctypes.byref(read_bytes),
                ):
                    if read_bytes.value > 0:
                        yield buf.raw[: read_bytes.value]
            addr = int(mbi.BaseAddress or addr) + region_size

    def close(self) -> None:
        if self._handle:
            self._k32.CloseHandle(self._handle)
            self._handle = None


def parse_ado_pairs(chunk: bytes, start: int) -> Optional[Dict[str, str]]:
    """Parse quoted key='value' pairs from a UTF-16-LE ADO connection string window."""
    window = chunk[start : start + _WINDOW_BYTES]
    try:
        text = window.decode("utf-16-le", errors="ignore")
    except Exception:
        return None
    # Stop at first NUL character if present
    nul = text.find("\x00")
    if nul != -1:
        text = text[:nul]

    values: Dict[str, str] = {}
    for m in _ADO_PAIR_RE.finditer(text):
        key = m.group(1).strip().casefold()
        val = m.group(3) if m.group(3) is not None else (m.group(4) or "")
        if key and len(val) <= 64 and all(ch.isprintable() for ch in val):
            values[key] = val

    password = values.get("password", "")
    user = values.get("user id", "")
    if not password or not user:
        return None
    return values


def scan_running_mahak(
    process_ids: Optional[List[int]] = None,
    reader_factory: Callable[[int], Any] = MemoryReader,
) -> Tuple[Optional[Dict[str, str]], bool]:
    """Scan running Mahak process(es) for SQLOLEDB connection credentials.

    Returns (creds_dict_or_None, access_denied_flag).
    """
    pids = process_ids if process_ids is not None else find_mahak_pids()
    if not pids:
        return None, False

    found: List[Dict[str, str]] = []
    access_denied = False
    for pid in pids:
        reader = reader_factory(pid)
        if not reader.ok:
            access_denied = True
            continue
        try:
            for chunk in reader.regions():
                pos = 0
                while True:
                    idx = chunk.find(_PROVIDER_UTF16, pos)
                    if idx == -1:
                        break
                    parsed = parse_ado_pairs(chunk, idx)
                    if parsed:
                        found.append(parsed)
                    pos = idx + 2
        finally:
            reader.close()

    if not found:
        return None, access_denied

    def _score(item: Dict[str, str]) -> Tuple[int, int, int]:
        catalog = item.get("initial catalog", "").strip().casefold()
        user = item.get("user id", "").strip().casefold()
        is_mahak_cat = 2 if catalog == "mahak" else (1 if "mahak" in catalog and "wss_" not in catalog else 0)
        is_sa = 1 if user == "sa" else 0
        has_pwd = 1 if item.get("password") else 0
        return (is_mahak_cat, is_sa, has_pwd)

    ranked = sorted(found, key=_score, reverse=True)
    best = ranked[0]
    return (
        {
            "user": best.get("user id", "sa").strip(),
            "password": best.get("password", ""),
            "data_source": best.get("data source", "").strip(),
            "database": best.get("initial catalog", "").strip(),
        },
        False,
    )


def _write_result(result_file: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(result_file)), exist_ok=True)
    with open(result_file, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


def _read_and_clear_result(result_file: str) -> Optional[Dict[str, Any]]:
    data = None
    try:
        with open(result_file, "r", encoding="utf-8") as f:
            parsed = json.load(f)
        if isinstance(parsed, dict):
            data = parsed
    except (OSError, ValueError):
        data = None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(result_file)
    return data


def run_scan_child(result_file: str) -> None:
    """Elevated helper entry point: scan running Mahak, write temp JSON, exit."""
    try:
        creds, denied = scan_running_mahak()
        if creds and creds.get("password"):
            payload = {"ok": True, **creds}
        elif denied:
            payload = {"ok": False, "error": "access_denied"}
        else:
            payload = {"ok": False, "error": "not_found"}
    except Exception as exc:
        payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    with contextlib.suppress(OSError):
        _write_result(result_file, payload)


def scan_with_elevation(result_file: str, timeout_seconds: float = 60.0) -> Optional[Dict[str, str]]:
    """Launch self once with Windows UAC (runas) to read elevated Mahak process memory."""
    if not is_windows():
        return None
    with contextlib.suppress(OSError):
        os.unlink(result_file)

    executable = sys.executable
    if getattr(sys, "frozen", False):
        params = f'{SCAN_ARG} "{result_file}"'
    else:
        script = os.path.abspath(sys.argv[0])
        params = f'"{script}" {SCAN_ARG} "{result_file}"'

    SEE_MASK_NOCLOSEPROCESS = 0x00000040

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_uint32),
            ("fMask", ctypes.c_ulong),
            ("hwnd", ctypes.c_void_p),
            ("lpVerb", ctypes.c_wchar_p),
            ("lpFile", ctypes.c_wchar_p),
            ("lpParameters", ctypes.c_wchar_p),
            ("lpDirectory", ctypes.c_wchar_p),
            ("nShow", ctypes.c_int),
            ("hInstApp", ctypes.c_void_p),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", ctypes.c_wchar_p),
            ("hkeyClass", ctypes.c_void_p),
            ("dwHotKey", ctypes.c_uint32),
            ("hIconOrMonitor", ctypes.c_void_p),
            ("hProcess", ctypes.c_void_p),
        ]

    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    info.fMask = SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = "runas"
    info.lpFile = executable
    info.lpParameters = params
    info.nShow = 0  # SW_HIDE

    ok = ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info))  # type: ignore[attr-defined]
    if not ok:
        return None
    try:
        if info.hProcess:
            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            k32.WaitForSingleObject(ctypes.c_void_p(info.hProcess), int(timeout_seconds * 1000))
            k32.CloseHandle(ctypes.c_void_p(info.hProcess))
    except Exception:
        pass

    result = _read_and_clear_result(result_file)
    if result and result.get("ok") and result.get("password"):
        return {
            "user": str(result.get("user") or "sa"),
            "password": str(result.get("password") or ""),
            "data_source": str(result.get("data_source") or ""),
            "database": str(result.get("database") or ""),
        }
    return None


def scan_for_credentials(result_file: str, allow_elevation: bool = True) -> Tuple[Optional[Dict[str, str]], str]:
    """Full flow: check Mahak PIDs -> direct read -> optional UAC elevation."""
    if not is_windows():
        return None, "این قابلیت فقط روی ویندوز فعال است."
    pids = find_mahak_pids()
    if not pids:
        return None, "برنامهٔ محک (MahakApp.exe / Mahak.exe) در حال اجرا نیست. ابتدا نرم‌افزار محک را باز کنید و وارد یک دورهٔ مالی شوید."
    creds, denied = scan_running_mahak(process_ids=pids)
    if creds and creds.get("password"):
        return creds, "ok"
    if allow_elevation:
        elevated = scan_with_elevation(result_file)
        if elevated and elevated.get("password"):
            return elevated, "ok_elevated"
        if denied:
            return None, "دسترسی خواندن حافظهٔ محک رد شد (پنجرهٔ مجوز ادمین ویندوز UAC تأیید نشد)."
    return None, "رشتهٔ اتصال SQL در حافظهٔ محک پیدا نشد. مطمئن شوید داخل نرم‌افزار محک وارد صفحهٔ اصلی و یک سال مالی شده‌اید."
