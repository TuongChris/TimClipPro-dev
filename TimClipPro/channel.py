# -*- coding: utf-8 -*-
r"""
channel.py — Đồng bộ toàn bộ video từ kênh YouTube GỐC của bạn về làm kho đối chiếu.

Thiết kế theo đúng các mẹo chuẩn của yt-dlp mà bạn đã nêu, và bổ sung thêm:
  • --download-archive: chạy lại chỉ tải video MỚI, không tải trùng (đồng bộ tăng dần)
  • Đặt tên: "NGÀY ĐĂNG - Tiêu đề [ID].opus" — giữ nguyên tiêu đề trên YouTube,
    kèm ID để định danh bền vững (tiêu đề có thể bị sửa, ID thì không)
  • Nén còn audio mono 16 kHz / 64 kbps: KHÔNG giảm chất lượng đối chiếu
    (đã đo thực nghiệm) nhưng nhẹ hơn video ~100 lần
  • Ghi metadata (id, tiêu đề gốc, ngày đăng, link) vào clips_meta.json để báo cáo
    hiện ĐÚNG TÊN video trên YouTube chứ không phải tên file

Lưu ý: file này chỉ lo phần TẢI VỀ. Việc tạo vân tay vẫn do engine.build_database() làm.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import math
import os
import re
import shutil
import threading
import time
import urllib.parse
import uuid
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable, Mapping, Optional

from clip_metadata import (basename_compatible, extract_youtube_id, filename_fallback_parts,
                           valid_upload_date)
from khoa import KhoaTienTrinh, chu_khoa_dang_giu
import lich_tuan
import youtube_api
import ytdlp_chung
from luu_tru import _thay_the, cap_nhat_json, day_xuong_dia, doc_json_an_toan, khoa_json
from process_runner import IM_LANG_FFMPEG_S, TRAN_FFPROBE_S, chay_lenh_media
from publication_date import epoch_tu_published_at, resolve_publication_date
from tien_do_dong_bo import GD_LUU, GD_NEN, GD_TRICH_XUAT, GD_XAC_MINH, SoDongBo
from truy_cap_youtube import (
    AGE_RESTRICTED,
    INVALID_INPUT,
    LOAI_MAY,
    MEMBERS_ONLY,
    LoiTruyCapYouTube,
    PhienYouTube,
    YoutubeAccessFailure,
    che_bi_mat,
    la_muc_khong_phai_video,
    loi_may,
    ma_tu_url,
)
from ytdlp_chung import (
    PLAYER_CLIENTS_MAC_DINH,
    THONG_BAO_HAI_NGUON_COOKIE,
    BoGhiYtdlp,
    CauHinhMang,
    NhoClientTotNhat,
    chay_kem_duong_lui_cookie,
    co_cookie_tai_khoan,
    giai_thich_loi,
    go_ma_mau,
    thu_tung_client,
)

# Trạng thái tổng của một lượt đồng bộ — giao diện/CLI KHÔNG được báo thành công khi chưa xong hết.
DONG_BO_DAY_DU = "DAY_DU"          # mọi video cần tải đã tải xong
DONG_BO_MOT_PHAN = "MOT_PHAN"      # còn video lỗi (giới hạn tuổi, hội viên, lỗi riêng…) — lượt sau tải tiếp phần thiếu
DONG_BO_BI_CHAN = "BI_CHAN"        # cầu dao mở (bot-check, 429, cookie hỏng, lỗi lặp…) — còn video CHƯA THỬ
DONG_BO_DA_HUY = "DA_HUY"          # người dùng bấm Dừng

# Sổ video bị hạn chế (giới hạn tuổi / chỉ hội viên) của MỘT thư mục kho — RIÊNG với downloaded.txt/clips_meta.json:
# video trong sổ vẫn là CHƯA tải. Lượt sau bỏ qua video đã biết bị hạn chế với CÙNG cách đăng nhập, nên một kênh có
# ≥ NGUONG_MO[AGE_RESTRICTED] video hạn chế liền nhau vẫn tiến tới phần còn lại thay vì lặp đúng chừng ấy lỗi mãi.
# Thử lại khi cách đăng nhập đổi, hoặc khi người dùng yêu cầu (vẫn chịu trần hàng loạt của cầu dao).
TEP_HAN_CHE = "video_han_che.json"

# Ký tự Windows không cho phép đặt trong tên file
RE_XAU = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# Định dạng nén tối ưu cho việc đối chiếu (đã kiểm chứng bằng thực nghiệm)
AUDIO_CODEC = "libopus"
AUDIO_BITRATE = "64k"
AUDIO_RATE = "16000"   # audfprint chỉ dùng tới ~5.5 kHz nên 16 kHz là dư
AUDIO_EXT = "opus"

# Thư mục LÀM VIỆC bên trong kho — không phải clip của kho, mọi bước liệt kê/tạo vân tay
# phải bỏ qua (audit TCP-10). `_tam`: mỗi lượt đồng bộ một thư mục con chứa file tải
# thô và bản đang nén. `_hong`: file nghi hỏng đã được THAY bằng bản tải lại thành công
# — giữ nguyên để đối chiếu, không bao giờ tự xoá.
THU_MUC_TAM = "_tam"
THU_MUC_HONG = "_hong"
DUOI_DANG_NEN = ".dang_nen." + AUDIO_EXT   # vẫn đuôi .opus để FFmpeg chọn đúng muxer
# Bản nén ngắn hơn nguồn quá mức này là bản dở/cắt cụt. Chỉ chặn chiều NGẮN: audio của
# một số video kết thúc sớm hơn hình vài giây là bình thường.
TY_LE_DO_DAI_TOI_THIEU = 0.9
# Hai lần tải độc lập lệch nhau không quá mức này thì coi là CÙNG một độ dài.
DUNG_SAI_TAI_LAI_S = 1.0
HAN_DON_TAM_CU_S = 3 * 24 * 3600            # thư mục tạm của lượt đã chết từ lâu
RE_ID_TEN_FILE = re.compile(r"\[([A-Za-z0-9_-]{6,})\]\.[^.]+$")
# Một kho chỉ có MỘT lượt đồng bộ tại một thời điểm: hai lượt song song tải trùng video
# và lượt sau từng cách ly nhầm bản tốt lượt trước vừa đặt vào (phản biện TCP-10).
TEN_KHOA_DONG_BO = ".dong_bo_kenh.lock"
# Windows chưa bật LongPathsEnabled giới hạn 260 ký tự: tên trong `_hong` dài hơn tên
# gốc nên phải rút gọn trước khi chạm trần.
DO_DAI_DUONG_DAN_TOI_DA = 240


# Đặt file vừa nén / kho vân tay vừa dựng vào chỗ: thử lại ~11 s (0,1 → 2 s) khi file đích bị giữ. Hết lượt thì ném
# lỗi — người gọi tự hoàn nguyên. Một vòng thử lại cho cả dự án (``luu_tru._thay_the``), chỉ khác nhịp chờ.
_dat_vao_kho = functools.partial(_thay_the, cho_dau=0.1, cho_toi_da=2.0)


def _so_duong(x) -> float:
    try:
        gia_tri = float(x)
    except (TypeError, ValueError):
        return 0.0
    return gia_tri if math.isfinite(gia_tri) and gia_tri > 0 else 0.0


RE_TEN_TRONG_HONG = re.compile(r"^\d{6}-\d{6}_(.+)$")


def ten_da_cach_ly(thu_muc_kho: str) -> set:
    """Tên GỐC (đã ``normcase``) của các file đã bị cách ly vào ``_hong/`` — chỉ đọc.

    ``_luu_vao_hong`` đặt tên ``<yymmdd-HHMMSS>_<tên gốc>``, thêm ``_<n>`` trước đuôi khi
    trùng, hoặc rút còn ``<yymmdd-HHMMSS>_<mã video><đuôi>`` khi đường dẫn quá dài.
    """
    ra: set = set()
    try:
        ds = os.listdir(os.path.join(thu_muc_kho, THU_MUC_HONG))
    except OSError:
        return ra
    for ten in ds:
        m = RE_TEN_TRONG_HONG.match(ten)
        if not m:
            continue
        goc = m.group(1)
        ra.add(os.path.normcase(goc))
        than, duoi = os.path.splitext(goc)
        m_trung = re.fullmatch(r"(.*)_\d+", than)
        if m_trung:
            ra.add(os.path.normcase(m_trung.group(1) + duoi))
    return ra


def la_ban_da_cach_ly(ten_file: str, ten_cach_ly: set) -> bool:
    """File tên ``ten_file`` (trong kho) có một bản đã bị cách ly (``ten_da_cach_ly``)?"""
    if os.path.normcase(ten_file) in ten_cach_ly:
        return True
    m = RE_ID_TEN_FILE.search(ten_file)
    return bool(m) and os.path.normcase(
        m.group(1) + os.path.splitext(ten_file)[1]) in ten_cach_ly


NETWORK_TIMEOUT_S = 30

# Danh sách client, hàm dọn mã màu và hàm diễn giải lỗi nay nằm ở `ytdlp_chung` để
# đường quét (engine.py) và đường đồng bộ kênh (file này) dùng CHUNG một bản. Giữ tên
# ở đây làm alias vì mã cũ và test đang tham chiếu qua `channel.*`.
__all__ = [
    "PLAYER_CLIENTS_MAC_DINH", "CauHinhMang", "ChannelSync", "VideoInfo",
    "giai_thich_loi", "go_ma_mau",
]


# D-31: video dài hơn mức này không tải về và không tạo vân tay. Tool tìm clip gốc ngắn; clip nhiều giờ tốn RAM và thời
# gian dựng kho vượt xa giá trị của nó (người dùng chốt 06/11/2026). Không phải lỗi: không vào sổ đã tải, nới ngưỡng là
# lượt sau tải được.
GIAY_CLIP_TOI_DA = 2 * 3600
GIO_CLIP_TOI_DA = GIAY_CLIP_TOI_DA // 3600
# D-34: thư mục kho có file dấu này nhận video tới GIAY_CLIP_TOI_DA_KHO_DAI; kho khác giữ D-31. Dấu nằm ở THƯ MỤC vì đồng
# bộ kênh chỉ biết thư mục, có thể chạy trước khi kho được đăng ký.
TEP_KHO_VIDEO_DAI = ".kho_video_dai"
GIAY_CLIP_TOI_DA_KHO_DAI = 13 * 3600
# Mỗi ô bảng hash 32 bit chia cho mốc thời gian và mã clip. 16 bit: mốc cuộn sau 25,4 phút, 65.535 clip. 21 bit: mốc
# cuộn sau 13,5 giờ, 2.047 clip. Bit đổi thì phải dựng lại kho.
MAXTIMEBITS_MAC_DINH = 16
MAXTIMEBITS_KHO_DAI = 21
# File nhỏ hơn chừng này chắc chắn ngắn hơn ngưỡng (2 giờ thì dưới 17 kbps): khỏi chạy ffprobe hàng trăm lần.
BYTE_CHAC_CHAN_NGAN = 15 * 10**6


@dataclass
class VideoInfo:
    id: str
    title: str
    upload_date: str           # ngày đăng CHÍNH TẮC dạng YYYYMMDD (xem publication_date)
    duration: float
    url: str
    publication_source: str = ""   # trường metadata đã sinh ra ngày trên
    # Ngày NGUYÊN BẢN ``upload_date`` của yt-dlp (không quy đổi múi giờ) cho báo cáo V2. Chỉ
    # lưu thêm cạnh ``upload_date`` — không thay tên file, mã lưu trữ hay khoá vân tay.
    upload_date_raw: str = ""


def do_dai_media(path: str) -> float | None:
    """Độ dài thật của file media, đo bằng ffprobe. Không đo được thì trả None.

    Cần trường này vì `duration` của yt-dlp là `lengthSeconds` của YouTube — một số
    nguyên ĐÃ LÀM TRÒN. Đo trên 60 clip kho SML: 58/60 khớp đúng `round(media)`, và
    ở 55% số clip nó cao hơn `floor(media)` một giây. Trình phát thì cắt phần lẻ,
    nên hiển thị theo số nguyên đó sẽ dư 1 giây ở hơn nửa số clip.

    File đã nén vẫn giữ được độ dài rất sát bản gốc: `.opus` của 3ixKzIN0et0 dài
    675,858 giây, còn `video.duration` trên chính trang YouTube là 675,861 giây.
    """
    try:
        # Trần tổng riêng cho FFprobe: treo thì coi như không đo được (audit TCP-15).
        r = chay_lenh_media(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            tran_tong_s=TRAN_FFPROBE_S,
        )
        if r.timed_out:
            return None
        gia_tri = float(r.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001 — thiếu thời lượng chính xác không được làm hỏng sync
        return None
    return gia_tri if math.isfinite(gia_tri) and gia_tri > 0 else None


# Lệnh ffprobe đọc MỌI luồng tiếng: chỉ số, mốc bắt đầu, độ dài và thẻ DURATION (mkv/webm
# không ghi `duration` của luồng — ffprobe báo "N/A" — mà để ở thẻ).
LENH_FFPROBE_LUONG_TIENG = ["ffprobe", "-v", "error", "-select_streams", "a",
                            "-show_entries",
                            "stream=index,start_time,duration:stream_tags=DURATION",
                            "-of", "json"]


def _giay(gia_tri) -> Optional[float]:
    """Số giây từ "12.5" hoặc thẻ "HH:MM:SS.fffffffff"; không đọc được → None."""
    if gia_tri is None:
        return None
    try:
        chuoi = str(gia_tri).strip()
        if ":" in chuoi:
            gio, phut, giay = chuoi.split(":")
            so = int(gio) * 3600 + int(phut) * 60 + float(giay)
        else:
            so = float(chuoi)
    except ValueError:
        return None
    return so if math.isfinite(so) else None


def doc_moc_het_tieng(json_ffprobe: str) -> Optional[float]:
    """Mốc KẾT THÚC (giây, trên trục thời gian của file) của luồng tiếng DUY NHẤT, từ output
    ``LENH_FFPROBE_LUONG_TIENG``. ``None`` khi không đọc được hoặc file có NHIỀU luồng
    tiếng: luồng đầu kết thúc sớm không có nghĩa là phần sau không còn tiếng (phản biện
    vòng 3). Mốc kết thúc = ``start_time`` + độ dài — luồng bắt đầu trễ kết thúc muộn hơn.
    """
    try:
        du_lieu = json.loads(json_ffprobe or "{}")
    except ValueError:
        return None
    luong = {s.get("index"): s for s in (du_lieu.get("streams") or [])
             if isinstance(s, dict)}
    if len(luong) != 1:
        return None
    s = next(iter(luong.values()))
    the = s.get("tags") or {}
    dai = _giay(s.get("duration"))
    if dai is None:
        dai = _giay(the.get("DURATION") or the.get("duration"))
    if dai is None or dai <= 0:
        return None
    bat_dau = max(0.0, _giay(s.get("start_time")) or 0.0)
    return bat_dau + dai


def la_kho_video_dai(thu_muc: str) -> bool:
    return os.path.isfile(os.path.join(thu_muc, TEP_KHO_VIDEO_DAI))


def dat_kho_video_dai(thu_muc: str, bat: bool) -> None:
    dau = os.path.join(thu_muc, TEP_KHO_VIDEO_DAI)
    if bat:
        with open(dau, "a", encoding="utf-8"):
            pass
    elif os.path.exists(dau):
        os.remove(dau)


def tran_clip_giay(thu_muc: str) -> int:
    return GIAY_CLIP_TOI_DA_KHO_DAI if la_kho_video_dai(thu_muc) else GIAY_CLIP_TOI_DA


def dang_dong_bo_khac(thu_muc: str) -> str:
    """Tiến trình KHÁC (``cli.py kenh``, cửa sổ Tool khác) đang đồng bộ kênh vào ``thu_muc``: thông tin chủ khoá; "" nếu
    không. Chỉ HỎI, không giữ khoá — lượt đồng bộ vẫn có thể bắt đầu ngay sau đó. Lượt của chính tiến trình này (làn
    đồng bộ D-29 của giao diện) không tính: giao diện biết nó qua sổ tác vụ nền."""
    if not thu_muc:
        return ""
    chu = chu_khoa_dang_giu(os.path.join(thu_muc, TEN_KHOA_DONG_BO))
    return "" if chu.startswith(f"PID: {os.getpid()}\n") else chu


# Thời lượng đã đo theo (đường dẫn, cỡ, mtime_ns): file không đổi thì không ffprobe lại — cảnh báo «clip chưa có vân
# tay» gọi hàm này trong lượt vẽ trang, mỗi 5 phút (review đêm 24/11). Không đo được (None) thì không nhớ.
_DO_DAI_DA_DO: dict = {}


def loc_file_qua_dai(paths: Iterable[str], tran_giay: int = GIAY_CLIP_TOI_DA) -> set:
    """Các file dài hơn ``tran_giay``. Không đo được thời lượng thì coi là không quá dài."""
    def khoa_neu_lon(path: str):
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (path, st.st_size, st.st_mtime_ns) if st.st_size >= BYTE_CHAC_CHAN_NGAN else None

    lon = {p: k for p in paths if (k := khoa_neu_lon(p))}
    can_do = [p for p, k in lon.items() if k not in _DO_DAI_DA_DO]
    with ThreadPoolExecutor(max_workers=8) as nhom:
        moi_do = dict(zip(can_do, nhom.map(do_dai_media, can_do)))
    if len(_DO_DAI_DA_DO) > 50_000:
        _DO_DAI_DA_DO.clear()
    _DO_DAI_DA_DO.update({lon[p]: giay for p, giay in moi_do.items() if giay})
    # `round`: thời lượng YouTube ở bước đồng bộ đã làm tròn, file đúng 2 giờ đo được 7200,4 giây vẫn phải qua.
    return {p for p, k in lon.items() if (giay := _DO_DAI_DA_DO.get(k) or moi_do.get(p)) and round(giay) > tran_giay}


def do_dai_luong_tieng(path: str) -> Optional[float]:
    """Mốc kết thúc của luồng tiếng duy nhất (``doc_moc_het_tieng``); không đo được → None.

    ``do_dai_media`` đo luồng DÀI NHẤT: nguồn tải bằng client ``android`` là video tiến
    trình, hình dài hơn tiếng thì nó báo độ dài của hình (phản biện vòng 3).
    """
    try:
        r = chay_lenh_media([*LENH_FFPROBE_LUONG_TIENG, path], tran_tong_s=TRAN_FFPROBE_S)
        if r.timed_out or r.returncode != 0:
            return None
    except Exception:  # noqa: BLE001
        return None
    return doc_moc_het_tieng(r.stdout)


class DaHuyDongBo(RuntimeError):
    """Người dùng bấm Dừng trong lúc đang tải/nén — dừng cả lượt, không phải lỗi video."""


@dataclass
class _ViecVideo:
    """Một video trong đường ống tải → nén (D-35). ``tai_xong`` báo cho vòng chính được tải video kế tiếp."""
    v: VideoInfo
    tai_xong: threading.Event = field(default_factory=threading.Event)
    tuong_lai: Optional[Future] = None
    giu_cong_nen: bool = False


@contextlib.contextmanager
def _huy_khi_ra_giua_chung(cs: "ChannelSync", dang: deque):
    """Vòng chính chết giữa chừng (Ctrl+C ở CLI): huỷ các video còn dở, nếu không lượt chờ chúng chạy hết và video đang
    chờ cổng nén thì chờ mãi vì không còn ai nhả cổng. Không xét ``dang``: video cuối có thể đã rời hàng mà vẫn đang nén."""
    try:
        yield
    except BaseException:
        cs._huy_luot_sync.dat()
        raise


class _CoHuyTuHam:
    """Bọc ``cancel_check()`` thành đối tượng có ``is_set()`` cho helper process."""

    def __init__(self, ham: Optional[Callable[[], bool]]):
        self._ham = ham
        self._da_dat = threading.Event()

    def dat(self) -> None:
        self._da_dat.set()

    def is_set(self) -> bool:
        return self._da_dat.is_set() or bool(self._ham and self._ham())


def lam_sach_ten(s: str, max_len: int = 80) -> str:
    """Bỏ ký tự Windows cấm, cắt bớt tên quá dài (tránh lỗi đường dẫn > 260 ký tự)."""
    s = RE_XAU.sub("_", s or "").strip().rstrip(". ")
    s = re.sub(r"\s+", " ", s)
    return s[:max_len].rstrip(". ") or "khong_ten"


# Gốc kênh CHƯA chỉ tab: đường dẫn kết thúc ở `@tên`, `channel/UC…` hoặc kiểu cũ `user/…`, `c/…` (cho phép `/` cuối).
_RE_GOC_KENH = re.compile(r"/(?:@[^/]+|(?:channel|c|user)/[^/]+)/?$")


def _tro_toi_tab_videos(url: str) -> str:
    """Link gốc kênh → tab Videos; link đã chỉ tab (`/shorts`, `/streams`…) hay playlist giữ nguyên.

    `/channel/UC…` thiếu `/videos` làm yt-dlp trả các TAB (Videos/Shorts/Live) mang id KÊNH thay vì
    danh sách video (Tier 2) — cùng luật cho link `@tên`. Chỉ xét ĐƯỜNG DẪN: trước đây gắn `/videos`
    vào cuối cả chuỗi nên `…/shorts` thành `…/shorts/videos` (không tồn tại) và link chia sẻ
    `@tên?si=…` thành `@tên?si=…/videos` (audit D-19).
    """
    phan = urllib.parse.urlsplit(url)
    if not _RE_GOC_KENH.search(phan.path):
        return url
    return urllib.parse.urlunsplit(phan._replace(path=phan.path.rstrip("/") + "/videos"))


def ngay_dang_tu_info(info: Mapping | None) -> str:
    """Ngày đăng chính tắc (``YYYYMMDD``) từ info của yt-dlp.

    Uỷ quyền cho :mod:`publication_date` để cả dự án dùng chung một quy tắc.
    Trước đây hàm này ưu tiên ``upload_date`` — mà đó là ngày theo lịch **UTC**,
    lệch một ngày so với ngày người dùng Việt Nam nhìn thấy đối với video phát
    hành từ 17:00 UTC trở đi. Nay ưu tiên trường có thời điểm chính xác
    (``release_timestamp``/``timestamp``) vì chỉ nó mới quy đổi được múi giờ.
    """
    return resolve_publication_date(info or {}).yyyymmdd


def bo_sung_video_info(v: VideoInfo, info: Mapping | None) -> VideoInfo:
    """Trả về VideoInfo đã điền bằng metadata THẬT từ yt-dlp.

    Chỉ ghi đè khi giá trị mới thực sự có; không bao giờ thay dữ liệu tốt bằng rỗng.
    """
    info = info or {}
    ket_qua = resolve_publication_date(info)
    try:
        thoi_luong = float(info.get("duration") or 0)
    except (TypeError, ValueError):
        thoi_luong = 0.0
    return VideoInfo(
        id=str(info.get("id") or v.id),
        title=str(info.get("title") or v.title),
        upload_date=ket_qua.yyyymmdd or v.upload_date,
        duration=thoi_luong if thoi_luong > 0 else v.duration,
        url=v.url,
        publication_source=ket_qua.source_field or v.publication_source,
        # Đọc TRƯỚC resolver: đúng chuỗi yt-dlp trả, không đoán từ timestamp hay tên file.
        upload_date_raw=valid_upload_date(str(info.get("upload_date") or ""))
        or v.upload_date_raw,
    )


def info_tu_api(video: Mapping) -> dict:
    """Dict chuẩn của ``youtube_api.lay_video`` -> dạng ``info`` yt-dlp cho các đường đọc info cũ (D-51).

    Ngày quy đổi giờ VN vẫn qua resolver cũ: ``release_timestamp`` = ``actualStartTime`` (nếu có), ``timestamp`` =
    ``publishedAt``. Không có ``upload_date``: ``upload_date_raw`` chỉ mang ngày yt-dlp nguyên văn.
    """
    info = dict(video)
    for khoa, nguon in (("timestamp", "published_at"), ("release_timestamp", "actual_start_time")):
        so = epoch_tu_published_at(video.get(nguon))
        if so is not None:
            info[khoa] = so
    return info


def truong_ngay_tu_api(muc: Mapping, yyyymmdd: str) -> dict:
    """Trường ngày ghi vào một mục clips_meta khi ngày đăng lấy từ YouTube Data API (D-51; vameta và repair dùng chung).

    ``publication_date`` (clip_metadata đọc trước) = ``yyyymmdd`` đã quy đổi, nhãn ``published_at``. Nhãn cũ
    ``upload_date`` nghĩa là ``publication_date`` cũ là ngày yt-dlp NGUYÊN VĂN (ngày đăng gốc V2): đổi nhãn thì giữ ngày
    đó ở ``upload_date_raw`` (nếu chưa có) — đó vẫn là ngày của yt-dlp, không phải của API.
    """
    truong = {"publication_date": yyyymmdd, "publication_date_source": "published_at"}
    nguon = muc.get("publication_date_source")
    if (isinstance(nguon, str) and nguon.strip() == "upload_date"
            and not valid_upload_date(muc.get("upload_date_raw"))):
        cu = valid_upload_date(muc.get("publication_date"))
        if cu:
            truong["upload_date_raw"] = cu
    return truong


class ChannelSync:
    """Đồng bộ kênh YouTube về thư mục kho clip gốc."""

    def __init__(self, dest: str, network_timeout_s: Optional[int] = None,
                 player_clients: Optional[list] = None,
                 cau_hinh_mang: Optional[CauHinhMang] = None,
                 phien_youtube: Optional[PhienYouTube] = None,
                 theo_doi: Optional[SoDongBo] = None,
                 data_dir: Optional[str] = None):
        # Mặc định là None chứ KHÔNG phải NETWORK_TIMEOUT_S: nếu để giá trị cứng thì
        # mọi lượt khởi tạo đều ghi đè timeout mà người dùng đã đặt trong cau_hinh.json
        # lên 30 giây, và không cách nào phân biệt "người gọi chỉ định 30" với
        # "người gọi không quan tâm".
        goc = cau_hinh_mang or CauHinhMang()
        if network_timeout_s is None:
            network_timeout_s = goc.network_timeout_s
        if not 5 <= network_timeout_s <= 300:
            raise ValueError("network_timeout_s phải nằm trong khoảng 5..300 giây.")
        if player_clients is not None and (
            not isinstance(player_clients, list)
            or not all(isinstance(x, str) for x in player_clients)
            or not player_clients
        ):
            raise ValueError(
                "player_clients phải là danh sách chuỗi không rỗng; "
                "dùng [\"\"] để giữ mặc định yt-dlp."
            )
        self.dest = os.path.abspath(dest)
        self.network_timeout_s = network_timeout_s
        self.cau_hinh_mang = replace(goc, network_timeout_s=network_timeout_s)
        # Có cookie thì các client không hỗ trợ cookie bị yt-dlp gỡ; xếp lại để khỏi
        # mất lượt thử vô ích cho mỗi video.
        self.player_clients = self.cau_hinh_mang.player_clients(
            list(player_clients or PLAYER_CLIENTS_MAC_DINH))
        os.makedirs(self.dest, exist_ok=True)
        # File archive theo đúng định dạng chuẩn của yt-dlp ("youtube <id>" mỗi dòng)
        self.archive = os.path.join(self.dest, "downloaded.txt")
        self.meta_file = os.path.join(self.dest, "clips_meta.json")
        # Mỗi đối tượng (một lượt đồng bộ) có thư mục tạm RIÊNG: dọn xong lượt này không
        # đụng file của lượt khác đang chạy song song trên cùng kho (audit TCP-10).
        self.tmp_goc = os.path.join(self.dest, THU_MUC_TAM)
        self.tmp_dir = os.path.join(self.tmp_goc, f"{os.getpid()}_{uuid.uuid4().hex[:8]}")
        self.thu_muc_hong = os.path.join(self.dest, THU_MUC_HONG)
        self._da_cach_ly: list = []
        # Mã video vừa tải mà âm thanh YouTube thật sự ngắn hơn lengthSeconds (đã tải lại
        # và nhận cùng độ dài) — để dấu xác nhận ghi rõ, lượt sau khỏi coi là file cụt.
        self._ngan_hon_youtube: set = set()
        # Đồng bộ kênh chạy hàng trăm video liên tiếp nên đây là chỗ khoản tiết
        # kiệm lớn nhất: nhớ client tải được, khỏi 403 lại cho từng video.
        self.nho_client = NhoClientTotNhat()
        # Một đối tượng = một lượt (một nút bấm, một lệnh CLI): một cầu dao. YouTube chặn ở video
        # đầu thì không gửi thêm request nào cho hàng trăm video còn lại.
        self.phien = phien_youtube or PhienYouTube()
        # Thư mục dữ liệu của lượt: khoá YouTube Data API nằm cạnh nó (D-51). None = không dùng API, đường yt-dlp cũ.
        self.data_dir = data_dir
        # Tiến độ + hiệu suất có cấu trúc của lượt (giao diện đọc ảnh chụp, worker chỉ ghi) — luôn có, kể cả CLI.
        self.theo_doi = theo_doi if theo_doi is not None else SoDongBo()
        # Thư mục data của Engine — khoá YouTube Data API nằm cạnh nó (D-51). None = không hỏi API (như trước D-51).
        self.data_dir = data_dir
        # (đường dẫn đã chuẩn hoá, kích thước, mtime_ns, độ dài) của file VỪA kiểm bằng FFprobe rồi đặt vào kho: dùng lại
        # độ dài đó thay cho một lần FFprobe thứ hai trên CHÍNH file ấy (cùng kích thước + mtime = cùng nội dung).
        self._do_dai_vua_kiem: Optional[tuple] = None
        self._lan_kiem_cuoi: Optional[tuple] = None
        # D-35: tải một luồng (cả lần tải lại ở bước nén), nén một luồng. Video trước giữ cổng nén tới khi vòng chính
        # ghi xong metadata, nên `_lan_kiem_cuoi` và `_do_dai_vua_kiem` chỉ thuộc một video mỗi lúc.
        self._khoa_luong_tai = threading.Lock()
        self._cong_nen = threading.Semaphore(1)
        self._viec_cua_luong = threading.local()

    # ---------- metadata ----------

    def load_meta(self) -> dict:
        return doc_json_an_toan(self.meta_file, {})

    def cap_nhat_meta(
        self,
        thay_doi: Mapping[str, Mapping],
        *,
        thay_ca_entry: bool = False,
        chi_khi_chua_co: bool = False,
    ) -> int:
        """Gộp ĐÚNG các entry/trường đã đổi vào bản ``clips_meta.json`` MỚI NHẤT.

        Đồng bộ kênh, vá metadata, sửa ngày đăng/thời lượng có thể chạy ở các process
        khác nhau. Trước đây mỗi bên đọc cả file lúc đầu rồi ghi đè cả file lúc cuối,
        nên entry do bên kia thêm vào giữa chừng biến mất (audit TCP-03). Ở đây việc
        đọc-gộp-ghi diễn ra dưới cùng một khoá.

        ``thay_ca_entry``: thay nguyên entry (entry mới vừa tải xong) — trừ ``published_at`` của entry cũ (D-51).
        ``chi_khi_chua_co``: chỉ thêm khi key chưa có (seed từ tên file — không bao giờ
        đè dữ liệu thật mà writer khác vừa ghi).
        Mặc định: gộp từng trường vào entry đang có, tạo entry nếu chưa có.
        Trả về số entry đã được ghi.
        """
        if not thay_doi:
            return 0

        def gop(meta: dict) -> int:
            so = 0
            for ten, truong in thay_doi.items():
                hien_co = meta.get(ten)
                if chi_khi_chua_co and ten in meta:
                    continue
                if thay_ca_entry or not isinstance(hien_co, dict):
                    meta[ten] = dict(truong)
                    if isinstance(hien_co, dict) and "published_at" in hien_co:
                        # Ngày đăng Data API thuộc về MÃ video: tải lại cùng file không làm mất (lượt không khoá/API lỗi).
                        meta[ten].setdefault("published_at", hien_co["published_at"])
                else:
                    hien_co.update(truong)
                so += 1
            return so

        return cap_nhat_json(self.meta_file, gop, mac_dinh={})

    def seed_meta_tu_dia(self) -> tuple[dict, int]:
        """Tạo entry rỗng cho clip đã có trên đĩa nhưng chưa có trong clips_meta.json.

        Kho tải từ trước khi có tính năng metadata chỉ còn bằng chứng duy nhất là
        tên file ``<ngày> - <tiêu đề> [<VIDEO_ID>].opus``. Không có bước này thì
        ``va_metadata()`` chỉ lặp qua các key sẵn có nên những clip đó không bao giờ
        vá được ngày đăng/thời lượng. Chỉ điền dữ liệu suy ra được từ chính tên file;
        ``upload_date``/``duration`` để trống cho fetcher điền bằng dữ liệu thật.
        """
        meta = self.load_meta()
        them = 0
        if not os.path.isdir(self.dest):
            return meta, 0
        # Mã video đã có mục: một video chỉ một mục. Bản sao Windows (" (1)", " - Copy")
        # cũng đọc ra được mã; tạo mục cho nó làm sổ có hai chữ ký cho một mã và resolver
        # báo `ambiguous_video_id` (phản biện vòng 2). Tên chuẩn `… [ID].opus` xét trước.
        # Mục cũ có thể chỉ mang mã ở URL hoặc ở chính TÊN khoá, không có trường `id`
        # (phản biện vòng 3).
        da_co_ma: set = set()
        for khoa_cu, m in meta.items():
            if not isinstance(m, dict):
                continue
            da_co_ma.update({
                str(m.get("id") or ""),
                str(extract_youtube_id(str(m.get("url") or "")) or ""),
                str(extract_youtube_id(basename_compatible(str(khoa_cu))) or ""),
            })
        da_co_ma.discard("")
        for ten_file in sorted(os.listdir(self.dest),
                               key=lambda t: (RE_ID_TEN_FILE.search(t) is None, t)):
            if not ten_file.lower().endswith("." + AUDIO_EXT):
                continue
            if ten_file in meta:
                continue
            phan = filename_fallback_parts(ten_file)
            video_id = str(phan.get("video_id") or "")
            if not video_id:
                continue        # không có ID thì không thể tra lại, đừng tạo rác
            if video_id in da_co_ma:
                continue
            da_co_ma.add(video_id)
            meta[ten_file] = {
                "id": video_id,
                "title": str(phan.get("title") or ""),
                "url": str(phan.get("url") or ""),
                "upload_date": str(phan.get("upload_date") or ""),
                "duration": None,
            }
            them += 1
        return meta, them

    def va_metadata(
        self,
        progress: Optional[Callable] = None,
        fetcher: Optional[Callable] = None,
        chi_thieu: bool = True,
        *,
        lay_title: bool = False,
        cancel_check: Optional[Callable] = None,
    ) -> dict:
        """
        Bổ sung upload_date / duration còn thiếu trong clips_meta.json.
        KHÔNG tải lại video, chỉ lấy metadata.
        fetcher: hàm (video_id) -> dict, None thì dùng yt_dlp. Cho phép test offline.
        Trả về {"tong": n, "da_va": n, "bo_qua": n, "da_them_tu_dia": n, "loi": [...]}; thêm
        ``"da_huy": True`` khi lượt bị dừng theo yêu cầu.

        ``cancel_check`` (như ``sync``): hỏi trước MỖI request; fetcher mặc định còn trao nó cho
        lần nghỉ thử lại của phiên (3 s mạng chập chờn / 30 s HTTP 429) — bấm Dừng thì thoát ngay,
        phần đã lấy được vẫn ghi ở finally, mục còn lại giữ nguyên để lần sau chạy tiếp (audit D-9).

        ``lay_title=True`` lấy thêm TIÊU ĐỀ THẬT trên YouTube. Mặc định tắt vì đây
        là hành vi mới và tốn thêm lượt hỏi cho cả những clip đã đủ ngày/thời lượng.

        Vì sao cần: ``seed_meta_tu_dia()`` điền ``title`` suy từ TÊN FILE — mà tên
        file đã bị :func:`lam_sach_ten` thay ``< > : " / \\ | ? *`` bằng ``_`` và cắt
        còn 80 ký tự. Nếu để nguyên, báo cáo và tab «Danh sách video trong kho» sẽ
        coi cái tên hỏng đó là tên thật. Khi bật cờ này, những clip vừa seed sẽ được
        hỏi lại tiêu đề; clip nào hỏi KHÔNG được thì ``title`` bị xoá về rỗng để nơi
        khác còn biết là chưa có tên thật, thay vì tin vào tên suy từ file.
        """
        truoc_seed = set(self.load_meta())
        meta, da_them_tu_dia = self.seed_meta_tu_dia()
        vua_seed = set(meta) - truoc_seed
        # Các key VỪA được seed: `title` của chúng là tên file đã làm sạch, không
        # phải tên thật trên YouTube.
        moi_seed = vua_seed if lay_title else set()
        if da_them_tu_dia:
            # Chỉ THÊM entry còn thiếu; writer khác vừa ghi dữ liệu thật cho cùng key
            # thì giữ của họ.
            self.cap_nhat_meta({k: meta[k] for k in vua_seed}, chi_khi_chua_co=True)
        if not meta:
            return {
                "tong": 0,
                "da_va": 0,
                "bo_qua": 0,
                "da_them_tu_dia": 0,
                "loi": [],
            }

        co_huy = _CoHuyTuHam(cancel_check)
        hoi_api = fetcher is None and bool(self.data_dir)   # fetcher tiêm vào (test) thì không bao giờ gọi API
        if fetcher is None:
            def fetcher(video_id: str) -> dict:
                info = ChannelSync.lay_info_video(
                    video_id, self.network_timeout_s,
                    cau_hinh_mang=self.cau_hinh_mang, phien_youtube=self.phien,
                    cancel_event=co_huy, loi_huy=DaHuyDongBo)
                return {
                    # Dùng chung cách rút ngày với list_channel/sync để ba đường
                    # không hiểu khác nhau (kể cả trường hợp chỉ có timestamp).
                    "upload_date": ngay_dang_tu_info(info),
                    "duration": info.get("duration"),
                    "title": info.get("title"),
                }

        def con_thieu(ten_file: str, thong_tin: dict) -> bool:
            ngay = thong_tin.get("upload_date")
            duration = thong_tin.get("duration")
            try:
                duration_hop_le = float(duration) > 0
            except (TypeError, ValueError):
                duration_hop_le = False
            if not ngay or ngay == "00000000" or not duration_hop_le:
                return True
            if lay_title:
                # Title rỗng, hoặc title vừa seed từ tên file -> vẫn phải hỏi.
                return (not str(thong_tin.get("title") or "").strip()
                        or ten_file in moi_seed)
            return False

        can_va = [
            (ten_file, thong_tin)
            for ten_file, thong_tin in meta.items()
            if not chi_thieu or con_thieu(ten_file, thong_tin)
        ]
        tong = len(meta)
        bo_qua = tong - len(can_va)
        da_va = 0
        loi = []
        da_huy = False
        tong_can_va = len(can_va)

        # Ghi theo lô: kho lớn có thể cần vá hàng nghìn entry, ghi lại cả file sau
        # mỗi clip là O(n²) I/O. Vẫn ghi định kỳ + ở finally để crash giữa chừng
        # không mất phần đã lấy được. Mỗi lần ghi chỉ GỘP các trường đã đổi vào bản
        # mới nhất — không ghi đè cả file bằng bản đọc từ đầu lượt.
        CHU_KY_GHI = 25
        thay_doi: dict[str, dict] = {}

        def doi(ten_file: str, thong_tin: dict, truong: str, gia_tri) -> None:
            thong_tin[truong] = gia_tri
            thay_doi.setdefault(ten_file, {})[truong] = gia_tri

        def ap_dung(ten_file: str, thong_tin: dict, moi: Mapping) -> None:
            upload_date = moi.get("upload_date")
            duration = moi.get("duration")
            if upload_date and upload_date != "00000000":
                doi(ten_file, thong_tin, "upload_date", str(upload_date))
            if duration:
                doi(ten_file, thong_tin, "duration", duration)
            if lay_title:
                tieu_de = str(moi.get("title") or "").strip()
                if tieu_de:
                    doi(ten_file, thong_tin, "title", tieu_de)
                elif ten_file in moi_seed:
                    doi(ten_file, thong_tin, "title", "")
            if moi.get("published_at"):
                # Ngày đăng của YouTube Data API, ISO nguyên văn (D-51) — KHÔNG ghi vào upload_date_raw (của yt-dlp).
                doi(ten_file, thong_tin, "published_at", moi["published_at"])

        try:
            if hoi_api:
                # D-51: MỘT videos.list cho mỗi 50 mã; mục API trả lời thì không hỏi yt-dlp, phần còn lại đi vòng cũ.
                api = youtube_api.lay_video(
                    self.phien, self.data_dir, [str(muc.get("id")) for _ten, muc in can_va if muc.get("id")],
                    cancel_event=co_huy).thong_tin
                con_lai = []
                for ten_file, thong_tin in can_va:
                    video = api.get(str(thong_tin.get("id") or ""))
                    if video is None:
                        con_lai.append((ten_file, thong_tin))
                        continue
                    ngay = ngay_dang_tu_info(info_tu_api(video))
                    if ngay:
                        # Ngày chính tắc đổi theo, như repair — published_at làm repair coi mục là chắc chắn, bỏ qua.
                        for truong, gia_tri in truong_ngay_tu_api(thong_tin, ngay).items():
                            doi(ten_file, thong_tin, truong, gia_tri)
                    ap_dung(ten_file, thong_tin, {
                        "upload_date": ngay, "duration": video["duration"],
                        "title": video["title"], "published_at": video["published_at"]})
                    da_va += 1
                can_va = con_lai
                if thay_doi:
                    self.cap_nhat_meta(thay_doi)
                    thay_doi.clear()
                if da_va and progress:
                    progress(da_va / tong_can_va, f"[{da_va}/{tong_can_va}] Đã lấy metadata bằng YouTube Data API")
            for i, (ten_file, thong_tin) in enumerate(can_va, start=da_va + 1):
                video_id = thong_tin.get("id") or ""
                if co_huy.is_set():
                    # Bấm Dừng: không gửi request kế; như cầu dao mở, mục còn lại để lần sau.
                    da_huy = True
                    break
                if self.phien.mo:
                    # Một request mỗi clip, liên tiếp — đúng kiểu bị coi là bot. Cầu dao mở thì
                    # dừng; clip còn lại giữ nguyên, lần sau chạy tiếp từ chỗ dở. Trạng thái
                    # chặn đọc ở `self.phien` (CLI `vameta` thoát mã 3).
                    loi.append(f"{self.phien.thong_bao_dung()} Còn {tong_can_va - i + 1} mục "
                               "chưa vá.")
                    break
                try:
                    if not video_id:
                        raise RuntimeError("Thiếu ID video.")
                    ap_dung(ten_file, thong_tin, fetcher(video_id))
                    if len(thay_doi) >= CHU_KY_GHI:
                        self.cap_nhat_meta(thay_doi)
                        thay_doi.clear()
                    da_va += 1
                except DaHuyDongBo:
                    # Dừng giữa lúc nghỉ thử lại: ý người dùng, không phải lỗi của video — không
                    # ghi vào cầu dao/danh sách lỗi, không xoá title; mục này chạy lại lần sau.
                    da_huy = True
                    break
                except Exception as e:  # noqa: BLE001
                    # Hỏi không được: xoá title vừa seed từ tên file, để nơi khác
                    # không tin nhầm cái tên đã bị làm sạch là tên thật YouTube.
                    if lay_title and ten_file in moi_seed:
                        doi(ten_file, thong_tin, "title", "")
                    if video_id:
                        self.phien.ghi_loi(e, "metadata", video_id)
                    loi.append(f"{ten_file}: {giai_thich_loi(e)}")
                if progress:
                    progress(
                        i / tong_can_va,
                        f"[{i}/{tong_can_va}] Đã xử lý metadata: {ten_file}",
                    )
        finally:
            if thay_doi:
                self.cap_nhat_meta(thay_doi)

        ket_qua = {
            "tong": tong,
            "da_va": da_va,
            "bo_qua": bo_qua,
            "da_them_tu_dia": da_them_tu_dia,
            "loi": loi,
        }
        if da_huy:
            ket_qua["da_huy"] = True
        return ket_qua

    def done_ids(self) -> set:
        """Đọc file archive để biết video nào đã tải."""
        ids = set()
        if os.path.exists(self.archive):
            with open(self.archive, encoding="utf-8", errors="replace") as f:
                for dong in f:
                    p = dong.split()
                    if len(p) >= 2:
                        ids.add(p[1])
        return ids

    def _mark_done(self, vid: str) -> None:
        self._mark_done_nhieu([vid])

    def _mark_done_nhieu(self, vids) -> None:
        """Nối các mã CHƯA có vào archive — một lần khoá, không nhân đôi dòng.

        Cùng khoá với `sua_archive` (ghi lại cả file) để dòng vừa nối không bị mất.
        """
        with khoa_json(self.archive):
            co = self.done_ids()
            moi = [v for v in dict.fromkeys(vids) if v and v not in co]
            if moi:
                with open(self.archive, "a", encoding="utf-8") as f:
                    f.writelines(f"youtube {v}\n" for v in moi)

    # ---------- liệt kê kênh ----------

    @staticmethod
    def lay_info_video(
        video_id: str,
        network_timeout_s: int = NETWORK_TIMEOUT_S,
        cau_hinh_mang: Optional[CauHinhMang] = None,
        *,
        phien_youtube: Optional[PhienYouTube] = None,
        cancel_event=None,
        loi_huy: Optional[type] = None,
    ) -> dict:
        """Trích xuất ĐẦY ĐỦ một video (có upload_date/duration). Không tải file.

        ``phien_youtube``: phiên của LƯỢT đang chạy (cầu dao + số đo dùng chung cả lượt). Không
        truyền thì vẫn được phân loại lỗi và thử lại hữu hạn, nhưng cầu dao chỉ sống một lần gọi.
        Lỗi ném ra là ``LoiTruyCapYouTube`` đã phân loại. ``cancel_event``/``loi_huy`` đi thẳng
        vào ``phien.chay``: bấm Dừng trong lúc nghỉ thử lại thì ném ``loi_huy`` ngay.
        """
        import yt_dlp

        goc = cau_hinh_mang or CauHinhMang()
        cau_hinh = replace(goc, network_timeout_s=network_timeout_s)
        phien = phien_youtube or PhienYouTube()
        bo_ghi = BoGhiYtdlp(phien)

        def lay() -> dict:
            opts = cau_hinh.tuy_chon("metadata", skip_download=True, noplaylist=True,
                                     logger=bo_ghi)
            phien.dem_yeu_cau("metadata")
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(f"https://youtu.be/{video_id}", download=False) or {}

        return phien.chay("metadata", lay, video_id=video_id,
                          cancel_event=cancel_event, loi_huy=loi_huy)

    @staticmethod
    def list_channel(
        url: str,
        limit: Optional[int] = None,
        *,
        lay_ngay_dang: bool = False,
        chi_tiet: Optional[Callable[[str], dict]] = None,
        progress: Optional[Callable] = None,
        cau_hinh_mang: Optional[CauHinhMang] = None,
        phien_youtube: Optional[PhienYouTube] = None,
        data_dir: Optional[str] = None,
    ) -> list:
        """
        Lấy danh sách video của kênh mà CHƯA tải gì.
        Chấp nhận link dạng @TenKenh, /channel/UC..., /playlist?list=...

        Mặc định dùng ``extract_flat``: **một** request cho cả kênh nên rất nhanh,
        nhưng yt-dlp ở chế độ này KHÔNG trả ``upload_date`` cho entry của kênh /
        playlist — đó là lý do kho cũ có toàn tên file ``00000000 - ...``. Khi entry
        có sẵn ``release_timestamp``/``timestamp`` (premiere, livestream đã kết thúc)
        thì ngày đăng vẫn được lấy đúng, miễn phí.

        ``lay_ngay_dang=True`` bổ sung ngày đăng/thời lượng bằng **một request mỗi
        video còn thiếu** — chính xác nhưng chậm tỉ lệ với số video; đừng bật cho kênh
        hàng nghìn video. Có ``data_dir`` + khoá YouTube Data API thì một yêu cầu API cho
        50 video; video API không trả lời mới đi vòng một-request-mỗi-video (D-51).

        ``sync()`` KHÔNG cần bật cờ này: ``_tai_va_nen()`` lấy metadata thật ngay
        trong lượt tải, không tốn thêm request nào.

        ``chi_tiet``: hàm ``(video_id) -> dict`` để test offline.

        ``phien_youtube``: phiên của lượt đang chạy (cầu dao + số đo). Bị chặn/429/mạng hỏng thì
        ném ``LoiTruyCapYouTube`` đã phân loại — KHÔNG trả danh sách rỗng như thể kênh không có
        video. Link kênh mà yt-dlp trả về các TAB thay vì video thì báo rõ, không coi tab là video.
        """
        import yt_dlp

        url = _tro_toi_tab_videos(url)

        goc = cau_hinh_mang or CauHinhMang()
        phien = phien_youtube or PhienYouTube()
        bo_ghi = BoGhiYtdlp(phien)

        def liet_ke() -> dict:
            opts = goc.tuy_chon("listing", extract_flat="in_playlist", ignoreerrors=True,
                                skip_download=True, logger=bo_ghi)
            if limit:
                opts["playlistend"] = limit
            phien.dem_yeu_cau("listing")
            bo_ghi.loi.clear()
            bo_ghi.canh_bao.clear()
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if bo_ghi.loi:
                # `ignoreerrors` đã nuốt lỗi: trả None (trước đây thành "kênh không có video nào"), hoặc trả các trang
                # ĐÃ đọc khi trang sau bị chặn/429 (audit 09/11 — danh sách thiếu bị coi là đủ). Lấy lại câu lỗi thật
                # để phân loại, cầu dao xử lý như mọi lỗi truy cập.
                raise RuntimeError(bo_ghi.loi[-1])
            cut = next((c for c in bo_ghi.canh_bao if "Incomplete data received" in c), "")
            if cut:
                # yt-dlp hết lượt thử thì chỉ CẢNH BÁO rồi dừng lật trang (youtube/_base.py `_extract_response`).
                raise RuntimeError(f"YouTube trả dữ liệu không đủ khi lật trang danh sách — {cut}")
            return info or {}

        info = phien.chay("listing", liet_ke)

        ds, khong_phai_video = [], 0
        for e in (info or {}).get("entries", []) or []:
            if not e or not e.get("id"):
                continue
            if la_muc_khong_phai_video(e):
                # Tab/playlist con, không phải video (Tier 2: `/channel/UC…` thiếu `/videos`
                # trả về tab Videos/Shorts/Live mang id KÊNH) — không bao giờ đem đi quét.
                khong_phai_video += 1
                continue
            ds.append(VideoInfo(
                id=e["id"],
                title=e.get("title") or e["id"],
                upload_date=ngay_dang_tu_info(e),
                duration=float(e.get("duration") or 0),
                url=e.get("url") or f"https://www.youtube.com/watch?v={e['id']}",
            ))
        if khong_phai_video and not ds:
            raise LoiTruyCapYouTube(YoutubeAccessFailure(
                category=INVALID_INPUT, operation="listing",
                human_message_vi=(
                    "Link kênh trả về các TAB (Videos/Shorts/Live) thay vì danh sách video — "
                    "hãy dùng link dạng https://www.youtube.com/@tên, hoặc thêm /videos vào cuối "
                    "link /channel/UC…. Chưa có video nào được lấy từ link này."),
                technical_summary=f"{khong_phai_video} mục không phải mã video (id kênh/tab)."))

        if not lay_ngay_dang:
            return ds

        # Nhánh mặc định PHẢI mang theo cau_hinh_mang: đây là vòng lặp một request MỖI
        # video — nặng hơn hẳn lượt extract_flat ở trên, và đúng chỗ bot-check đánh.
        # Gọi trần `ChannelSync.lay_info_video` sẽ rơi về cấu hình mặc định, tức mất
        # cookie và mất nhịp người dùng đặt, ngay tại nơi cần chúng nhất.
        # `chi_tiet` do người gọi truyền vào giữ nguyên chữ ký (video_id) -> dict.
        def _lay_mac_dinh(video_id: str) -> dict:
            return ChannelSync.lay_info_video(
                video_id, goc.network_timeout_s, cau_hinh_mang=goc, phien_youtube=phien)

        lay_chi_tiet = chi_tiet or _lay_mac_dinh
        con_thieu = [i for i, v in enumerate(ds) if not v.upload_date]
        if chi_tiet is None and data_dir:
            api = youtube_api.lay_video(phien, data_dir, [ds[i].id for i in con_thieu]).thong_tin
            for i in con_thieu:
                if ds[i].id in api:
                    ds[i] = bo_sung_video_info(ds[i], info_tu_api(api[ds[i].id]))
            con_thieu = [i for i in con_thieu if ds[i].id not in api]
        for thu_tu, i in enumerate(con_thieu, start=1):
            if phien.mo:
                # Cầu dao mở: không hỏi thêm. Mục còn lại giữ ngày rỗng (hiện là thiếu, không bịa).
                break
            if progress:
                progress(
                    thu_tu / len(con_thieu),
                    f"[{thu_tu}/{len(con_thieu)}] Lấy ngày đăng: {ds[i].title[:50]}",
                )
            try:
                ds[i] = bo_sung_video_info(ds[i], lay_chi_tiet(ds[i].id))
            except Exception as e:  # noqa: BLE001
                # Một video bị xoá/riêng tư không được làm hỏng cả danh sách; mục đó
                # giữ ngày rỗng và sẽ hiện là thiếu chứ không bị bịa. Bị CHẶN thì cầu dao mở.
                phien.ghi_loi(e, "metadata", ds[i].id)
                continue
        return ds

    # ---------- tải + nén một video ----------

    def _ten_file(self, v: VideoInfo) -> str:
        # "00000000" chỉ dùng khi thật sự không có ngày đăng. Không bịa ngày hôm nay:
        # tên file là bằng chứng offline duy nhất còn lại nếu clips_meta.json mất.
        ngay = valid_upload_date(v.upload_date) or "00000000"
        return f"{ngay} - {lam_sach_ten(v.title)} [{v.id}].{AUDIO_EXT}"

    def _tai_thu_tung_client(self, url: str, rieng: dict):
        """Tải bằng yt-dlp với hai lớp đường lui: cookie ở ngoài, player client ở trong.

        Nhận ``rieng`` (phần tuỳ chọn riêng của lượt tải) chứ không nhận dict tuỳ chọn
        đã dựng sẵn, vì đường lui cookie phải DỰNG LẠI toàn bộ tuỳ chọn với một cấu
        hình mạng khác — sửa tại chỗ trên dict cũ sẽ để sót khoá cookie.

        Đúng cùng cặp đường lui mà :meth:`engine.Engine.download_audio` dùng; cả hai
        gọi chung `ytdlp_chung` để không đường nào bị bỏ sót khi vá.
        """
        import yt_dlp

        phien = self.phien
        td = self.theo_doi
        bo_ghi = BoGhiYtdlp(phien, khi_thong_diep=td.thong_diep_ytdlp)

        def chay(rieng: dict):
            phien.dem_yeu_cau("download")
            co_cookie = "cookiefile" in rieng or "cookiesfrombrowser" in rieng
            with yt_dlp.YoutubeDL(rieng) as ydl:
                if co_cookie:
                    # Đã CẤU HÌNH cookie ≠ đã gửi cookie tài khoản: xét tên trong hũ yt-dlp vừa nạp (không giá trị).
                    phien.ghi_cookie_tai_khoan(co_cookie_tai_khoan(ydl))
                info = ydl.extract_info(url, download=True)
            if co_cookie:
                # Bằng chứng PHÍA YOUTUBE (chỉ nội dung chỉ-tài-khoản) — tên cookie + thành công thì chưa đủ.
                phien.ghi_ket_qua_co_cookie(info)
            return info

        def don_file_do_dang() -> None:
            """Xoá .part/.ytdl trước khi đổi client.

            Mỗi client trả một format khác nhau; `continuedl=True` gặp .part cũ sẽ nối
            byte của luồng MỚI vào luồng CŨ, ra file audio hỏng mà không báo lỗi — và
            với kho đối chiếu thì vân tay hỏng còn tệ hơn tải thất bại. Dọn MỌI thư mục
            con của lượt (kể cả `lan2_*` của lần tải lại kiểm chứng — phản biện vòng 3).
            """
            if not os.path.isdir(self.tmp_dir):
                return
            for goc, _thu_muc_con, cac_file in os.walk(self.tmp_dir):
                for ten in cac_file:
                    if ten.endswith((".part", ".ytdl")):
                        with contextlib.suppress(OSError):
                            os.remove(os.path.join(goc, ten))

        client_loi = [""]

        def truoc_khi_doi_client() -> None:
            don_file_do_dang()
            td.doi_client(client_loi[0])      # chỉ đếm khi THẬT SỰ thử client kế (không đếm lỗi cuối / dừng ngay)

        def tai_voi(cau_hinh):
            return thu_tung_client(
                cau_hinh.player_clients(self.player_clients), chay,
                cau_hinh.tuy_chon("download", logger=bo_ghi, **rieng),
                truoc_khi_thu_lai=truoc_khi_doi_client, bo_nho=self.nho_client,
                khi_that_bai=lambda ten, _loi: (phien.ghi_doi_client(), client_loi.__setitem__(0, ten)),
                khi_thanh_cong=lambda ten, _da_thu: td.client_thanh_cong(ten),
                # Bấm Dừng (hook tiến độ ném giữa lượt tải) là ý người dùng: không thử client kế (audit D-6).
                bo_qua=(DaHuyDongBo,),
                # Bị nghi là bot/đòi đăng nhập/429/video gỡ: đổi client cũng vô ích (mục 6c).
                dung_ngay=phien.nen_dung_doi_client,
                # Mọi client nhận cookie bị 403: client bị yt-dlp gỡ vì cookie đăng nhập thử KHÔNG cookie; phiên đếm để
                # câu xác thực của lượt nói rõ số video tải KHÔNG đăng nhập (review audit D).
                khi_lui_khong_cookie=lambda ten, _loi: phien.ghi_tai_khong_dang_nhap_403(ten))

        # Cookie hết hiệu lực làm YouTube chỉ trả storyboard nên MỌI client đều hỏng;
        # đường lui cookie phải bọc NGOÀI đường lui client. Đường quét (engine.py) làm
        # y hệt — hai đường dùng chung `chay_kem_duong_lui_cookie`. Ngoài cùng là phiên:
        # cầu dao mở thì không gửi request; lỗi được phân loại và ghi vào cầu dao. Phiên còn nhớ
        # cookie đã chết trong lượt: video sau khỏi thử lại cả chuỗi client có cookie (audit D-12).
        return phien.chay(
            "download",
            lambda: chay_kem_duong_lui_cookie(self.cau_hinh_mang, tai_voi,
                                              khi_bo_cookie=phien.ghi_lui_cookie, bo_ghi=bo_ghi,
                                              bo_qua=(DaHuyDongBo,), phien=phien),
            video_id=ma_tu_url(url),
            cancel_event=getattr(self, "_huy_luot_sync", None), loi_huy=DaHuyDongBo,
            bo_qua=(DaHuyDongBo,))

    def _ghi_do_dai_vua_kiem(self, tam: str, dich: str) -> None:
        """Sau khi đặt ``tam`` (đã kiểm) vào ``dich``: nhớ độ dài FFprobe vừa đo kèm kích thước + mtime của ``dich``.
        Không bao giờ ném lỗi — thiếu thì chỉ mất phần dùng lại (đo lại bằng FFprobe như trước)."""
        self._do_dai_vua_kiem = None
        try:
            lan = self._lan_kiem_cuoi
            if lan and len(lan) == 4 and lan[0] == tam and lan[1] is not None:
                st = os.stat(dich)
                # File trong kho phải TRÙNG bản tạm lúc kiểm (kích thước + mtime) — không thì đo lại như trước.
                if (st.st_size, st.st_mtime_ns) == (lan[2], lan[3]):
                    self._do_dai_vua_kiem = (os.path.normcase(os.path.abspath(dich)), st.st_size, st.st_mtime_ns,
                                             float(lan[1]))
        except Exception:  # noqa: BLE001
            self._do_dai_vua_kiem = None

    def _do_dai_file_vua_dat(self, path: str) -> Optional[float]:
        """Độ dài của file VỪA đặt vào kho: dùng lại số FFprobe đã đo trên chính file đó (cùng đường dẫn, kích thước,
        mtime) — không thì đo lại bằng ``do_dai_media`` như trước."""
        nho = self._do_dai_vua_kiem
        self._do_dai_vua_kiem = None
        try:
            if nho and nho[0] == os.path.normcase(os.path.abspath(path)):
                st = os.stat(path)
                if (st.st_size, st.st_mtime_ns) == (nho[1], nho[2]):
                    return nho[3]
        except OSError:
            pass
        return do_dai_media(path)

    @staticmethod
    def kiem_file_audio(path: str, tham_chieu_s: float = 0.0) -> tuple:
        """``(độ dài, lý do hỏng)`` của một file audio; lý do rỗng = dùng được.

        ``size > 0`` chưa đủ: FFmpeg chết giữa chừng để lại file có byte mà không đọc
        được, hoặc đọc được nhưng chỉ có đoạn đầu. Nên kiểm cả ffprobe và, khi biết độ
        dài nguồn, độ dài bản nén.
        """
        try:
            kich_thuoc = os.path.getsize(path)
        except OSError:
            return None, "không đọc được file"
        if kich_thuoc <= 0:
            return None, "file rỗng (0 byte)"
        do_dai = do_dai_media(path)
        if do_dai is None:
            return None, "ffprobe không đọc được thời lượng — file hỏng hoặc nén dở"
        if ChannelSync._nguon_ngan_bat_thuong(do_dai, tham_chieu_s):
            return do_dai, (f"chỉ dài {do_dai:.1f}s trong khi nguồn dài "
                            f"{tham_chieu_s:.1f}s — nén dở hoặc bị cắt cụt")
        return do_dai, ""

    def _nen_va_kiem(self, nguon: str, tam: str, tham_chieu_s: float, cancel_event) -> str:
        """Nén ``nguon`` sang opus vào file tạm ``tam`` rồi kiểm; trả lý do hỏng (rỗng = đạt).

        Huỷ, FFmpeg treo hay mã thoát lỗi thì ném luôn — không có gì để kiểm.
        """
        td = self.theo_doi
        td.giai_doan(GD_NEN, ffmpeg_tong_s=float(tham_chieu_s) if tham_chieu_s and tham_chieu_s > 0 else None)
        r = chay_lenh_media(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", nguon,
             "-vn", "-ac", "1", "-ar", AUDIO_RATE,
             "-c:a", AUDIO_CODEC, "-b:a", AUDIO_BITRATE, tam],
            cancel_event=cancel_event,
            theo_doi_tien_do=True,
            im_lang_toi_da_s=IM_LANG_FFMPEG_S,
            khi_tien_do=td.tien_do_ffmpeg,
        )
        if r.cancelled:
            raise DaHuyDongBo("Đã huỷ theo yêu cầu trong lúc nén audio.")
        if r.timed_out:
            raise RuntimeError(
                f"Nén audio thất bại: FFmpeg không tiến triển quá "
                f"{IM_LANG_FFMPEG_S:.0f} giây.")
        if r.returncode != 0:
            raise RuntimeError(f"Nén audio thất bại: {r.stderr.strip()[:200]}")
        td.giai_doan(GD_XAC_MINH)
        do_dai, ly_do = self.kiem_file_audio(tam, tham_chieu_s)
        self._lan_kiem_cuoi = None
        if not ly_do:
            # Định danh của ĐÚNG bản vừa kiểm (os.replace sang kho giữ nguyên kích thước + mtime).
            with contextlib.suppress(OSError):
                st = os.stat(tam)
                self._lan_kiem_cuoi = (tam, do_dai, st.st_size, st.st_mtime_ns)
        return ly_do

    @staticmethod
    def _nguon_ngan_bat_thuong(do_dai, tham_chieu_s) -> bool:
        """``do_dai`` ngắn hơn ``tham_chieu_s`` quá mức bình thường (cùng ngưỡng mọi nơi)."""
        try:
            do_dai, tham_chieu_s = float(do_dai), float(tham_chieu_s or 0)
        except (TypeError, ValueError):
            return False
        return tham_chieu_s > 0 and do_dai + 1.0 < TY_LE_DO_DAI_TOI_THIEU * tham_chieu_s

    def _duong_dan_hong(self, path: str, vid: str = "") -> str:
        """Tên trong ``_hong/``: ``<thời điểm>_<tên gốc>``; quá dài thì rút còn mã video."""
        moc = datetime.now().strftime("%y%m%d-%H%M%S")
        ten = os.path.basename(path)
        dich = os.path.join(self.thu_muc_hong, f"{moc}_{ten}")
        if len(dich) >= DO_DAI_DUONG_DAN_TOI_DA:
            dich = os.path.join(self.thu_muc_hong,
                                f"{moc}_{vid or uuid.uuid4().hex[:11]}{os.path.splitext(ten)[1]}")
        return dich

    def _luu_vao_hong(self, path: str, vid: str = "", *, giu_ban_goc: bool) -> str:
        """Đưa một file nghi hỏng vào ``_hong/`` — KHÔNG BAO GIỜ xoá, không ghi đè.

        ``giu_ban_goc=True``: chỉ tạo bản thứ hai (hard link, hoặc bản chép khi ổ không hỗ
        trợ link) để người gọi còn hoàn nguyên được nếu bước sau thất bại.
        ``giu_ban_goc=False``: dời hẳn (``os.rename`` không ghi đè file có sẵn).
        """
        os.makedirs(self.thu_muc_hong, exist_ok=True)
        goc = self._duong_dan_hong(path, vid)
        than, duoi = os.path.splitext(goc)
        for i in range(1, 100):
            dich = goc if i == 1 else f"{than}_{i}{duoi}"
            if os.path.exists(dich):
                continue
            try:
                if not giu_ban_goc:
                    os.rename(path, dich)
                else:
                    try:
                        os.link(path, dich)
                    except FileExistsError:
                        raise
                    except OSError:
                        da_tao = False
                        try:
                            with open(path, "rb") as nguon, open(dich, "xb") as ra:
                                da_tao = True
                                shutil.copyfileobj(nguon, ra, 1024 * 1024)
                            shutil.copystat(path, dich)
                        except BaseException:
                            # Chép hỏng giữa chừng (đầy ổ…): bản dở là của CHÍNH lượt này
                            # ("xb" vừa tạo) — gỡ đi, đừng để `_hong` giữ file cụt
                            # trông như bản cách ly thật (phản biện vòng 2).
                            if da_tao:
                                with contextlib.suppress(OSError):
                                    os.remove(dich)
                            raise
                return dich
            except FileExistsError:
                continue
        raise OSError(f"Không tạo được tên mới trong {THU_MUC_HONG} cho "
                      f"{os.path.basename(path)}")

    def _la_ban_da_xac_nhan(self, path: str, tham_chieu_s: float = 0.0) -> bool:
        """File ở ``path`` có dấu xác nhận khớp (đọc metadata MỚI NHẤT)?"""
        meta = self.load_meta()
        if not isinstance(meta, dict):
            return False
        ten = os.path.basename(path)
        khoa = ten if ten in meta else self._chi_muc_meta_theo_ten(meta).get(
            os.path.normcase(ten))
        return self._da_xac_nhan(path, meta.get(khoa) if khoa else None, tham_chieu_s)

    def _nhuong_lan_tai(self, cancel_event) -> None:
        """Tải xong: cho video kế tiếp tải ngay, rồi chờ tới lượt nén. Ngoài đường ống của ``sync`` thì không làm gì."""
        viec = getattr(self._viec_cua_luong, "viec", None)
        if viec is None:
            return
        the = self.theo_doi.tach_video()
        while not self._cong_nen.acquire(timeout=0.2):
            if cancel_event is not None and cancel_event.is_set():
                raise DaHuyDongBo("Đã huỷ theo yêu cầu trong lúc chờ nén.")
        viec.giu_cong_nen = True
        self.theo_doi.vao_lan_nen(the)
        # Sau khi có cổng: video kế tiếp không vượt lên giữ cổng được, vì cổng chỉ nhả khi ghi sổ đúng thứ tự.
        viec.tai_xong.set()

    def _chay_viec(self, viec: _ViecVideo) -> tuple:
        self._viec_cua_luong.viec = viec
        try:
            return self._tai_va_nen(viec.v)
        finally:
            self._viec_cua_luong.viec = None

    def _tai_va_nen(self, v: VideoInfo, cancel_event=None) -> tuple:
        """Tải bestaudio rồi nén sang opus mono.

        Trả về ``(duong_dan, VideoInfo đã bổ sung)``. Lượt tải này vốn đã trích xuất
        đầy đủ trang video, nên ``upload_date``/``duration``/``title`` thật lấy được
        **miễn phí** — không tốn thêm request nào. Đây là lý do ``sync()`` không cần
        bật ``list_channel(lay_ngay_dang=True)``.

        Nén vào file TẠM riêng của lượt chạy, kiểm (mã thoát, ffprobe, độ dài so với
        nguồn) rồi mới ``os.replace`` sang tên cuối trong kho. Trước đây FFmpeg ghi
        thẳng vào tên cuối: nén lỗi để lại file rỗng/dở mang đúng mã video, và lượt
        sync sau coi là đã tải xong vĩnh viễn (audit TCP-10). Lỗi hay huỷ thì chỉ dọn
        đúng file tạm của lượt này; file nguồn tốt trong kho không bị đụng.
        """
        os.makedirs(self.tmp_dir, exist_ok=True)
        td = self.theo_doi
        # Huỷ được giữa chừng — khi TẢI (hook tiến độ) lẫn khi nén (FFmpeg dừng khi IM LẶNG quá lâu, audit TCP-15).
        if cancel_event is None:
            cancel_event = getattr(self, "_huy_luot_sync", None)

        def hook_huy(_d: dict) -> None:
            # yt-dlp tải TRONG tiến trình (không có tiến trình con để giết): ngoại lệ ném từ progress hook đi thẳng ra
            # khỏi `extract_info` — như hook `_check_cancel()` của `Engine.download_audio`. Trước đây cờ huỷ chỉ được
            # xem giữa các video / lúc nghỉ thử lại: bấm Dừng thì vẫn tải HẾT video (có khi hàng GB) rồi mới dừng ở
            # khâu nén (audit D-6). File .part dở nằm trong `tmp_dir` của lượt, `sync()` dọn khi kết thúc.
            if cancel_event is not None and cancel_event.is_set():
                raise DaHuyDongBo("Đã huỷ theo yêu cầu trong lúc tải.")

        def tai_nguon(vid: str, thu_muc: str, lan_hai: bool = False) -> tuple:
            os.makedirs(thu_muc, exist_ok=True)
            if not lan_hai:
                td.giai_doan(GD_TRICH_XUAT)
            with self._khoa_luong_tai:
                info = self._tai_thu_tung_client(v.url, dict(
                    format="ba/b",
                    outtmpl=os.path.join(thu_muc, "%(id)s.%(ext)s"),
                    # Số lần yt-dlp tự thử lại + nghỉ giữa chúng: bảng NGAN_SACH["download"].
                    noplaylist=True, continuedl=True,
                    # `hook_huy` cắt lượt tải khi bấm Dừng; `td.hook_tai` chỉ ĐO (byte, tốc độ, định dạng), không ném.
                    # Lần tải lại ở bước nén: làn tải đang là của video kế tiếp, không báo tiến độ vào đó (D-35).
                    progress_hooks=[hook_huy] if lan_hai else [hook_huy, td.hook_tai],
                ))
            tho = [os.path.join(thu_muc, f) for f in os.listdir(thu_muc)
                   if f.startswith(vid + ".") and not f.endswith((".part", ".ytdl"))
                   and not f.endswith(DUOI_DANG_NEN)]
            if not tho:
                raise RuntimeError("Tải thất bại (không thấy file sau khi tải).")
            return info, tho[0]

        def do_dai_nguon_tieng(path: str) -> Optional[float]:
            # Đo LUỒNG TIẾNG: client `android` tải video tiến trình, hình dài hơn tiếng thì
            # `do_dai_media` (luồng dài nhất) báo độ dài của hình (phản biện vòng 3).
            td.giai_doan(GD_XAC_MINH)
            return do_dai_luong_tieng(path) or do_dai_media(path)

        info, nguon = tai_nguon(v.id, self.tmp_dir)
        self._nhuong_lan_tai(cancel_event)
        self._lan_kiem_cuoi = None
        v = bo_sung_video_info(v, info if isinstance(info, Mapping) else None)

        dich = os.path.join(self.dest, self._ten_file(v))
        tam = os.path.join(self.tmp_dir, f"{v.id}.{uuid.uuid4().hex[:8]}{DUOI_DANG_NEN}")
        da_cong_bo = False
        ngan_that_su = False
        try:
            tham_chieu = v.duration if v.duration and v.duration > 0 else (
                do_dai_nguon_tieng(nguon) or 0.0)
            ly_do = self._nen_va_kiem(nguon, tam, tham_chieu, cancel_event)
            do_dai_nguon = (do_dai_nguon_tieng(nguon)
                            if ly_do and v.duration and v.duration > 0 else None)
            if do_dai_nguon and self._nguon_ngan_bat_thuong(do_dai_nguon, v.duration):
                # Chính NGUỒN tải về đã ngắn hơn lengthSeconds bất thường. Chỉ lần tải ĐỘC
                # LẬP thứ hai mới phân biệt được tải đứt (độ dài thay đổi) với âm thanh
                # YouTube thật sự ngắn hơn (lần nào cũng như nhau) — trước đây ca sau thành
                # lỗi + tải lại ở MỌI lượt đồng bộ, không bao giờ dứt (phản biện vòng 2).
                with contextlib.suppress(OSError):
                    os.remove(nguon)
                with contextlib.suppress(OSError):
                    os.remove(tam)
                # Tải lại vào thư mục MỚI: nguồn cũ có thể không xoá được (phần mềm khác
                # đang giữ) và yt-dlp thấy file đích đã có thì KHÔNG tải lại — "lần tải thứ
                # hai" khi đó chính là file cũ, và file cụt được đóng dấu "ngắn thật" (vòng 3).
                _, nguon = tai_nguon(
                    v.id, os.path.join(self.tmp_dir, f"lan2_{uuid.uuid4().hex[:8]}"), lan_hai=True)
                do_dai_lai = do_dai_nguon_tieng(nguon)
                ngan_that_su = (do_dai_lai is not None
                                and abs(do_dai_lai - do_dai_nguon) <= DUNG_SAI_TAI_LAI_S)
                if ngan_that_su:
                    # lengthSeconds không còn là thước đo: bản nén phải đủ dài so với NGUỒN.
                    tham_chieu = do_dai_lai
                ly_do = self._nen_va_kiem(nguon, tam, tham_chieu, cancel_event)
            if ly_do:
                raise RuntimeError(
                    f"Nén audio thất bại: bản nén không qua kiểm tra ({ly_do}).")
            if os.path.exists(dich) and self._la_ban_da_xac_nhan(dich, tham_chieu):
                # Một lượt khác vừa đặt bản ĐÃ KIỂM vào đúng tên trong lúc lượt này đang
                # tải: giữ bản đó, bỏ bản của lượt này — không cách ly nhầm file tốt.
                pass
            else:
                # File cùng tên đang có (nếu có) chưa được xác nhận: giữ một bản trong
                # `_hong/` TRƯỚC, rồi mới thay. Thay thất bại thì gỡ bản phụ đó — bản gốc
                # vẫn nằm nguyên tại chỗ, lượt sau làm lại được (không kẹt "mất file").
                td.giai_doan(GD_LUU)
                ban_hong = (self._luu_vao_hong(dich, v.id, giu_ban_goc=True)
                            if os.path.exists(dich) else "")
                try:
                    # FFmpeg ghi bản nén không fsync: bền TRƯỚC khi đổi tên, không thì mất điện để lại file cụt đúng
                    # kích thước mà dấu ``xac_nhan_tep`` tin mãi (audit 06/11 mục 1). Lỗi → hoàn nguyên như đổi tên lỗi.
                    day_xuong_dia(tam)
                    _dat_vao_kho(tam, dich)
                except OSError as e:
                    if ban_hong:
                        with contextlib.suppress(OSError):
                            os.remove(ban_hong)
                    raise RuntimeError(
                        f"Không đặt được file vào kho ({type(e).__name__}: {e}). Bản cũ "
                        "giữ nguyên tại chỗ; lần đồng bộ sau sẽ thử lại.") from e
                da_cong_bo = True
                self._ghi_do_dai_vua_kiem(tam, dich)
                if ban_hong:
                    self._da_cach_ly.append(os.path.basename(dich))
            if ngan_that_su:
                self._ngan_hon_youtube.add(v.id)
        finally:
            if not da_cong_bo:
                with contextlib.suppress(OSError):
                    os.remove(tam)

        with contextlib.suppress(OSError):
            os.remove(nguon)
        return dich, v

    # ---------- đồng bộ cả kênh ----------


    def sync(self, url: str, limit: Optional[int] = None,
             progress: Optional[Callable] = None,
             cancel_check: Optional[Callable] = None,
             thu_lai_han_che: bool = False) -> dict:
        """Như _sync_mot_luot, xong thì nhớ link kênh cho lịch tuần (D-69)."""
        r = self._sync_mot_luot(url, limit, progress, cancel_check, thu_lai_han_che)
        if (self.data_dir and self.nho_lich_tuan and not r.get("da_huy")
                and r.get("trang_thai") != "DA_HUY"):
            try:
                lich_tuan.nho_kenh(self.data_dir, self.dest, url)
            except Exception as e:
                logging.getLogger("channel").warning(
                    "Không lưu được link kênh cho lịch tuần: %s", che_bi_mat(str(e))
                )
        return r

    # Lượt do chính lịch tuần chạy đặt False: không ghi đè link người dùng vừa sửa / hàng vừa xoá giữa lượt.
    nho_lich_tuan = True

    def _sync_mot_luot(self, url: str, limit: Optional[int] = None,
                      progress: Optional[Callable] = None,
                      cancel_check: Optional[Callable] = None,
                      thu_lai_han_che: bool = False) -> dict:
        """
        Đồng bộ kênh: chỉ tải video CHƯA có bản đã xác nhận trong kho.
        Trả về {'tong', 'moi', 'bo_qua', 'loi', 'thu_muc', 'da_huy',
        'nghi_hong', 'da_cach_ly', 'da_doi_soat'}.

        Một kho chỉ có một lượt đồng bộ tại một thời điểm (``TEN_KHOA_DONG_BO``); lượt
        thứ hai ném ``DangChayRoi`` ngay, không đụng gì.

        ``thu_lai_han_che``: thử lại cả video đã biết bị hạn chế (``TEP_HAN_CHE``) dù cách đăng nhập không đổi — thử
        SAU các video chưa biết, vẫn chịu trần hàng loạt của cầu dao.
        """
        try:
            with KhoaTienTrinh(os.path.join(self.dest, TEN_KHOA_DONG_BO),
                               "đồng bộ kênh vào kho này"):
                return self._sync_da_khoa(url, limit, progress, cancel_check, thu_lai_han_che)
        except BaseException as e:
            # Lỗi TRƯỚC vòng tải (liệt kê bị chặn, kênh rỗng, kho đang bận…) — đóng sổ tiến độ, không để «đang chạy».
            # Chỉ đo đạc: không bao giờ che lỗi gốc.
            with contextlib.suppress(Exception):
                if self.theo_doi.anh().trang_thai == "RUNNING":
                    self.theo_doi.ket_thuc("BI_CHAN", che_bi_mat(go_ma_mau(str(e)))[:300] or type(e).__name__)
            raise

    # ---------- sổ video bị hạn chế (TEP_HAN_CHE) ----------

    def _ngu_canh_dang_nhap(self) -> str:
        """Cách đăng nhập của lượt này. Video bị hạn chế chỉ được bỏ qua khi CÙNG cách đăng nhập với lúc gặp hạn chế:
        thêm/đổi nguồn cookie hay máy vừa đủ Node.js + yt-dlp-ejs thì lượt sau tự thử lại."""
        ch = self.cau_hinh_mang
        if not ch.co_cookie:
            return "khong_cookie"
        try:
            js = bool(ytdlp_chung.kha_nang_js().san_sang)
        except Exception:  # noqa: BLE001 — không xác định được thì coi như chưa sẵn sàng
            js = False
        return f"{ch.nguon_cookie_hieu_luc}:{'js' if js else 'khong_js'}"

    def _doc_so_han_che(self) -> dict:
        """``{mã video: mục}`` của sổ hạn chế; sổ hỏng/thiếu = rỗng (sổ phụ: mất thì chỉ tốn request thử lại)."""
        try:
            d = doc_json_an_toan(os.path.join(self.dest, TEP_HAN_CHE), {})
        except Exception:  # noqa: BLE001
            return {}
        video = d.get("video") if isinstance(d, dict) else None
        return {str(k): m for k, m in video.items() if isinstance(m, dict)} if isinstance(video, dict) else {}

    def _ghi_so_han_che(self, them: dict, go: set) -> None:
        """Thêm video vừa gặp hạn chế, gỡ video đã tải được — đọc-sửa-ghi dưới khoá. Không chứa cookie."""
        def sua(d: dict) -> None:
            if not isinstance(d.get("video"), dict):
                d["video"] = {}
            d["phien_ban"] = 1
            for vid in go:
                d["video"].pop(vid, None)
            d["video"].update(them)

        cap_nhat_json(os.path.join(self.dest, TEP_HAN_CHE), sua, {"phien_ban": 1, "video": {}}, giu_ban_sao=False)

    def _sync_da_khoa(self, url: str, limit: Optional[int],
                      progress: Optional[Callable],
                      cancel_check: Optional[Callable],
                      thu_lai_han_che: bool = False) -> dict:
        def bao(pct, msg):
            if progress:
                progress(max(0.0, min(1.0, pct)), msg)

        td = self.theo_doi
        bao(0.0, "Đang lấy danh sách video của kênh...")
        td.liet_ke()
        ds, da_gap = [], set()
        # Danh sách phát có thể lặp CÙNG một video: tải hai lần thì lần sau từng cách ly
        # nhầm bản tốt của lần trước.
        # Bị chặn/429/mạng hỏng thì `list_channel` ném lỗi ĐÃ PHÂN LOẠI — không còn rơi xuống
        # câu "Kiểm tra lại link kênh" bên dưới (câu đó chỉ đúng khi YouTube trả danh sách rỗng).
        for v in self.list_channel(url, limit, cau_hinh_mang=self.cau_hinh_mang,
                                   phien_youtube=self.phien) or []:
            if v.id not in da_gap:
                da_gap.add(v.id)
                ds.append(v)
        if not ds:
            raise RuntimeError("Không lấy được video nào từ kênh. Kiểm tra lại link kênh.")
        td.liet_ke_xong(len(ds))

        self._don_tam_cu()
        self._da_cach_ly = []
        # Dấu "âm thanh ngắn thật" chỉ có giá trị trong lượt vừa xác nhận nó — không rò sang
        # lượt sau trên cùng đối tượng (phản biện vòng 3).
        self._ngan_hon_youtube = set()
        loi: list = []
        kq = {"tong": len(ds), "moi": 0, "bo_qua": 0, "loi": loi, "thu_muc": self.dest,
              "da_huy": False, "nghi_hong": [], "da_cach_ly": [], "da_doi_soat": 0,
              "chan_youtube": "", "youtube": {},
              # Trạng thái tổng + số đếm để giao diện/CLI KHÔNG báo thành công khi chưa xong (sự cố 15/10/2026):
              # can_tai = video chưa có trong kho; so_loi = đã thử mà hỏng; chua_thu = chưa được thử (cầu dao / Dừng).
              "trang_thai": DONG_BO_DAY_DU, "can_tai": 0, "so_loi": 0, "chua_thu": 0, "so_loi_doi_soat": 0,
              "gioi_han_tuoi": 0, "chi_hoi_vien": 0, "xac_thuc": {},
              # Video dài hơn trần của kho (`tran_clip_giay`): cố ý không tải, không phải lỗi (D-31, D-34).
              "qua_dai": 0, "gio_toi_da": tran_clip_giay(self.dest) // 3600,
              # Video đã biết bị hạn chế (sổ TEP_HAN_CHE, cùng cách đăng nhập) lượt này không thử lại — vẫn CHƯA tải.
              "han_che_bo_qua": 0,
              # Mã có trong sổ đã tải (archive) mà KHÔNG có file ở gốc kho: không tải lại, KHÔNG đếm vào «có sẵn».
              "trong_so_khong_file": 0,
              "canh_bao_cookie": THONG_BAO_HAI_NGUON_COOKIE if self.cau_hinh_mang.hai_nguon_cookie else ""}
        # Cờ huỷ của CẢ lượt sync, để lệnh nén FFmpeg đang chạy cũng dừng được.
        self._huy_luot_sync = _CoHuyTuHam(cancel_check)
        # Tạo mới mỗi lượt: lượt trước chết giữa chừng thì cổng còn bị giữ, vì chỉ `xong_mot` nhả cổng.
        self._cong_nen = threading.Semaphore(1)
        ngu_canh = self._ngu_canh_dang_nhap()
        han_che_moi: dict = {}         # video gặp giới hạn tuổi / hội viên ở lượt này → ghi sổ
        da_tai_luot_nay: set = set()   # video tải xong ở lượt này → gỡ khỏi sổ nếu có
        ten_moi: dict = {}             # mã video tải xong ở lượt này → tên file (khoá clips_meta) — ngày đăng API
        try:
            # File trên đĩa chỉ tính là "đã có" khi đã được xác nhận (audit TCP-10). Trước
            # đây cứ có tên `[ID].opus` là bỏ qua — kể cả file 0 byte do lần nén lỗi để lại.
            try:
                def bao_kiem(i, n, ten):
                    td.kiem(i, n)
                    bao(0.01, f"Kiểm file trên đĩa {i}/{n}: {ten[:50]}")

                td.kiem(0, len(ds))
                tep = self.kiem_tep_tren_dia(
                    {v.id: v.duration for v in ds},
                    progress=bao_kiem,
                    cancel_check=cancel_check,
                )
            except DaHuyDongBo:
                kq["da_huy"] = True
                return kq
            nghi = tep["nghi_hong"]
            kq["nghi_hong"] = [f"{ten}: {ly_do}" for ds_tep in nghi.values()
                               for ten, ly_do in ds_tep]
            for vid in set(nghi) & set(tep["hop_le"]):
                # Cùng mã đã có bản tốt: bản nghi hỏng chỉ là bản thừa — cách ly ngay.
                for ten, _ in nghi[vid]:
                    try:
                        self._luu_vao_hong(os.path.join(self.dest, ten), vid,
                                           giu_ban_goc=False)
                        self._da_cach_ly.append(ten)
                    except OSError as e:
                        loi.append(f"Không chuyển được {ten} vào {THU_MUC_HONG}: {e}")
            try:
                kq["da_doi_soat"] = self._doi_soat(tep["can_doi_soat"])
            except Exception as e:  # noqa: BLE001 — không được chặn cả lượt tải
                kq["so_loi_doi_soat"] = len(tep["can_doi_soat"])
                loi.append(f"Không đối soát được metadata tại chỗ cho "
                           f"{len(tep['can_doi_soat'])} file có sẵn: {e}")
            # Đứt giữa metadata và sổ: file đã có dấu nên không vào đối soát, phải bù sổ ở đây.
            thieu_so = set(tep["hop_le"]) - set(tep["can_doi_soat"])
            try:
                thieu_so -= self.done_ids()
                if thieu_so:
                    self._mark_done_nhieu(sorted(thieu_so))
            except Exception as e:  # noqa: BLE001 — không được chặn cả lượt tải
                kq["so_loi_doi_soat"] += len(thieu_so)
                loi.append(f"Không bù được sổ đã tải cho {len(thieu_so)} file có sẵn: {e}")
            hop_le = set(tep["hop_le"])
            chi_trong_so = self._ma_chi_trong_so(tep)
            da_co = hop_le | chi_trong_so
            can_tai = [v for v in ds if v.id not in da_co]
            kq["trong_so_khong_file"] = sum(1 for v in ds if v.id in chi_trong_so)
            # «Có sẵn (giữ nguyên)» chỉ đếm video THẬT có file trong kho (audit D-7).
            kq["bo_qua"] = len(ds) - len(can_tai) - kq["trong_so_khong_file"]
            # shortcut: danh sách kênh thiếu thời lượng (0) thì vẫn tải, chặn lại ở bước tạo vân tay; muốn chặn hẳn
            # phải hỏi YouTube từng video.
            tran_giay = tran_clip_giay(self.dest)
            trong_nguong = [v for v in can_tai if v.duration <= tran_giay]
            kq["qua_dai"] = len(can_tai) - len(trong_nguong)
            can_tai = trong_nguong
            kq["can_tai"] = len(can_tai)
            # Video đã biết bị hạn chế với CÙNG cách đăng nhập: không gửi lại request vô ích (vẫn báo CHƯA tải, không
            # vào archive). Video còn lại: video CHƯA biết bị hạn chế thử TRƯỚC, để trần hàng loạt của cầu dao không
            # chặn mất chúng sau một dãy video hạn chế đã biết.
            so_han_che = self._doc_so_han_che()
            bo_han_che = set() if thu_lai_han_che else {
                vid for vid, m in so_han_che.items() if m.get("ngu_canh") == ngu_canh}
            con = [v for v in can_tai if v.id not in bo_han_che]
            kq["han_che_bo_qua"] = len(can_tai) - len(con)
            can_tai = [v for v in con if v.id not in so_han_che] + [v for v in con if v.id in so_han_che]
            bao(0.02, f"Kênh có {len(ds)} video — {len(can_tai)} video mới cần tải"
                + (f" (bỏ qua {kq['han_che_bo_qua']} video đã biết bị hạn chế)." if kq["han_che_bo_qua"] else ".")
                + (f" {kq['trong_so_khong_file']} video có trong sổ đã tải nhưng không có file — không tải lại."
                   if kq["trong_so_khong_file"] else "")
                + (f" Bỏ qua {kq['qua_dai']} video dài hơn {kq['gio_toi_da']} giờ." if kq["qua_dai"] else ""))
            td.ke_hoach(da_co=kq["bo_qua"], can_tai=kq["can_tai"], han_che_bo_qua=kq["han_che_bo_qua"],
                        se_thu=len(can_tai))

            # Đường ống D-35: tải một video, nén video trước cùng lúc. Metadata, sổ đã tải và kết quả chỉ ghi ở luồng này,
            # đúng thứ tự, nên phần sau `_tai_va_nen` giữ nguyên như khi chạy tuần tự.
            dang: deque = deque()

            def xong_mot() -> None:
                viec = dang.popleft()
                v = viec.v
                try:
                    f, v = viec.tuong_lai.result()
                    ngay = valid_upload_date(v.upload_date)
                    # Độ dài FFprobe vừa đo trên CHÍNH file này lúc kiểm (cùng kích thước + mtime) — không đo lần hai.
                    do_dai = self._do_dai_file_vua_dat(f)
                    entry = {
                        "id": v.id, "title": v.title,
                        # upload_date giữ tên cũ để bản đọc metadata cũ vẫn chạy;
                        # publication_date là trường chính tắc kèm nguồn gốc.
                        "upload_date": ngay,
                        "publication_date": ngay,
                        "publication_date_source": v.publication_source,
                        # `duration` là lengthSeconds của YouTube (đã làm tròn);
                        # `duration_media` là độ dài đo thẳng từ file vừa tạo, dùng cho
                        # hiển thị vì trình phát cắt phần lẻ chứ không làm tròn.
                        "duration": v.duration,
                        "duration_media": do_dai,
                        "url": f"https://youtu.be/{v.id}",
                        # Dấu xác nhận: file đúng kích thước này đã qua kiểm tra lúc nén.
                        "xac_nhan_tep": self._dau_xac_nhan(
                            f, do_dai, ngan_hon_youtube=v.id in self._ngan_hon_youtube),
                    }
                    if v.upload_date_raw:
                        # Báo cáo V2: ngày nguyên bản của yt-dlp, ghi THÊM cho entry mới tải.
                        entry["upload_date_raw"] = v.upload_date_raw
                    # Chỉ ghi entry của video vừa tải, gộp vào bản mới nhất — không ghi
                    # đè cả file bằng bản đọc từ đầu lượt sync (audit TCP-03).
                    # Thứ tự: file đã kiểm → metadata → archive. Đứt giữa chừng thì lượt
                    # sau đối soát tại chỗ được (`_doi_soat`), không phải tải lại.
                    td.giai_doan(GD_LUU)
                    self.cap_nhat_meta({os.path.basename(f): entry}, thay_ca_entry=True)
                    self._mark_done(v.id)
                    kq["moi"] += 1
                    da_tai_luot_nay.add(v.id)
                    ten_moi[v.id] = os.path.basename(f)
                    byte_nen = None
                    with contextlib.suppress(OSError):
                        byte_nen = os.path.getsize(f)
                    td.video_xong("moi", media_s=do_dai, byte_nen=byte_nen)
                    for ten_cu, _ in nghi.get(v.id, []):
                        cu = os.path.join(self.dest, ten_cu)
                        if os.path.exists(cu) and os.path.normcase(cu) != os.path.normcase(f):
                            try:
                                self._luu_vao_hong(cu, v.id, giu_ban_goc=False)
                                self._da_cach_ly.append(ten_cu)
                            except OSError as e:
                                loi.append(f"Không chuyển được {ten_cu} vào "
                                           f"{THU_MUC_HONG}: {e}")
                except DaHuyDongBo:
                    kq["da_huy"] = True
                except Exception as e:  # noqa: BLE001
                    # giai_thich_loi: bỏ mã màu ANSI của yt-dlp (Streamlit hiện ra rác)
                    # và nói rõ trường hợp nào là YouTube chặn chứ không phải tool hỏng.
                    # Video lỗi KHÔNG vào archive/metadata (chỉ ghi sau khi tải + kiểm xong) — lượt sau thử lại.
                    f_loi = self.phien.ghi_loi(e, "download", v.id)
                    td.video_xong("loi", loai=f_loi.category, ly_do=f_loi.human_message_vi)
                    if f_loi.category in LOAI_MAY:
                        # Ổ kho đầy / không ghi được: video nào sau cũng hỏng y hệt — dừng cả lượt, câu nêu thư mục.
                        raise loi_may(f_loi, self.dest) from e
                    kq["so_loi"] += 1
                    if f_loi.category == AGE_RESTRICTED:
                        kq["gioi_han_tuoi"] += 1
                    elif f_loi.category == MEMBERS_ONLY:
                        kq["chi_hoi_vien"] += 1
                    if f_loi.category in (AGE_RESTRICTED, MEMBERS_ONLY):
                        # Chỉ hạn chế của TỪNG video vào sổ; bot-check/429/mạng/cookie hỏng thì không (thử lại bình
                        # thường ở lượt sau, cầu dao lo phần dừng).
                        han_che_moi[v.id] = {"loai": f_loi.category, "ngu_canh": ngu_canh,
                                             "luc": datetime.now().isoformat(timespec="seconds"),
                                             "tieu_de": v.title[:80]}
                    loi.append(f"{v.title[:40]}: "
                               f"{giai_thich_loi(e, self.cau_hinh_mang.co_cookie)}")
                finally:
                    if viec.giu_cong_nen:
                        self._cong_nen.release()

            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="dong_bo_kenh") as tho, \
                    _huy_khi_ra_giua_chung(self, dang):
                for i, v in enumerate(can_tai):
                    while len(dang) >= 2:
                        xong_mot()
                    if kq["da_huy"] or (cancel_check and cancel_check()):
                        kq["da_huy"] = True
                        break
                    if self.phien.mo:
                        # YouTube đã chặn (bot-check, 429, 403 lặp lại…): không tải tiếp hàng trăm
                        # video còn lại. Kho giữ nguyên; lần đồng bộ sau tải tiếp phần còn thiếu.
                        kq["chan_youtube"] = self.phien.thong_bao_dung()
                        loi.append(f"{kq['chan_youtube']} Còn {len(can_tai) - i} video chưa tải.")
                        break
                    bao(0.02 + 0.96 * i / max(1, len(can_tai)),
                        f"[{i+1}/{len(can_tai)}] {v.title[:60]}")
                    td.video_bat_dau(i + 1, len(can_tai), v.id, v.title)
                    viec = _ViecVideo(v)
                    viec.tuong_lai = tho.submit(self._chay_viec, viec)
                    dang.append(viec)
                    while not viec.tai_xong.wait(0.1) and not viec.tuong_lai.done():
                        if len(dang) > 1 and dang[0].tuong_lai.done():
                            xong_mot()
                    if not viec.tai_xong.is_set():
                        # Tải hỏng: chốt theo đúng thứ tự trước khi sang video kế tiếp.
                        while dang:
                            xong_mot()
                while dang:
                    xong_mot()
            if self.phien.mo and not kq["chan_youtube"]:
                # Cầu dao mở ở chính video cuối cùng: vẫn phải nói rõ cho người dùng.
                kq["chan_youtube"] = self.phien.thong_bao_dung()
            if self.data_dir:
                # SAU mọi lượt tải, ngoài đường tải + nén song song (D-35); cả khi Dừng / cầu dao mở giữa chừng.
                try:
                    self._ghi_ngay_dang_api(ten_moi)
                except Exception as e:  # noqa: BLE001 — chỉ là phần thêm: không làm hỏng lượt đã tải xong
                    loi.append(f"Không ghi được ngày đăng (YouTube Data API) vào clips_meta.json: {e}")
        finally:
            kq["da_cach_ly"] = list(self._da_cach_ly)
            kq["youtube"] = self.phien.tom_tat()
            kq["chua_thu"] = max(0, kq["can_tai"] - kq["moi"] - kq["so_loi"] - kq["han_che_bo_qua"])
            if kq["da_huy"]:
                kq["trang_thai"] = DONG_BO_DA_HUY
            elif self.phien.mo:
                kq["trang_thai"] = DONG_BO_BI_CHAN
            elif kq["so_loi"] or kq["chua_thu"] or kq["han_che_bo_qua"] or kq["so_loi_doi_soat"]:
                kq["trang_thai"] = DONG_BO_MOT_PHAN
            ma_xt, cau_xt = self.phien.trang_thai_dang_nhap(self.cau_hinh_mang.co_cookie)
            kq["xac_thuc"] = {"nguon": self.cau_hinh_mang.nguon_cookie_hieu_luc, "trang_thai": ma_xt, "cau": cau_xt,
                              **self.phien.bang_chung_dang_nhap()}
            if han_che_moi or (da_tai_luot_nay & set(self._doc_so_han_che())):
                try:
                    self._ghi_so_han_che(han_che_moi, da_tai_luot_nay)
                except Exception as e:  # noqa: BLE001 — sổ phụ: không ghi được thì lượt sau chỉ thử lại
                    loi.append(f"Không ghi được sổ video bị hạn chế ({TEP_HAN_CHE}): {e}")
            td.dang_nhap(cau_xt)
            td.ket_thuc(kq["trang_thai"], kq["chan_youtube"])
            kq["hieu_suat"] = td.tom_tat()
            # Chỉ dọn thư mục tạm CỦA LƯỢT NÀY.
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            with contextlib.suppress(OSError):
                os.rmdir(self.tmp_goc)          # chỉ xoá được khi đã rỗng
        bao(1.0, {DONG_BO_DAY_DU: "Đồng bộ xong.",
                  DONG_BO_MOT_PHAN: f"Đồng bộ xong MỘT PHẦN: {kq['so_loi']} video lỗi, {kq['han_che_bo_qua']} video "
                                    f"bị hạn chế chưa tải, {kq['so_loi_doi_soat']} file chưa ghi đủ metadata và sổ đã tải, "
                                    "lượt sau làm tiếp.",
                  DONG_BO_BI_CHAN: f"Đồng bộ DỪNG giữa chừng: {kq['chua_thu']} video chưa thử.",
                  DONG_BO_DA_HUY: "Đã dừng đồng bộ theo yêu cầu."}[kq["trang_thai"]])
        return kq

    def _don_tam_cu(self) -> None:
        """Dọn thư mục tạm của các lượt đã chết từ lâu (máy tắt giữa chừng).

        Không đụng thư mục tạm còn mới: có thể là của một lượt khác đang chạy.
        """
        if not os.path.isdir(self.tmp_goc):
            return
        han = time.time() - HAN_DON_TAM_CU_S
        for ten in os.listdir(self.tmp_goc):
            p = os.path.join(self.tmp_goc, ten)
            if os.path.normcase(p) == os.path.normcase(self.tmp_dir):
                continue
            with contextlib.suppress(OSError):
                if os.path.getmtime(p) < han:
                    if os.path.isdir(p):
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        os.remove(p)

    @staticmethod
    def _dau_xac_nhan(path: str, do_dai: Optional[float], *,
                      ngan_hon_youtube: bool = False) -> dict:
        dau = {"kich_thuoc": os.path.getsize(path)}
        if do_dai:
            dau["do_dai"] = round(float(do_dai), 3)
        if ngan_hon_youtube:
            # Đã tải lại và nhận cùng độ dài: âm thanh YouTube ngắn hơn lengthSeconds THẬT.
            dau["am_thanh_ngan_hon_youtube"] = True
        return dau

    def _doi_soat(self, can_doi_soat: Mapping) -> int:
        """File đã kiểm đạt mà chưa có dấu xác nhận (đứt sau khi đặt file, kho cũ, hoặc
        chép tay vào kho): bổ sung TẠI CHỖ từ tên file + số đo, không gọi YouTube.

        Chỉ đóng dấu ``xac_nhan_tep`` khi có độ dài THAM CHIẾU để so: không có thì một file
        bị cắt cụt mà ffprobe vẫn đọc được sẽ được tin vĩnh viễn (phản biện TCP-10).
        """
        if not can_doi_soat:
            return 0
        viec = {}
        for vid, (ten, do_dai, *them) in can_doi_soat.items():
            khoa = them[0] if them else None
            co_tham_chieu = bool(them[1]) if len(them) > 1 else True
            with contextlib.suppress(OSError):
                viec[vid] = (ten, khoa, do_dai, co_tham_chieu,
                             self._dau_xac_nhan(os.path.join(self.dest, ten), do_dai))

        def gop(meta: dict) -> int:
            so = 0
            theo_ten = self._chi_muc_meta_theo_ten(meta)
            for vid, (ten, khoa, do_dai, co_tham_chieu, xac_nhan) in viec.items():
                if khoa not in meta:
                    khoa = ten if ten in meta else theo_ten.get(os.path.normcase(ten))
                muc = meta.get(khoa) if khoa else None
                truoc = json.dumps(muc, sort_keys=True, ensure_ascii=False)
                if not isinstance(muc, dict):
                    phan = filename_fallback_parts(ten)
                    muc = meta[ten] = {
                        "id": vid,
                        "title": str(phan.get("title") or ""),
                        "url": str(phan.get("url") or f"https://youtu.be/{vid}"),
                        "upload_date": str(phan.get("upload_date") or ""),
                        "duration": None,
                    }
                if co_tham_chieu:
                    # Chưa có tham chiếu bên ngoài thì file chưa được kiểm đủ: không ghi số
                    # đo của nó thành metadata để khỏi bị dùng làm "tham chiếu" về sau.
                    # File đã ĐỔI so với dấu cũ (thay bản cụt bằng bản đủ mà chưa kịp ghi metadata): số đo cũ là của file
                    # khác — resolver ưu tiên `duration_media` nên phải lấy số đo mới (audit tổng 11/11).
                    if do_dai and (not _so_duong(muc.get("duration_media")) or muc.get("xac_nhan_tep") != xac_nhan):
                        muc["duration_media"] = round(float(do_dai), 3)
                    muc["xac_nhan_tep"] = xac_nhan
                # Chỉ đếm mục THẬT SỰ đổi: file không có tham chiếu bị kiểm lại mỗi lượt mà
                # không đổi gì, báo "đã bổ sung N file" mãi là sai (phản biện vòng 3).
                if json.dumps(muc, sort_keys=True, ensure_ascii=False) != truoc:
                    so += 1
            return so

        so = cap_nhat_json(self.meta_file, gop, mac_dinh={})
        self._mark_done_nhieu(list(viec))
        return so

    def _ghi_ngay_dang_api(self, ten_theo_ma: Mapping) -> None:
        """MỘT ``youtube_api.lay_video`` (lô 50) cho các video vừa tải → gộp ĐÚNG trường ``published_at`` vào mục
        ``clips_meta.json`` của chúng (D-51). Tên file, ``upload_date``/``upload_date_raw`` của yt-dlp giữ nguyên; không
        khoá / API lỗi / cầu dao yt-dlp mở (``lay_video`` tự không gửi) → không ghi gì. Gọi mạng TRƯỚC khi giữ khoá JSON.
        Không trao cờ Dừng: video đã tải trước khi bấm Dừng vẫn có ngày (một yêu cầu, giới hạn bởi timeout mạng)."""
        kq = youtube_api.lay_video(self.phien, self.data_dir, list(ten_theo_ma))
        ngay = {ten_theo_ma[ma]: video["published_at"] for ma, video in kq.thong_tin.items()}

        def gop(meta: dict) -> None:
            for ten, gia_tri in ngay.items():
                if isinstance(meta.get(ten), dict):
                    meta[ten]["published_at"] = gia_tri

        if ngay:
            cap_nhat_json(self.meta_file, gop, mac_dinh={})

    # ---------- khôi phục / đối chiếu ----------

    def quet_id_tren_dia(self) -> dict:
        """
        Quét thư mục kho, lấy ID video từ phần [ID] trong tên file.
        Dùng để khôi phục khi downloaded.txt bị mất/hỏng, hoặc để đối chiếu.
        Trả về {video_id: ten_file}.
        """
        kq = {}
        if not os.path.isdir(self.dest):
            return kq
        for f in os.listdir(self.dest):
            if not f.lower().endswith("." + AUDIO_EXT):
                continue
            m = RE_ID_TEN_FILE.search(f)
            if m:
                kq[m.group(1)] = f
        return kq

    def kiem_tep_tren_dia(self, thoi_luong_theo_id: Optional[Mapping] = None, *,
                          progress: Optional[Callable] = None,
                          cancel_check: Optional[Callable] = None) -> dict:
        """Phân loại file audio ở gốc kho — CHỈ ĐỌC, không ghi/xoá gì (audit TCP-10).

        * ``hop_le``: ``{id: tên file}`` — đã xác nhận, hoặc vừa kiểm đạt;
        * ``can_doi_soat``: ``{id: (tên file, độ dài, khoá metadata, có_tham_chiếu)}`` —
          kiểm đạt nhưng chưa có dấu xác nhận: ``sync`` bổ sung tại chỗ;
        * ``nghi_hong``: ``{id: [(tên file, lý do)]}`` — rỗng, ffprobe không đọc được, hoặc
          ngắn bất thường so với độ dài tham chiếu.

        "Đã xác nhận" CHỈ là dấu ``xac_nhan_tep`` khớp kích thước file (và không ngắn bất
        thường so với tham chiếu). Không tin "có trong archive + có trong metadata": hai sổ
        đó do nút «Dựng lại danh sách đã tải» và «Vá metadata» tạo được cho cả file hỏng.
        File chưa có dấu (kho cũ) bị ffprobe MỘT lần rồi được đóng dấu; các lượt sau không
        probe lại. Độ dài tham chiếu: danh sách kênh, rồi ``duration`` trong metadata — không
        bao giờ là số đo của chính file. ``progress(i, n, tên)`` báo từng file phải kiểm; ``cancel_check``
        được hỏi trước mỗi lần kiểm (ném ``DaHuyDongBo``).
        """
        kq = {"hop_le": {}, "can_doi_soat": {}, "nghi_hong": {}}
        if not os.path.isdir(self.dest):
            return kq
        tham_chieu_kenh = dict(thoi_luong_theo_id or {})
        meta = self.load_meta()
        if not isinstance(meta, dict):
            meta = {}
        theo_ten = self._chi_muc_meta_theo_ten(meta)
        can_kiem = []
        for f in sorted(os.listdir(self.dest)):
            if not f.lower().endswith("." + AUDIO_EXT):
                continue
            path = os.path.join(self.dest, f)
            m = RE_ID_TEN_FILE.search(f)
            if not m or not os.path.isfile(path):
                continue
            vid = m.group(1)
            khoa = f if f in meta else theo_ten.get(os.path.normcase(f))
            muc = meta.get(khoa) if khoa else None
            # Tham chiếu chỉ lấy từ nguồn BÊN NGOÀI file: danh sách kênh, rồi `duration`
            # (lengthSeconds) trong metadata. KHÔNG dùng `duration_media` — số đo của chính
            # file đó (đối soát, «kiem_thoi_luong --sua» ghi ra): file cụt so với chính nó
            # thì luôn đạt, rồi được đóng dấu tin cậy vĩnh viễn (phản biện vòng 2).
            tham_chieu = _so_duong(tham_chieu_kenh.get(vid))
            if not tham_chieu and isinstance(muc, Mapping):
                tham_chieu = _so_duong(muc.get("duration"))
            if self._da_xac_nhan(path, muc, tham_chieu):
                kq["hop_le"][vid] = f
            else:
                can_kiem.append((f, path, vid, khoa, tham_chieu))
        for i, (f, path, vid, khoa, tham_chieu) in enumerate(can_kiem, 1):
            if cancel_check and cancel_check():
                raise DaHuyDongBo("Đã huỷ theo yêu cầu trong lúc kiểm file trên đĩa.")
            if progress:
                progress(i, len(can_kiem), f)
            do_dai, ly_do = self.kiem_file_audio(path, tham_chieu)
            if ly_do:
                kq["nghi_hong"].setdefault(vid, []).append((f, ly_do))
            else:
                kq["hop_le"][vid] = f
                kq["can_doi_soat"][vid] = (f, do_dai, khoa, tham_chieu > 0)
        return kq

    @staticmethod
    def _chi_muc_meta_theo_ten(meta: Mapping) -> dict:
        """``normcase(tên file) -> khoá``: kho cũ có thể dùng ĐƯỜNG DẪN làm khoá
        (resolver vẫn đọc được). Không tra kiểu này thì file của kho đó bị coi là lạ và
        lượt đối soát đẻ thêm một entry khoá theo tên file, nghèo dữ liệu hơn bản cũ."""
        chi_muc: dict = {}
        for khoa in meta:
            if isinstance(khoa, str):
                chi_muc.setdefault(os.path.normcase(basename_compatible(khoa)), khoa)
        return chi_muc

    @staticmethod
    def _da_xac_nhan(path: str, muc, tham_chieu_s: float = 0.0) -> bool:
        """Dấu ``xac_nhan_tep`` khớp kích thước file và không ngắn bất thường."""
        dau = muc.get("xac_nhan_tep") if isinstance(muc, Mapping) else None
        if not isinstance(dau, Mapping):
            return False
        try:
            if int(dau.get("kich_thuoc")) != os.path.getsize(path):
                return False
        except (TypeError, ValueError, OSError):
            return False
        do_dai = _so_duong(dau.get("do_dai"))
        if dau.get("am_thanh_ngan_hon_youtube"):
            # Độ ngắn đã được chứng minh bằng hai lần tải: lengthSeconds không còn là thước
            # đo. Kích thước khớp dấu là đủ — file khác đi thì đã bị loại ở trên.
            return bool(do_dai)
        return not (do_dai and ChannelSync._nguon_ngan_bat_thuong(do_dai, tham_chieu_s))

    def _ma_chi_trong_so(self, tep: Mapping) -> set:
        """Mã có trong sổ đã tải (archive) mà ở gốc kho KHÔNG có file nào của nó — cả hợp lệ lẫn nghi hỏng.

        Archive chỉ là sổ tay: mã có file nghi hỏng thì vẫn phải tải lại. Mã KHÔNG có file thì đồng bộ không tải lại
        (người dùng có thể đã chủ ý xoá, hoặc chuyển file vào thư mục con — engine vẫn lấy vân tay ở đó), nhưng cũng
        không phải «có sẵn». ``sync`` và ``kiem_tra_thieu`` dùng CHUNG hàm này để «Kiểm tra còn thiếu» không hứa tải
        video mà đồng bộ sẽ bỏ qua (audit D-7). Muốn tải lại: «Dựng lại danh sách đã tải» (``sua_archive``)."""
        return self.done_ids() - set(tep["hop_le"]) - set(tep["nghi_hong"])

    def sua_archive(self) -> dict:
        """
        Dựng lại downloaded.txt từ các file THỰC SỰ đang có trên đĩa.
        Dùng khi: tải bị đứt giữa chừng, archive mất/hỏng, hoặc file bị xoá thủ công.
        An toàn tuyệt đối — chỉ ghi lại file text, không đụng vào file audio.
        """
        # Tên tạm DUY NHẤT + khoá thư mục: hai process sửa archive cùng lúc không còn
        # dùng chung một file `.tmp` (cùng kiểu lỗi với audit TCP-03).
        with khoa_json(self.archive):
            # Chụp đĩa TRONG khoá: chụp trước thì video một lượt đồng bộ khác vừa đặt + ghi sổ bị xoá khỏi sổ (audit tổng 11/11).
            tren_dia = self.quet_id_tren_dia()
            cu = self.done_ids()
            file_tam = f"{self.archive}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            try:
                with open(file_tam, "w", encoding="utf-8") as f:
                    for vid in sorted(tren_dia):
                        f.write(f"youtube {vid}\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(file_tam, self.archive)
            except BaseException:
                try:
                    if os.path.exists(file_tam):
                        os.remove(file_tam)
                except OSError:
                    pass
                raise
        return {
            "tren_dia": len(tren_dia),
            "archive_cu": len(cu),
            "ma_bi_ghi_thua": sorted(cu - set(tren_dia))[:20],  # có trong archive mà mất file
            "ma_bi_thieu": sorted(set(tren_dia) - cu)[:20],     # có file mà archive quên
        }

    def kiem_tra_thieu(self, url: str, limit: Optional[int] = None) -> dict:
        """
        Đối chiếu kênh YouTube với thư mục kho: còn thiếu đúng những video nào.
        Không tải gì cả — chỉ đọc danh sách.
        """
        ds = self.list_channel(url, limit, cau_hinh_mang=self.cau_hinh_mang,
                               phien_youtube=self.phien)
        tren_dia = self.quet_id_tren_dia()
        # File nghi hỏng tính là CÒN THIẾU — lượt đồng bộ sẽ tải lại nó (audit TCP-10).
        tep = self.kiem_tep_tren_dia({v.id: v.duration for v in ds})
        # Cùng cách phân loại với `sync`: mã chỉ có trong sổ (không có file) KHÔNG phải «còn thiếu» — đồng bộ sẽ không
        # tải nó — mà được báo riêng (audit D-7).
        chi_trong_so = self._ma_chi_trong_so(tep)
        trong_so = [v for v in ds if v.id in chi_trong_so]
        chua_co = [v for v in ds if v.id not in tep["hop_le"] and v.id not in chi_trong_so]
        tran_giay = tran_clip_giay(self.dest)
        thieu = [v for v in chua_co if v.duration <= tran_giay]
        return {"tong_kenh": len(ds), "co_roi": len(ds) - len(chua_co) - len(trong_so),
                "thieu": thieu, "trong_so_khong_file": trong_so,
                "qua_dai": [v for v in chua_co if v.duration > tran_giay], "gio_toi_da": tran_giay // 3600,
                "thua": [f for i, f in tren_dia.items()
                         if i not in {v.id for v in ds}],
                "nghi_hong": [f"{ten}: {ly_do}" for ds_tep in tep["nghi_hong"].values()
                              for ten, ly_do in ds_tep]}

    # ---------- dung lượng ----------

    def thong_ke(self) -> dict:
        files = [f for f in os.listdir(self.dest)
                 if f.lower().endswith("." + AUDIO_EXT)] if os.path.isdir(self.dest) else []
        tong = sum(os.path.getsize(os.path.join(self.dest, f)) for f in files)
        return {"so_file": len(files), "dung_luong_mb": tong / 1024 / 1024}
