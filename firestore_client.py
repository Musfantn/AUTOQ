# =============================================================================
# FILE: firestore_client.py
# MÔ TẢ: Module dùng chung cho mọi thao tác Firestore REST API.
#        Tập trung cấu hình Firebase, các hàm chuyển đổi dữ liệu,
#        và HTTP helpers để tránh code trùng lặp.
# =============================================================================

import urllib.request
import urllib.parse
import urllib.error
import json
import os
import sys
import re
import time
import threading

# Đảm bảo stdout hỗ trợ UTF-8 trên Windows
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass


# ─── CẤU HÌNH FIREBASE ──────────────────────────────────────────────────────
# Ưu tiên biến môi trường, fallback giá trị mặc định (Web API Key — không phải secret)
FIREBASE_API_KEY = os.environ.get(
    "FIREBASE_API_KEY",
    "AIzaSyCzwZJ_STEXN3bhEUXEDhaeLcjkx5kVvxQ"
)
FIREBASE_PROJECT = os.environ.get("FIREBASE_PROJECT", "tasksched")
FIRESTORE_BASE = (
    f"https://firestore.googleapis.com/v1/projects/"
    f"{FIREBASE_PROJECT}/databases/(default)/documents"
)
TIMEOUT_SECONDS = 10
QUOTA_COOLDOWN_SECONDS = 300.0


class FirestoreError(Exception):
    """Ngoại lệ khi gọi Firestore REST API thất bại (VD: HTTP 429 Quota Exceeded, lỗi mạng)."""

    def __init__(self, message: str, status_code: int | None = None, is_quota: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.is_quota = bool(is_quota)


_quota_lock = threading.Lock()
_quota_blocked_until: float = 0.0
_last_error: FirestoreError | None = None
_quota_logged_until: float = 0.0


# ─── LOGGING & CIRCUIT BREAKER (HTTP 429) ───────────────────────────────────

def _log(msg: str):
    """In ra console an toàn trên mọi hệ điều hành (tránh UnicodeEncodeError)."""
    try:
        print(msg)
    except UnicodeEncodeError:
        print(msg.encode('utf-8', errors='replace').decode('ascii', errors='replace'))


def is_quota_exceeded() -> bool:
    """Trả về True nếu Firestore đang trong thời gian tạm ngưng do HTTP 429 (Quota exceeded)."""
    with _quota_lock:
        return time.monotonic() < _quota_blocked_until


def get_quota_cooldown_remaining() -> int:
    """Số giây còn lại của thời gian tạm ngưng (cooldown) khi vượt hạn mức Firestore."""
    with _quota_lock:
        rem = _quota_blocked_until - time.monotonic()
        return max(0, int(rem))


def get_last_firestore_error() -> FirestoreError | None:
    """Trả về lỗi Firestore gần nhất (hoặc None)."""
    with _quota_lock:
        return _last_error


def reset_quota_backoff() -> None:
    """Đặt lại trạng thái tạm ngưng (chủ yếu dùng trong kiểm thử hoặc khi người dùng thử lại thủ công)."""
    with _quota_lock:
        global _quota_blocked_until, _last_error, _quota_logged_until
        _quota_blocked_until = 0.0
        _last_error = None
        _quota_logged_until = 0.0


def _clear_quota_backoff() -> None:
    """Xóa trạng thái lỗi & cooldown ngay khi có 1 request Firestore thành công."""
    with _quota_lock:
        global _quota_blocked_until, _last_error
        _quota_blocked_until = 0.0
        _last_error = None


def _record_quota_error(context: str) -> FirestoreError:
    """Kích hoạt circuit breaker 5 phút khi gặp HTTP 429 (Quota exceeded)."""
    msg = (
        "Firebase Firestore đã vượt hạn mức miễn phí trong ngày (HTTP 429 - Quota Exceeded). "
        "Hạn mức sẽ tự động đặt lại vào khoảng 14:00–15:00 giờ Việt Nam (00:00 giờ Mỹ)."
    )
    err = FirestoreError(msg, status_code=429, is_quota=True)
    should_log = False
    with _quota_lock:
        global _quota_blocked_until, _last_error, _quota_logged_until
        now = time.monotonic()
        _quota_blocked_until = now + QUOTA_COOLDOWN_SECONDS
        _last_error = err
        if now >= _quota_logged_until:
            _quota_logged_until = now + QUOTA_COOLDOWN_SECONDS
            should_log = True
    if should_log:
        _log(f"[FirestoreClient] 429 Quota exceeded ({context}) — tạm dừng đồng bộ ngầm {int(QUOTA_COOLDOWN_SECONDS)}s.")
    return err


def _record_error(err: FirestoreError) -> FirestoreError:
    with _quota_lock:
        global _last_error
        _last_error = err
    return err


# ─── CHUYỂN ĐỔI DỮ LIỆU: Python ↔ Firestore JSON ──────────────────────────

def py_to_firestore(val):
    """Chuyển đổi dữ liệu Python sang định dạng Field Value của Firestore."""
    if val is None:
        return {"nullValue": None}
    if isinstance(val, bool):
        return {"booleanValue": val}
    if isinstance(val, int):
        return {"integerValue": str(val)}
    if isinstance(val, float):
        return {"doubleValue": val}
    if isinstance(val, str):
        return {"stringValue": val}
    if isinstance(val, list):
        if not val:
            return {"arrayValue": {}}
        return {"arrayValue": {"values": [py_to_firestore(v) for v in val]}}
    if isinstance(val, dict):
        return {"mapValue": {"fields": {k: py_to_firestore(v) for k, v in val.items()}}}
    return {"stringValue": str(val)}


def parse_field(fv: dict):
    """Chuyển đổi Firestore field value sang Python type.
    Hỗ trợ: string, integer, boolean, null, double, map, array, timestamp.
    """
    if not isinstance(fv, dict):
        return None
    if "stringValue"    in fv: return fv["stringValue"]
    if "integerValue"   in fv: return int(fv["integerValue"])
    if "doubleValue"    in fv: return fv["doubleValue"]
    if "booleanValue"   in fv: return fv["booleanValue"]
    if "nullValue"      in fv: return None
    if "timestampValue" in fv: return fv["timestampValue"]
    if "mapValue"       in fv:
        return {k: parse_field(v)
                for k, v in fv["mapValue"].get("fields", {}).items()}
    if "arrayValue"     in fv:
        return [parse_field(v)
                for v in fv["arrayValue"].get("values", [])]
    return None


def doc_to_dict(doc: dict) -> dict:
    """Chuyển toàn bộ fields của một Firestore document thành Python dict."""
    return {k: parse_field(v) for k, v in doc.get("fields", {}).items()}


def doc_id_from_name(doc: dict) -> str:
    """Trích xuất document ID từ trường 'name' đầy đủ của Firestore."""
    return doc.get("name", "").split("/")[-1]


# ─── HTTP HELPERS ────────────────────────────────────────────────────────────

def firestore_get_status(
    path: str,
    bypass_cooldown: bool = False,
    raise_on_error: bool = False,
) -> tuple[str, dict | None]:
    """GET một document và phân biệt rõ trạng thái:
      - ("ok", dict)       : HTTP 200 thành công (dữ liệu đã parse sang Python dict)
      - ("not_found", None): HTTP 404 (tài liệu chưa tồn tại thật sự)
      - ("quota", None)    : HTTP 429 hoặc đang trong thời gian cooldown vượt hạn mức
      - ("error", None)    : Lỗi HTTP khác hoặc lỗi kết nối mạng
    """
    if not bypass_cooldown and is_quota_exceeded():
        err = get_last_firestore_error() or FirestoreError(
            "Firebase Firestore đã vượt hạn mức miễn phí trong ngày (HTTP 429 - Quota Exceeded). "
            "Hạn mức sẽ tự động đặt lại vào khoảng 14:00–15:00 giờ Việt Nam (00:00 giờ Mỹ).",
            status_code=429,
            is_quota=True,
        )
        if raise_on_error:
            raise err
        return ("quota", None)

    url = f"{FIRESTORE_BASE}/{path}?key={FIREBASE_API_KEY}"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
            _clear_quota_backoff()
            return ("ok", doc_to_dict(raw))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            # Tài liệu chưa được khởi tạo trên Firestore (bình thường với phòng mới)
            return ("not_found", None)
        if e.code == 429:
            err = _record_quota_error(f"GET '{path}'")
            if raise_on_error:
                raise err
            return ("quota", None)
        err = _record_error(FirestoreError(f"HTTP {e.code} khi đọc '{path}': {e.reason}", status_code=e.code))
        _log(f"[FirestoreClient] Lỗi GET '{path}': {e}")
        if raise_on_error:
            raise err
        return ("error", None)
    except Exception as e:
        err = _record_error(FirestoreError(f"Lỗi mạng khi đọc '{path}': {e}"))
        _log(f"[FirestoreClient] Lỗi GET '{path}': {e}")
        if raise_on_error:
            raise err
        return ("error", None)


def firestore_get(
    path: str,
    bypass_cooldown: bool = False,
    raise_on_error: bool = False,
) -> dict | None:
    """GET một document. Trả về raw JSON dict hoặc None nếu lỗi / chưa tồn tại (404)."""
    if not bypass_cooldown and is_quota_exceeded():
        err = get_last_firestore_error() or FirestoreError(
            "Firebase Firestore đã vượt hạn mức miễn phí trong ngày (HTTP 429 - Quota Exceeded). "
            "Hạn mức sẽ tự động đặt lại vào khoảng 14:00–15:00 giờ Việt Nam (00:00 giờ Mỹ).",
            status_code=429,
            is_quota=True,
        )
        if raise_on_error:
            raise err
        return None

    url = f"{FIRESTORE_BASE}/{path}?key={FIREBASE_API_KEY}"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            _clear_quota_backoff()
            return data
    except urllib.error.HTTPError as e:
        if e.code == 404:
            # Tài liệu chưa được khởi tạo trên Firestore (bình thường với phòng mới)
            return None
        if e.code == 429:
            err = _record_quota_error(f"GET '{path}'")
            if raise_on_error:
                raise err
            return None
        err = _record_error(FirestoreError(f"HTTP {e.code} khi đọc '{path}': {e.reason}", status_code=e.code))
        _log(f"[FirestoreClient] Lỗi GET '{path}': {e}")
        if raise_on_error:
            raise err
        return None
    except Exception as e:
        err = _record_error(FirestoreError(f"Lỗi mạng khi đọc '{path}': {e}"))
        _log(f"[FirestoreClient] Lỗi GET '{path}': {e}")
        if raise_on_error:
            raise err
        return None


def firestore_get_parsed(
    path: str,
    bypass_cooldown: bool = False,
    raise_on_error: bool = False,
) -> dict | None:
    """GET một document và parse fields sang Python dict. Trả về None nếu lỗi."""
    raw = firestore_get(path, bypass_cooldown=bypass_cooldown, raise_on_error=raise_on_error)
    if not raw:
        return None
    return doc_to_dict(raw)


def _http_patch(
    url: str,
    data: dict,
    op_label: str,
    bypass_cooldown: bool = False,
    raise_on_error: bool = False,
) -> bool:
    """Thực thi HTTP PATCH lên Firestore REST API với circuit breaker HTTP 429."""
    if not bypass_cooldown and is_quota_exceeded():
        err = get_last_firestore_error() or FirestoreError(
            "Firebase Firestore đã vượt hạn mức miễn phí trong ngày (HTTP 429 - Quota Exceeded). "
            "Hạn mức sẽ tự động đặt lại vào khoảng 14:00–15:00 giờ Việt Nam (00:00 giờ Mỹ).",
            status_code=429,
            is_quota=True,
        )
        if raise_on_error:
            raise err
        return False

    body = json.dumps({
        "fields": {k: py_to_firestore(v) for k, v in data.items()}
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="PATCH"
        )
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            if resp.status in (200, 201):
                _clear_quota_backoff()
                return True
            return False
    except urllib.error.HTTPError as e:
        if e.code == 429:
            err = _record_quota_error(op_label)
            if raise_on_error:
                raise err
            return False
        err = _record_error(FirestoreError(f"HTTP {e.code} khi {op_label}: {e.reason}", status_code=e.code))
        _log(f"[FirestoreClient] Lỗi {op_label}: {e}")
        if raise_on_error:
            raise err
        return False
    except Exception as e:
        err = _record_error(FirestoreError(f"Lỗi mạng khi {op_label}: {e}"))
        _log(f"[FirestoreClient] Lỗi {op_label}: {e}")
        if raise_on_error:
            raise err
        return False


def firestore_set(
    path: str,
    data: dict,
    bypass_cooldown: bool = False,
    raise_on_error: bool = False,
) -> bool:
    """PATCH (upsert toàn bộ) một document với data Python dict. Trả True nếu thành công."""
    url = f"{FIRESTORE_BASE}/{path}?key={FIREBASE_API_KEY}"
    return _http_patch(url, data, f"SET '{path}'", bypass_cooldown=bypass_cooldown, raise_on_error=raise_on_error)


def firestore_patch_fields(
    path: str,
    data: dict,
    bypass_cooldown: bool = False,
    raise_on_error: bool = False,
) -> bool:
    """PATCH cập nhật riêng các field chỉ định (updateMask.fieldPaths) để không ghi đè các field khác."""
    if not data:
        return True
    mask_params = "&".join(
        f"updateMask.fieldPaths={urllib.parse.quote(str(k), safe='')}"
        for k in data.keys()
    )
    url = f"{FIRESTORE_BASE}/{path}?key={FIREBASE_API_KEY}&{mask_params}"
    return _http_patch(url, data, f"PATCH '{path}'", bypass_cooldown=bypass_cooldown, raise_on_error=raise_on_error)


def firestore_list(
    collection: str,
    page_size: int = 100,
    bypass_cooldown: bool = False,
    raise_on_error: bool = False,
) -> list[dict]:
    """Lấy tất cả documents trong một collection. Trả về list raw docs."""
    if not bypass_cooldown and is_quota_exceeded():
        err = get_last_firestore_error() or FirestoreError(
            "Firebase Firestore đã vượt hạn mức miễn phí trong ngày (HTTP 429 - Quota Exceeded). "
            "Hạn mức sẽ tự động đặt lại vào khoảng 14:00–15:00 giờ Việt Nam (00:00 giờ Mỹ).",
            status_code=429,
            is_quota=True,
        )
        if raise_on_error:
            raise err
        return []

    url = f"{FIRESTORE_BASE}/{collection}?key={FIREBASE_API_KEY}&pageSize={page_size}"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            _clear_quota_backoff()
            return data.get("documents", [])
    except urllib.error.HTTPError as e:
        if e.code == 429:
            err = _record_quota_error(f"LIST '{collection}'")
            if raise_on_error:
                raise err
            return []
        err = _record_error(FirestoreError(f"HTTP {e.code} khi liệt kê '{collection}': {e.reason}", status_code=e.code))
        _log(f"[FirestoreClient] Lỗi LIST '{collection}': {e}")
        if raise_on_error:
            raise err
        return []
    except Exception as e:
        err = _record_error(FirestoreError(f"Lỗi mạng khi liệt kê '{collection}': {e}"))
        _log(f"[FirestoreClient] Lỗi LIST '{collection}': {e}")
        if raise_on_error:
            raise err
        return []


# ─── NAME MATCHING HELPER ───────────────────────────────────────────────────

def clean_name(s: str) -> str:
    """Chuẩn hóa tên: bỏ tiền tố BS./TK./KTV., lowercase, gộp khoảng trắng."""
    s = re.sub(r'^(bs\.|tk\.|ktv\.)\s*', '', s.strip().lower())
    return re.sub(r'\s+', ' ', s).strip()


def names_match(a: str, b: str) -> bool:
    """So khớp tên gần đúng (bỏ qua hoa/thường, khoảng trắng thừa, tiền tố)."""
    ca, cb = clean_name(a), clean_name(b)
    return ca == cb or ca in cb or cb in ca


# ─── DATE PARSING HELPER ────────────────────────────────────────────────────

def extract_birth_year(ngay_sinh: str) -> str:
    """Trích xuất năm sinh từ chuỗi ngày sinh (hỗ trợ dd/MM/yyyy và yyyy-MM-dd)."""
    if not ngay_sinh:
        return ""
    ngay_sinh_str = str(ngay_sinh).strip()
    if "/" in ngay_sinh_str:
        return ngay_sinh_str.split("/")[-1]
    if "-" in ngay_sinh_str:
        return ngay_sinh_str.split("-")[0]
    return ngay_sinh_str
