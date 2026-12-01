# =============================================================================
# FILE: speaker_hub.py
# MÔ TẢ: Trạm Phát Loa Trung Tâm (Central Speaker Hub - Mặc định tại Phòng 2).
#        Nhận tín hiệu gọi số từ tất cả các phòng siêu âm (Phòng 1..5) qua 2 kênh:
#          1. LAN UDP Broadcast (Port 50505 - Độ trễ < 2ms, chạy được cả khi mất Internet)
#          2. Cloud Firestore Multi-Room Listener (autoq_queues/room_1..5 - Độ trễ < 100ms)
#        Tích hợp bộ lọc chống đọc lặp (Deduplicator) và Cold-Start Suppression.
# =============================================================================

import json
import time
import uuid
import socket
import threading
from datetime import datetime
from PySide6.QtCore import QObject, Signal

import firestore_queue
from firestore_client import (
    _log,
    firestore_list,
    firestore_get_status,
    firestore_patch_fields,
    doc_to_dict,
    doc_id_from_name,
    is_quota_exceeded,
)

UDP_PORT = 50505
DEFAULT_SPEAKER_HUB_IP = "172.16.101.52"
HOSPITAL_SUBNET_BROADCAST = "172.16.255.255"
HOSPITAL_GATEWAY_IP = "172.16.100.1"
SPEAKER_SIGNAL_PATH = "autoq_queues/speaker_signal"
SPEAKER_SIGNAL_POLL_SEC = 2.5
SPEAKER_MODE_HUB = "hub"        # Máy Trạm Phát Loa Trung Tâm (Mặc định cho Phòng Siêu Âm 2)
SPEAKER_MODE_CLIENT = "client"  # Máy Trạm Phòng Khám Phụ (Gửi tín hiệu về Phòng Siêu Âm 2, tắt loa tại chỗ)
SPEAKER_MODE_LOCAL = "local"    # Chỉ phát loa riêng của phòng hiện tại

_cached_cloud_hub_ip: str = ""
_cloud_hub_ip_lock = threading.Lock()

# Danh mục toàn bộ 10 phòng khám / phòng chức năng trong hệ thống AUTOQ
ROOM_DEFINITIONS: dict[str, dict[str, str]] = {
    "1": {
        "id": "1",
        "code": "SA1",
        "display_name": "PHÒNG SIÊU ÂM 1",
        "short_name": "Phòng SA 1",
        "combo_label": "1 — Phòng Siêu Âm 1",
        "spoken": "phòng siêu âm 1",
        "offline_mp3": "vao_phong_sa_1.mp3",
    },
    "2": {
        "id": "2",
        "code": "SA2",
        "display_name": "PHÒNG SIÊU ÂM 2",
        "short_name": "Phòng SA 2",
        "combo_label": "2 — Phòng Siêu Âm 2 (Trạm Loa Trung Tâm)",
        "spoken": "phòng siêu âm 2",
        "offline_mp3": "vao_phong_sa_2.mp3",
    },
    "3": {
        "id": "3",
        "code": "SA3",
        "display_name": "PHÒNG SIÊU ÂM 3",
        "short_name": "Phòng SA 3",
        "combo_label": "3 — Phòng Siêu Âm 3",
        "spoken": "phòng siêu âm 3",
        "offline_mp3": "vao_phong_sa_3.mp3",
    },
    "4": {
        "id": "4",
        "code": "SA4",
        "display_name": "PHÒNG SIÊU ÂM 4",
        "short_name": "Phòng SA 4",
        "combo_label": "4 — Phòng Siêu Âm 4",
        "spoken": "phòng siêu âm 4",
        "offline_mp3": "vao_phong_sa_4.mp3",
    },
    "5": {
        "id": "5",
        "code": "SA5",
        "display_name": "PHÒNG SIÊU ÂM 5",
        "short_name": "Phòng SA 5",
        "combo_label": "5 — Phòng Siêu Âm 5",
        "spoken": "phòng siêu âm 5",
        "offline_mp3": "vao_phong_sa_5.mp3",
    },
    "tmh": {
        "id": "tmh",
        "code": "TMH",
        "display_name": "PHÒNG NỘI SOI TAI MŨI HỌNG",
        "short_name": "Nội Soi TMH",
        "combo_label": "TMH — Phòng Nội Soi Tai Mũi Họng (TMH)",
        "spoken": "phòng nội soi tai mũi họng",
        "offline_mp3": "vao_phong_tmh.mp3",
    },
    "nsth": {
        "id": "nsth",
        "code": "NSTH",
        "display_name": "PHÒNG NỘI SOI TIÊU HÓA",
        "short_name": "Nội Soi Tiêu Hóa",
        "combo_label": "NSTH — Phòng Nội Soi Tiêu Hóa",
        "spoken": "phòng nội soi tiêu hóa",
        "offline_mp3": "vao_phong_nsth.mp3",
    },
    "dtd": {
        "id": "dtd",
        "code": "ĐTĐ",
        "display_name": "PHÒNG ĐIỆN TÂM ĐỒ",
        "short_name": "Điện Tâm Đồ",
        "combo_label": "ĐTĐ — Phòng Điện Tâm Đồ",
        "spoken": "phòng điện tâm đồ",
        "offline_mp3": "vao_phong_dtd.mp3",
    },
    "dnd": {
        "id": "dnd",
        "code": "ĐNĐ",
        "display_name": "PHÒNG ĐIỆN NÃO ĐỒ",
        "short_name": "Điện Não Đồ",
        "combo_label": "ĐNĐ — Phòng Điện Não Đồ",
        "spoken": "phòng điện não đồ",
        "offline_mp3": "vao_phong_dnd.mp3",
    },
    "lhn": {
        "id": "lhn",
        "code": "LHN",
        "display_name": "PHÒNG ĐO LƯU HUYẾT NÃO",
        "short_name": "Đo Lưu Huyết Não",
        "combo_label": "LHN — Phòng Đo Lưu Huyết Não",
        "spoken": "phòng đo lưu huyết não",
        "offline_mp3": "vao_phong_lhn.mp3",
    },
    "cnhh": {
        "id": "cnhh",
        "code": "CNHH",
        "display_name": "PHÒNG ĐO CHỨC NĂNG HÔ HẤP",
        "short_name": "Đo CN Hô Hấp",
        "combo_label": "CNHH — Phòng Đo Chức Năng Hô Hấp",
        "spoken": "phòng đo chức năng hô hấp",
        "offline_mp3": "vao_phong_cnhh.mp3",
    },
}

ALL_ROOM_IDS: list[str] = list(ROOM_DEFINITIONS.keys())


def get_room_display_name(room_id: str) -> str:
    """Trả về tên hiển thị đầy đủ in hoa của phòng (VD: 'PHÒNG NỘI SOI TAI MŨI HỌNG')."""
    rid = str(room_id).strip().lower()
    info = ROOM_DEFINITIONS.get(rid)
    if info:
        return info["display_name"]
    return f"PHÒNG SIÊU ÂM {room_id}"


def get_room_short_name(room_id: str) -> str:
    """Trả về tên ngắn gọn của phòng dùng cho bảng thống kê Admin & Banner."""
    rid = str(room_id).strip().lower()
    info = ROOM_DEFINITIONS.get(rid)
    if info:
        return info["short_name"]
    return f"Phòng {room_id}"


def get_default_speaker_mode(room_number: str) -> str:
    """Mặc định Phòng Siêu Âm 2 là Trạm Phát Loa Trung Tâm ('hub'),
    tất cả các phòng khác (Siêu âm 1, 3, 4, 5, TMH, Điện tâm đồ, Điện não đồ,
    Lưu huyết não, Chức năng hô hấp) là máy trạm gửi tín hiệu về Phòng 2 ('client').
    """
    return SPEAKER_MODE_HUB if str(room_number).strip().lower() == "2" else SPEAKER_MODE_CLIENT


def get_local_lan_ip() -> str:
    """Lấy địa chỉ IP LAN hiện tại của máy tính này để hiển thị cấu hình / tự đăng ký Trạm Loa Hub."""
    ip = ""
    for probe_ip in ("8.8.8.8", HOSPITAL_GATEWAY_IP):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.3)
            sock.connect((probe_ip, 80))
            ip = sock.getsockname()[0]
            sock.close()
            if ip and not ip.startswith("127."):
                return ip
        except Exception:
            ip = ""
    if not ip or ip.startswith("127."):
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = ""
    if not ip or ip.startswith("127."):
        return ""
    return ip


def discover_hub_ip_from_cloud() -> str:
    """Đọc IP của Máy Trạm Loa Trung Tâm (Phòng 2) đã tự đăng ký trên Firestore speaker_signal."""
    global _cached_cloud_hub_ip
    status, data = firestore_get_status(SPEAKER_SIGNAL_PATH)
    if status == "ok" and isinstance(data, dict):
        ip = str(data.get("hub_ip", "")).strip()
        if ip and not ip.startswith("127."):
            with _cloud_hub_ip_lock:
                _cached_cloud_hub_ip = ip
            return ip
    with _cloud_hub_ip_lock:
        return _cached_cloud_hub_ip


def publish_speaker_signal(
    room_number: str,
    room_name: str,
    stt: str,
    event_id: str = "",
) -> bool:
    """Ghi tín hiệu gọi loa vào duy nhất 1 document Firestore (`autoq_queues/speaker_signal`)
    bằng updateMask.fieldPaths (mỗi phòng giữ field `r_<room_id>` riêng để không giẫm chân nhau).
    """
    stt_str = str(stt).strip()
    if not stt_str or stt_str == "000" or stt_str == "CC":
        return False

    r_id = str(room_number).strip().lower()
    ev_id = str(event_id or "").strip() or f"{r_id}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:4]}"
    now_ts = time.time()
    today_str = datetime.now().strftime("%Y-%m-%d")

    field_payload = {
        f"r_{r_id}": {
            "room": r_id,
            "room_name": str(room_name).strip() or get_room_display_name(r_id),
            "stt": stt_str,
            "event_id": ev_id,
            "ts": now_ts,
            "date": today_str,
        }
    }
    return firestore_patch_fields(SPEAKER_SIGNAL_PATH, field_payload)


def broadcast_speaker_event(
    room_number: str,
    room_name: str,
    stt: str,
    hub_ip: str = "",
    publish_cloud: bool = True,
) -> str:
    """Phát gói tin UDP Broadcast/Unicast xuyên VLAN (và localhost) kèm ghi nhận 1-Doc Signal
    trên Cloud Firestore để báo cho Máy Trạm Phát Loa Trung Tâm (Phòng Siêu Âm 2) đọc loa tức thì.
    """
    stt_str = str(stt).strip()
    if not stt_str or stt_str == "000" or stt_str == "CC":
        return ""

    r_id = str(room_number).strip().lower()
    r_name = str(room_name).strip() or get_room_display_name(r_id)
    event_id = f"{r_id}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:4]}"

    payload = json.dumps({
        "type": "AUTOQ_CALL",
        "room": r_id,
        "room_name": r_name,
        "stt": stt_str,
        "event_id": event_id,
        "ts": time.time(),
    }, ensure_ascii=False).encode("utf-8")

    targets: list[str] = ["255.255.255.255", HOSPITAL_SUBNET_BROADCAST, "127.0.0.1"]
    explicit_ips = [
        raw_ip.strip()
        for raw_ip in str(hub_ip or "").replace(";", ",").split(",")
        if raw_ip.strip()
    ]
    if explicit_ips:
        for candidate in explicit_ips:
            if candidate not in targets:
                targets.append(candidate)
    elif DEFAULT_SPEAKER_HUB_IP not in targets:
        targets.append(DEFAULT_SPEAKER_HUB_IP)

    with _cloud_hub_ip_lock:
        cloud_ip = _cached_cloud_hub_ip
    if cloud_ip and cloud_ip not in targets:
        targets.append(cloud_ip)

    def _send():
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(0.2)
            for target_ip in targets:
                try:
                    sock.sendto(payload, (target_ip, UDP_PORT))
                except Exception:
                    pass
            sock.close()
        except Exception as e:
            _log(f"[SpeakerHub] Lỗi gửi UDP Broadcast/Unicast: {e}")

        if publish_cloud:
            try:
                publish_speaker_signal(r_id, r_name, stt_str, event_id=event_id)
            except Exception as e:
                _log(f"[SpeakerHub] Lỗi gửi 1-Doc Signal lên Firestore: {e}")

    threading.Thread(target=_send, daemon=True).start()
    return event_id


class CentralSpeakerHub(QObject):
    """Dịch vụ chạy trên Máy Trạm Phát Loa Trung Tâm (Phòng 2):
    Lắng nghe lệnh gọi số của cả 5 phòng siêu âm qua UDP LAN + Cloud Firestore
    và điều phối phát loa qua TTSService.
    """

    # Signal chuyển về Main UI Thread: (room_number, room_name, stt_str)
    remote_call_received = Signal(str, str, str)

    def __init__(self, tts_service, parent=None, local_room: str = "2"):
        super().__init__(parent)
        self.tts = tts_service
        self.local_room = str(local_room).strip()
        self._running = False
        self._udp_sock = None
        self._firestore_watch = None

        # Lưu vết chữ ký trạng thái của từng phòng trên Firestore để tránh đọc số cũ lúc mới mở app
        self._room_signatures: dict[str, str] = {}
        self._initial_sync_done: set[str] = set()
        self._room_signal_ids: dict[str, str] = {}
        self._signal_cold_start_done: bool = False

        # Bộ lọc chống đọc trùng giữa UDP (<2ms), Local Click (0ms) và Firestore 1-Doc Signal (~2.5s)
        # Key: (room_str, stt_int) -> timestamp phát gần nhất
        self._recent_calls: dict[tuple[str, int], float] = {}
        self._seen_event_ids: set[str] = set()
        self._seen_event_order: list[str] = []
        self._dedup_lock = threading.Lock()

        self.remote_call_received.connect(self._on_remote_call_ui)

    def set_local_room(self, room_number: str):
        """Ghi nhận mã phòng của chính máy Trạm Loa Trung Tâm để bỏ qua vọng ngược từ Firestore."""
        self.local_room = str(room_number).strip().lower()

    # ─── QUẢN LÝ VÒNG ĐỜI HUB ────────────────────────────────────────────────

    def start_hub(self):
        """Khởi động Trạm Phát Loa Trung Tâm (lắng nghe toàn bộ 11 phòng khám/thăm dò chức năng)."""
        if self._running:
            return
        self._running = True
        self._room_signatures.clear()
        self._initial_sync_done.clear()
        self._room_signal_ids.clear()
        self._signal_cold_start_done = False
        with self._dedup_lock:
            self._seen_event_ids.clear()
            self._seen_event_order.clear()

        # 0. Tự động đăng ký IP LAN của máy Hub lên Firestore để các máy phòng khác có thể gửi Unicast xuyên VLAN
        def _register_hub_ip():
            try:
                lan_ip = get_local_lan_ip()
                if lan_ip:
                    firestore_patch_fields(
                        SPEAKER_SIGNAL_PATH,
                        {"hub_ip": lan_ip, "hub_updated_at": time.time()},
                    )
            except Exception:
                pass

        threading.Thread(target=_register_hub_ip, daemon=True).start()

        # 1. Khởi động UDP Listener Thread (nhận tín hiệu LAN < 2ms)
        threading.Thread(target=self._udp_listener_loop, daemon=True).start()

        # 2. Khởi động Firestore 1-Doc Signal Watcher (2.5s/lần) & gRPC Stream nếu có
        threading.Thread(target=self._firestore_multi_room_loop, daemon=True).start()

        _log(f"[SpeakerHub] Đã kích hoạt Trạm Phát Loa Trung Tâm (Lắng nghe {len(ALL_ROOM_IDS)} phòng khám & chức năng)")

    def stop_hub(self):
        """Dừng Trạm Phát Loa Trung Tâm."""
        self._running = False
        if self._udp_sock:
            try:
                self._udp_sock.close()
            except Exception:
                pass
            self._udp_sock = None

        if self._firestore_watch:
            try:
                self._firestore_watch.unsubscribe()
            except Exception:
                pass
            self._firestore_watch = None

    # ─── KHỬ TRÙNG LẶP & KÍCH HOẠT ĐỌC LOA ───────────────────────────────────

    def _record_event_id_if_new(self, event_id: str) -> bool:
        """Ghi nhận `event_id` mới dưới lock chống đọc lặp. Trả về False nếu đã xử lý trước đó."""
        ev = str(event_id or "").strip()
        if not ev:
            return True
        with self._dedup_lock:
            if ev in self._seen_event_ids:
                return False
            self._seen_event_ids.add(ev)
            self._seen_event_order.append(ev)
            if len(self._seen_event_order) > 500:
                oldest = self._seen_event_order.pop(0)
                self._seen_event_ids.discard(oldest)
            return True

    def mark_and_should_announce(self, room_number: str, stt: str, cooldown_sec: float = 1.8) -> bool:
        """Kiểm tra xem lượt gọi (room_number, stt) đã vừa được kích hoạt trong khoảng
        `cooldown_sec` gần đây chưa (tránh việc UDP và Firestore kích hoạt trùng nhau).
        """
        r_str = str(room_number).strip().lower()
        try:
            num_int = int(str(stt).strip())
        except ValueError:
            return False

        now = time.time()
        key = (r_str, num_int)
        with self._dedup_lock:
            last_ts = self._recent_calls.get(key, 0.0)
            if now - last_ts < cooldown_sec:
                return False
            self._recent_calls[key] = now
            return True

    def trigger_announcement(
        self,
        room_number: str,
        room_name: str,
        stt: str,
        cooldown_sec: float = 1.8,
        event_id: str = "",
    ):
        """Gọi trực tiếp từ UI hoặc từ sự kiện nhận được để phát loa (có khử trùng lặp)."""
        if event_id and not self._record_event_id_if_new(event_id):
            return
        r_str = str(room_number).strip().lower()
        r_name = str(room_name).strip() or get_room_display_name(r_str)
        if self.mark_and_should_announce(r_str, stt, cooldown_sec=cooldown_sec):
            self.remote_call_received.emit(r_str, r_name, str(stt).strip())

    def _on_remote_call_ui(self, room_number: str, room_name: str, stt: str):
        """Thực thi trên Main UI Thread: Đẩy vào hàng đợi FIFO của TTSService."""
        self.tts.announce_patient(stt=stt, room_name=room_name, room_number=room_number)

    # ─── KÊNH 1: LAN UDP BROADCAST LISTENER (< 2ms) ──────────────────────────

    def _udp_listener_loop(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", UDP_PORT))
            sock.settimeout(1.0)
            self._udp_sock = sock
        except Exception as e:
            _log(f"[SpeakerHub] Không thể mở cổng UDP {UDP_PORT}: {e}")
            return

        while self._running:
            try:
                data, _addr = sock.recvfrom(2048)
                msg = json.loads(data.decode("utf-8"))
                if msg.get("type") == "AUTOQ_CALL":
                    r_num = str(msg.get("room", "1")).strip().lower()
                    r_name = str(msg.get("room_name", "")).strip() or get_room_display_name(r_num)
                    stt = str(msg.get("stt", "")).strip()
                    event_id = str(msg.get("event_id", "")).strip()
                    if stt and stt != "000" and stt != "CC":
                        # Cho phép gọi lại liên tiếp cách nhau >= 0.8s qua UDP
                        self.trigger_announcement(
                            r_num, r_name, stt, cooldown_sec=0.8, event_id=event_id
                        )
            except socket.timeout:
                continue
            except Exception:
                if not self._running:
                    break

    # ─── KÊNH 2: CLOUD FIRESTORE MULTI-ROOM WATCHER (10 PHÒNG) ───────────────

    def _fetch_all_rooms_rest(self) -> dict[str, dict]:
        """Lấy dữ liệu toàn bộ 10 phòng khám chỉ bằng 1 HTTP GET duy nhất tới collection `autoq_queues`."""
        result: dict[str, dict] = {}
        docs = firestore_list("autoq_queues", page_size=30)
        for raw_doc in docs:
            doc_id = doc_id_from_name(raw_doc)  # VD: "room_1" .. "room_5", "room_tmh", ...
            if doc_id.startswith("room_"):
                r_str = doc_id.replace("room_", "").strip().lower()
                if r_str in ROOM_DEFINITIONS:
                    result[r_str] = doc_to_dict(raw_doc)
        return result

    def _process_signal_doc(self, sig_data: dict, is_cold_start: bool = False):
        """Xử lý document `autoq_queues/speaker_signal` chứa tín hiệu gọi loa mới nhất của từng phòng."""
        if not isinstance(sig_data, dict):
            return
        today_str = datetime.now().strftime("%Y-%m-%d")
        now_ts = time.time()

        for key, entry in sig_data.items():
            if not str(key).startswith("r_") or not isinstance(entry, dict):
                continue
            r_id = str(entry.get("room") or str(key)[2:]).strip().lower()
            if not r_id:
                continue

            event_id = str(entry.get("event_id", "")).strip()
            if not event_id:
                continue

            if is_cold_start:
                self._room_signal_ids[r_id] = event_id
                with self._dedup_lock:
                    self._seen_event_ids.add(event_id)
                continue

            if self._room_signal_ids.get(r_id) == event_id:
                continue
            self._room_signal_ids[r_id] = event_id

            if r_id == self.local_room:
                continue
            if str(entry.get("date", "")).strip() != today_str:
                continue

            stt = str(entry.get("stt", "")).strip()
            if not stt or stt == "000" or stt == "CC":
                continue

            ev_ts = float(entry.get("ts") or 0.0)
            if ev_ts > 0 and abs(now_ts - ev_ts) > 30.0:
                continue

            room_name = str(entry.get("room_name", "")).strip() or get_room_display_name(r_id)
            self.trigger_announcement(r_id, room_name, stt, cooldown_sec=1.5, event_id=event_id)

    def _firestore_multi_room_loop(self):
        """Lắng nghe thay đổi từ Firestore 1-Doc Signal (`speaker_signal`) mỗi 2.5s + gRPC Stream nếu có."""
        # Bước 1: Cold-start 1-Doc Signal (chỉ đọc 1 document duy nhất, không phát lại số cũ lúc mở app)
        try:
            if not is_quota_exceeded():
                status, init_sig = firestore_get_status(SPEAKER_SIGNAL_PATH)
                if status in ("ok", "not_found"):
                    if isinstance(init_sig, dict):
                        self._process_signal_doc(init_sig, is_cold_start=True)
                    self._signal_cold_start_done = True
        except Exception:
            pass

        # Bước 2: Thử dùng gRPC Stream nếu có cài đặt `google-cloud-firestore`,
        # nếu không có thì chạy chế độ 1-Doc Signal REST Watcher (1 read / 2.5s)
        has_grpc = False
        try:
            from google.cloud import firestore  # type: ignore
            from google.auth.credentials import AnonymousCredentials  # type: ignore
            from firestore_client import FIREBASE_PROJECT
            has_grpc = True
        except ImportError:
            has_grpc = False

        if has_grpc:
            try:
                db = firestore.Client(project=FIREBASE_PROJECT, credentials=AnonymousCredentials())
                col_ref = db.collection("autoq_queues")

                def on_col_snapshot(col_snapshots, changes, read_time):
                    if not self._running:
                        return
                    for change in changes:
                        doc = change.document
                        if not doc.exists:
                            continue
                        doc_id = doc.id
                        if doc_id == "speaker_signal":
                            self._process_signal_doc(doc.to_dict() or {}, is_cold_start=False)
                            continue
                        if not doc_id.startswith("room_"):
                            continue
                        r_str = doc_id.replace("room_", "").strip().lower()
                        data = doc.to_dict() or {}
                        self._process_room_snapshot(r_str, data)

                self._firestore_watch = col_ref.on_snapshot(on_col_snapshot)
                _log("[SpeakerHub] Đã kết nối Firestore gRPC Multi-Room Stream cho tất cả các phòng")

                while self._running:
                    time.sleep(0.3)
                return
            except Exception as e:
                _log(f"[SpeakerHub] Chuyển sang 1-Doc Signal REST Watcher ({e})")

        _log(
            f"[SpeakerHub] Đã kích hoạt Firestore 1-Doc Signal Watcher ({SPEAKER_SIGNAL_POLL_SEC}s/lần, "
            "1 read/lần) + LAN UDP Broadcast/Unicast (< 2ms)"
        )
        sleep_steps = max(1, int(SPEAKER_SIGNAL_POLL_SEC / 0.1))
        while self._running:
            try:
                if not is_quota_exceeded():
                    status, sig_data = firestore_get_status(SPEAKER_SIGNAL_PATH)
                    if status == "not_found":
                        self._signal_cold_start_done = True
                    elif status == "ok" and isinstance(sig_data, dict):
                        if not self._signal_cold_start_done:
                            self._process_signal_doc(sig_data, is_cold_start=True)
                            self._signal_cold_start_done = True
                        else:
                            self._process_signal_doc(sig_data, is_cold_start=False)
            except Exception:
                pass
            for _ in range(sleep_steps):
                if not self._running:
                    break
                time.sleep(0.1)

    def _compute_signature(self, q_data: dict) -> str:
        if not q_data:
            return "EMPTY"
        curr = q_data.get("current_calling")
        if not curr or not isinstance(curr, dict) or not curr.get("stt"):
            return "NONE"
        stt = str(curr.get("stt", "000"))
        called_at = curr.get("called_at", 0)
        recalled_at = curr.get("recalled_at", 0)
        call_cnt = curr.get("call_count", 1)
        return f"{stt}|{called_at}|{recalled_at}|{call_cnt}"

    def _process_room_snapshot(self, room_str: str, q_data: dict):
        """Xử lý dữ liệu mới của một phòng từ Firestore."""
        today_str = datetime.now().strftime("%Y-%m-%d")
        if q_data.get("date") != today_str:
            return

        new_sig = self._compute_signature(q_data)
        old_sig = self._room_signatures.get(room_str)

        # Nếu phòng này chưa qua bước khởi tạo lần đầu -> chỉ lưu signature, không phát loa số cũ
        if room_str not in self._initial_sync_done:
            self._room_signatures[room_str] = new_sig
            self._initial_sync_done.add(room_str)
            return

        if new_sig == old_sig:
            return

        self._room_signatures[room_str] = new_sig

        # Bỏ qua phòng nội bộ của chính máy Hub (vì nút bấm trên Dashboard máy Hub đã kích hoạt loa trực tiếp 0ms)
        if room_str == self.local_room:
            return

        if new_sig in ("EMPTY", "NONE"):
            return

        curr = q_data.get("current_calling") or {}
        stt = str(curr.get("stt", "")).strip()
        if not stt or stt == "000" or stt == "CC":
            return

        # Kiểm tra thời gian gọi: chỉ đọc nếu sự kiện mới diễn ra trong vòng 30 giây gần đây
        event_ts = float(curr.get("recalled_at") or curr.get("called_at") or curr.get("timestamp") or 0)
        if event_ts > 0 and abs(time.time() - event_ts) > 30.0:
            return

        room_name = get_room_display_name(room_str)
        # Dùng cooldown_sec=12.0 cho kênh thụ động Firestore để không bao giờ đọc lặp lại lệnh đã nhận qua UDP (<2ms)
        self.trigger_announcement(room_str, room_name, stt, cooldown_sec=12.0)

