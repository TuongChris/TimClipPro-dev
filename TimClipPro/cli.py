# -*- coding: utf-8 -*-
r"""
cli.py — Giao diện DÒNG LỆNH, dùng CHUNG engine.py với giao diện web.
Hữu ích khi bạn muốn chạy tự động theo lịch (Task Scheduler) mà không cần mở trình duyệt.

  python cli.py kenh     "https://youtube.com/@TenKenh" --kho "D:\KhoClipGoc"
  python cli.py taodb    "D:\ClipGoc"
  python cli.py themclip "D:\ClipMoi"
  python cli.py youtube  https://youtu.be/xxx https://youtu.be/yyy
  python cli.py youtube  --file links.txt
  python cli.py file     "D:\VideoDai\a.mp4"
  python cli.py file     "D:\VideoDai"          (quét cả thư mục)
  python cli.py watch
"""
import argparse
import contextlib
import os
import sys
import time
import uuid

import bao_cao_v2
import don_dep
import lich_su
import lich_tuan
import maintenance_gate
import nhat_ky
import outbox
import runtime_paths
import sheet_destinations
import watch
from channel import ChannelSync
from clip_metadata import configure_metadata_logging
from dung_lai import YeuCauDung, mtime_file_dung_cu
from khoa import DangChayRoi
from luu_tru import LoiDuLieu
from engine import (Engine, LoiLuuBen, SoKhoHong, liet_ke_media, mo_ta_pham_vi,
                    thu_muc_data_mac_dinh)
from truy_cap_youtube import LoiTruyCapYouTube, dong_trang_thai_api
from ytdlp_chung import CauHinhMang

# Mã thoát cho lịch chạy (Task Scheduler, GiamSat.bat, ChayMayPhu.bat chuyển nguyên mã ra):
# 0 xong · 1 lỗi · 2 bận (tool.lock) · 3 YouTube CHẶN truy cập (bot-check, 429, cookie hỏng,
# đăng nhập/403 lặp lại) — chạy lại sau khi nghỉ/sửa cookie, không phải lỗi tool.
MA_THOAT_YOUTUBE_CHAN = 3


def _thoat_neu_youtube_chan(thong_bao: str) -> None:
    """In lý do (đã che bí mật) và thoát mã 3 nếu lượt vừa rồi bị YouTube chặn."""
    if thong_bao:
        print(f"\nYOUTUBE CHẶN TRUY CẬP: {thong_bao}", file=sys.stderr)
        raise SystemExit(MA_THOAT_YOUTUBE_CHAN)


def _in_dong_api(so) -> None:
    """Dòng «API YouTube: …» (D-51) — không in gì khi lượt không đụng tới API (không có khoá); không đổi mã thoát."""
    dong = dong_trang_thai_api(so)
    if dong:
        print(dong)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

configure_metadata_logging()


def in_tien_do(pct, msg):
    sys.stdout.write(f"\r[{pct*100:5.1f}%] {msg[:90]:<90}")
    sys.stdout.flush()


def _file_dung_mac_dinh() -> str:
    # Cùng bộ phân giải với Engine của lượt watch — trước đây cố định `<mã>/data/DUNG` nên
    # `dung` và `watch` lệch nhau khi đặt TIMCLIP_DATA_DIR (AUD-004/185).
    return os.path.join(runtime_paths.resolve().data_dir, "DUNG")


def _y_dinh_lenh(eng: Engine, a, *, lo_id: str = ""):
    """Ý định gửi của một lệnh CLI từ --destination (+ --sheet nếu có, phải khớp nhau)."""
    return sheet_destinations.y_dinh_cho_luot(
        eng.sqlite_file, installation_id=eng.installation_id(),
        workspace=eng.runtime.workspace, khoa_mac_dinh=eng.runtime.khoa_google_mac_dinh,
        dich_id=getattr(a, "destination", "") or "", sheet_link=a.sheet,
        schema_id=(sheet_destinations.SCHEMA_DOC if a.dang_doc
                   else sheet_destinations.SCHEMA_NGANG), lo_id=lo_id)


def _in_tong_ket_gui(tt: dict, so_dong: int = -1) -> int:
    """In số việc gửi theo trạng thái; trả mã thoát (1 nếu có việc bị chặn / không rõ)."""
    cho = sum(tt[t] for t in (outbox.PENDING, outbox.RETRY_WAIT, outbox.CLAIMED, outbox.SENDING))
    print(f"===> Google Sheets: đã gửi {tt[outbox.SENT]} việc"
          + (f" ({so_dong} dòng)" if so_dong >= 0 else "")
          + f", còn chờ {cho}, bị chặn {tt[outbox.BLOCKED_CONFIG] + tt[outbox.BLOCKED_REPORT]},"
          f" không rõ {tt[outbox.UNKNOWN]}.")
    if cho:
        print("     Việc còn chờ đã lưu bền — lần chạy sau (hoặc ứng dụng) gửi tiếp.")
    if tt[outbox.UNKNOWN]:
        print("     Việc KHÔNG RÕ: đối soát trên Sheet rồi xác nhận trong ứng dụng "
              "(mục «📤 Gửi Google Sheets»); tool không tự gửi lại.")
    return 1 if (tt[outbox.BLOCKED_CONFIG] or tt[outbox.BLOCKED_REPORT] or tt[outbox.UNKNOWN]) else 0


def _lenh_dich_va_gui(a) -> None:
    """`dich`: liệt kê hồ sơ đích + binding khoá; `gui`: chạy người gửi tới khi hết việc tới hạn
    (hoặc hết --cho giây). Không dựng Engine (khỏi nạp kho)."""
    rt = runtime_paths.resolve()
    db = os.path.join(rt.data_dir, "lichsu.db")
    lich_su.dam_bao_luoc_do(db)
    sheet_destinations.dinh_danh_may(db, mong_doi=rt.installation_id)
    if a.lenh == "dich":
        ds = sheet_destinations.ds_dich(db)
        if not ds:
            print("Chưa có hồ sơ đích nào — tạo trong ứng dụng, mục «📤 Gửi Google Sheets».")
        for d in ds:
            # Như giao diện (ui_gui_sheets._ve_ho_so): hồ sơ theo tên đã gửi thì mã tab là mã chốt ở
            # request ghi đầu của revision (gid_da_chot) — người gửi ghi vào ĐÚNG tab đó.
            tab = (d.worksheet_id if d.worksheet_id is not None
                   else d.gid_da_chot if d.gid_da_chot is not None
                   else "theo tên — chốt ở lần gửi đầu")
            print(f"{d.id}  [{d.trang_thai}]  {d.nhan}  (revision {d.phien_ban}, tab id {tab})")
        for x in sheet_destinations.ds_xac_thuc(db):
            print(f"binding «{x.ref}» → {x.principal} [{x.trang_thai}]")
        return
    da_gui_truoc = outbox.tom_tat(db)[outbox.SENT]
    tt = outbox.cho_gui_xong(db, rt.data_dir, None, han_s=max(0.0, a.cho))
    cho = sum(tt[t] for t in (outbox.PENDING, outbox.RETRY_WAIT, outbox.CLAIMED, outbox.SENDING))
    print(f"===> Lượt này đã gửi {tt[outbox.SENT] - da_gui_truoc} việc. Hàng đợi còn: chờ {cho}, "
          f"bị chặn {tt[outbox.BLOCKED_CONFIG] + tt[outbox.BLOCKED_REPORT]}, "
          f"không rõ {tt[outbox.UNKNOWN]}.")
    if tt[outbox.BLOCKED_CONFIG] or tt[outbox.BLOCKED_REPORT] or tt[outbox.UNKNOWN]:
        print("     Còn việc CẦN XỬ LÝ (bị chặn vì cấu hình / báo cáo lỗi / không rõ đã gửi) — xem mục «📤 Gửi Google "
              "Sheets» trong ứng dụng; tool không tự gửi lại việc không rõ.")
        raise SystemExit(1)
    raise SystemExit(0)


def _chay_lenh_watch(a, eng: Engine, moc_bat_dau: float | None = None) -> None:
    """Chạy nhánh watch; caller chịu trách nhiệm mở và đóng nhật ký."""
    watchlist_path = a.file or "watchlist.json"
    wl = watch.doc_watchlist(watchlist_path)
    # Đích gửi chốt TRƯỚC khi đăng ký tín hiệu dừng: hồ sơ sai là lỗi cấu hình ngay, không để lại gì.
    y_dinh_lenh = _y_dinh_lenh(eng, a) if (wl.muc and getattr(a, "destination", "")) else None
    file_dung = os.path.join(eng.data_dir, "DUNG")
    if moc_bat_dau is None:
        moc_bat_dau = time.time()
    dung_lai = YeuCauDung(eng, file_dung, moc_bat_dau=moc_bat_dau)
    cu = mtime_file_dung_cu(file_dung, moc_bat_dau)
    if cu is not None:
        print(f"Bỏ qua yêu cầu dừng cũ từ {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(cu))} "
              "(có trước khi lượt này bắt đầu).")
    dung_lai.bat_tin_hieu()
    if not wl.muc:
        print(
            f"Không có mục theo dõi trong {watchlist_path}.\n"
            "Hãy tạo file watchlist.json theo mẫu:\n"
            "{\n"
            '  "muc": [\n'
            "    {\n"
            '      "loai": "kenh",\n'
            '      "url": "https://www.youtube.com/@TenKenh",\n'
            '      "ghi_chu": "Kênh cần theo dõi",\n'
            '      "bat": true\n'
            "    },\n"
            "    {\n"
            '      "loai": "link",\n'
            '      "url": "https://youtu.be/dQw4w9WgXcQ",\n'
            '      "ghi_chu": "",\n'
            '      "bat": true\n'
            "    }\n"
            "  ],\n"
            '  "kho": "Kho mặc định",\n'
            '  "gioi_han_moi_lan": 20\n'
            "}"
        )
        dung_lai.don_file_dung()
        if not os.path.isfile(watchlist_path):
            # Lượt theo lịch mà KHÔNG có file (file hỏng đã bị đổi tên .hong.*): mã 0 thì Task Scheduler báo xanh mãi
            # trong khi không còn gì được giám sát (audit 09/11).
            print(f"\nLỖI: không thấy {watchlist_path} — không có gì được giám sát.", file=sys.stderr)
            raise SystemExit(1)
        return
    if a.gioi_han > 0:
        wl.gioi_han_moi_lan = a.gioi_han
    # Chỉ truyền khi bật, để lời gọi mặc định giữ đúng chữ ký cũ.
    them = {"quet_lai": True} if getattr(a, "quet_lai", False) else {}
    sheet_link = a.sheet
    if y_dinh_lenh is not None:
        # Hồ sơ đích tường minh. Có cả --sheet mà chỉ chỗ khác → lỗi rõ (y_dinh_cho_luot).
        them["y_dinh_gui"] = y_dinh_lenh
        sheet_link = ""
    try:
        bc = watch.chay_giam_sat(
            eng,
            wl,
            in_tien_do,
            sheet_link=sheet_link,
            dang_ngang=not a.dang_doc,
            dung_lai=dung_lai,
            **them,
        )
    finally:
        dung_lai.don_file_dung()
    print("\n" + bc.tom_tat())
    if getattr(bc, "ban", False):
        # Một tác vụ khác đang giữ tool.lock: "bận", không phải lỗi — cùng mã 2 như mọi
        # lệnh CLI khác (phản biện vòng 3).
        print("\nĐANG BẬN: " + "; ".join(bc.loi), file=sys.stderr)
        raise SystemExit(2)
    _thoat_neu_youtube_chan(getattr(bc, "chan_youtube", ""))
    if bc.loi:
        raise SystemExit(1)


def main():
    """Kho/lịch sử đang bị lượt khác giữ khoá thì báo gọn và thoát mã 2 — không in
    traceback như lỗi lập trình (phản biện vòng 2). Mã 2 để script lịch biết là "bận",
    khác lỗi thật (mã 1)."""
    try:
        _main()
    except DangChayRoi as e:
        print(f"\nĐANG BẬN: {e}\nHãy chờ lượt đang chạy xong rồi thử lại.",
              file=sys.stderr)
        raise SystemExit(2) from None
    except SoKhoHong as e:
        # Sổ đăng ký kho hỏng/mất: cần người khôi phục — báo gọn, không traceback.
        print(f"\nLỖI SỔ ĐĂNG KÝ KHO: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    except (runtime_paths.LoiRuntime, sheet_destinations.LoiDichGui) as e:
        # Cấu hình runtime/đích gửi sai: dừng rõ ràng, không đoán đường dẫn, không traceback.
        print(f"\nLỖI CẤU HÌNH: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    except LoiLuuBen as e:
        # Không ghi được lịch sử: lần quét chưa lưu, chưa xếp hàng gửi — báo rõ, không traceback.
        print(f"\nLỖI LƯU BỀN: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    except LoiDuLieu as e:
        # File dữ liệu (watchlist…) hỏng, đã giữ bản hỏng: báo gọn, mã 1 — không traceback.
        print(f"\nLỖI DỮ LIỆU: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    except lich_su.LoiLichSuHong as e:
        # lichsu.db hỏng (audit B-8): cần người kiểm/khôi phục — câu lỗi đã chỉ cách, không traceback.
        print(f"\nLỖI LỊCH SỬ: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    except LoiTruyCapYouTube as e:
        # Lỗi vận hành ĐÃ PHÂN LOẠI (liệt kê kênh bị chặn, link không phải video…): câu tiếng
        # Việt, không traceback. Bị chặn truy cập → mã 3; còn lại (link sai, video gỡ) → mã 1.
        if e.that_bai.la_loi_truy_cap:
            print(f"\nYOUTUBE CHẶN TRUY CẬP: {e}", file=sys.stderr)
            raise SystemExit(MA_THOAT_YOUTUBE_CHAN) from None
        print(f"\nLỖI YOUTUBE: {e}", file=sys.stderr)
        raise SystemExit(1) from None


def _main():
    ap = argparse.ArgumentParser(description="TimClip Pro — bản dòng lệnh")
    ap.add_argument(
        "lenh",
        choices=[
            "kenh",
            "dongbo-tuan",
            "taodb",
            "themclip",
            "youtube",
            "file",
            "watch",
            "vameta",
            "vametak",
            "dondep",
            "dung",
            "youtube-doctor",
            "dich",
            "gui",
        ],
    )
    ap.add_argument("muc", nargs="*", help="Thư mục / link / đường dẫn file")
    ap.add_argument(
        "--file",
        help=(
            "File link cho lệnh youtube; file watchlist cho lệnh watch "
            "(mặc định: watchlist.json)"
        ),
    )
    ap.add_argument("--ncores", type=int, default=1)
    ap.add_argument(
        "--kho",
        help="Thư mục kho clip gốc (dùng với lệnh kenh/vameta)",
    )
    ap.add_argument("--limit", type=int, help="Chỉ lấy N video mới nhất")
    ap.add_argument("--thu-lai-han-che", action="store_true",
                    help="(kenh) Thử lại cả video bị hạn chế (giới hạn tuổi / hội viên) đã gặp ở lượt trước")
    ap.add_argument("--sheet", default="", help="Link Google Sheet cho lệnh watch")
    ap.add_argument(
        "--destination",
        default="",
        help=("Mã hồ sơ đích Google Sheets cho youtube/file/watch — xem danh sách bằng: "
              "python cli.py dich"),
    )
    ap.add_argument(
        "--cho",
        type=float,
        default=60.0,
        help="Số giây tối đa chờ gửi Google Sheets (lệnh gui, youtube/file có --destination)",
    )
    ap.add_argument(
        "--gioi-han",
        type=int,
        default=0,
        help="Số video tối đa cho lệnh watch; 0 = dùng giá trị trong file",
    )
    ap.add_argument(
        "--dang-doc",
        action="store_true",
        help="Xuất báo cáo watch theo dạng dọc cũ",
    )
    ap.add_argument(
        "--quet-lai",
        action="store_true",
        help=(
            "Watch: quét lại cả video lịch sử nói đã kiểm xong với kho này "
            "(không xoá lịch sử)"
        ),
    )
    ap.add_argument(
        "--xem-truoc",
        action="store_true",
        help="Chỉ xem các file sẽ xóa với lệnh dondep",
    )
    ap.add_argument(
        "--log",
        action="store_true",
        help="Ghi song song console và file nhật ký cho lệnh watch",
    )
    ap.add_argument(
        "--network",
        metavar="URL",
        default="",
        help=("youtube-doctor: hỏi thông tin ĐÚNG MỘT video công khai để kiểm cookie/mạng "
              "(mặc định KHÔNG gọi mạng)"),
    )
    a = ap.parse_args()

    if a.lenh == "youtube-doctor":
        # Chẩn đoán chỉ đọc: KHÔNG dựng Engine (khỏi nạp kho, khỏi giành tool.lock), không gọi
        # Google; chỉ gọi YouTube khi người dùng tự đưa --network.
        import youtube_doctor

        raise SystemExit(youtube_doctor.chay(thu_muc_data_mac_dinh(), url_mang=a.network))

    if a.lenh in ("dich", "gui"):
        _lenh_dich_va_gui(a)
        return

    if a.lenh == "dung":
        file_dung = _file_dung_mac_dinh()
        os.makedirs(os.path.dirname(file_dung), exist_ok=True)
        with open(file_dung, "w", encoding="utf-8") as f:
            f.write("Yêu cầu dừng từ CLI.\n")
        print(f"Đã gửi yêu cầu dừng qua file: {file_dung}")
        return

    if a.lenh == "vameta":
        if not a.kho:
            ap.error("Lệnh vameta cần --kho trỏ tới thư mục kho clip gốc.")
        # Lệnh này cố tình KHÔNG dựng Engine (xem test_cli_watch), nhưng vẫn gọi
        # mạng một lượt mỗi video nên vẫn cần cookie và nhịp tải đã cấu hình.
        # Gọi mạng + ghi metadata của kho: là MỘT việc — vào cổng bảo trì (không chạy giữa lúc cập nhật).
        with maintenance_gate.CongBaoTri(thu_muc_data_mac_dinh()).viec("vá metadata kho (dòng lệnh)"):
            cs_meta = ChannelSync(
                a.kho,
                cau_hinh_mang=CauHinhMang.tu_file_cau_hinh(thu_muc_data_mac_dinh()),
                data_dir=thu_muc_data_mac_dinh(),     # khoá YouTube Data API nằm cạnh thư mục dữ liệu (D-51)
            )
            ket_qua = cs_meta.va_metadata(in_tien_do)
        print(
            f"\nXONG: đã vá {ket_qua['da_va']}/{ket_qua['tong']} mục metadata, "
            f"bỏ qua {ket_qua['bo_qua']} mục đã đủ, "
            f"bổ sung {ket_qua['da_them_tu_dia']} mục lấy từ tên file trên đĩa."
        )
        if ket_qua["loi"]:
            print("Lỗi:", *ket_qua["loi"], sep="\n  - ")
        phien_meta = getattr(cs_meta, "phien", None)
        if phien_meta is not None:
            _in_dong_api(phien_meta.tom_tat()["api"])
        _thoat_neu_youtube_chan(phien_meta.thong_bao_dung() if phien_meta is not None else "")
        return

    # Mốc lượt chạy chốt TRƯỚC khi nạp Engine: `cli.py dung` gõ lúc đang nạp kho vẫn dừng lượt này.
    moc_bat_dau = time.time()
    eng = Engine()
    eng.config.ncores = a.ncores
    # Cảnh báo lúc khởi động (sổ đăng ký kho hỏng/mất…): giao diện hiện ở thanh bên, CLI
    # trước đây không in gì nên người chạy lệnh không biết vì sao lệnh bị chặn.
    for canh_bao in getattr(eng, "canh_bao_khoi_dong", None) or []:
        print(f"⚠️ {canh_bao}", file=sys.stderr)

    if a.lenh == "vametak":
        ket_qua = eng.va_metadata_thieu(in_tien_do)
        print(
            f"\nXONG snapshot kho «{eng.kho_dang_dung}»: "
            f"đã vá {ket_qua['da_va']}/{ket_qua['tong']}, "
            f"không đổi {ket_qua['bo_qua']}, lỗi {len(ket_qua['loi'])}."
        )
        if ket_qua["loi"]:
            print("Lỗi:", *ket_qua["loi"][:20], sep="\n  - ")
        _in_dong_api((ket_qua.get("youtube") or {}).get("api"))
        _thoat_neu_youtube_chan(ket_qua.get("chan_youtube", ""))
        return

    if a.lenh == "dondep":
        # Xoá đệm + thư mục job quét mồ côi: là MỘT việc — vào cổng bảo trì.
        with maintenance_gate.vao_cong_cua(eng, "dọn đệm (dòng lệnh)"):
            ket_qua = don_dep.don_kho_dem(
                eng.dl_dir,
                max_gb=eng.config.dem_max_gb,
                max_ngay=eng.config.dem_max_ngay,
                thuc_hien=not a.xem_truoc,
            )
            if ket_qua.get("dang_chay_noi_khac"):
                raise DangChayRoi(ket_qua["canh_bao"][0])     # bận, không phải lỗi: mã 2 như mọi lệnh khác
            hanh_dong = "Sẽ xóa" if a.xem_truoc else "Đã xóa"
            print(
                f"Kho đệm: {ket_qua['tong_file']} file, "
                f"{ket_qua['tong_gb']:.3f} GB.\n"
                f"{hanh_dong}: {ket_qua['xoa_file']} file, "
                f"{ket_qua['xoa_gb']:.3f} GB."
            )
            if ket_qua.get("bo_qua_dang_dung"):
                print(f"Giữ lại {ket_qua['bo_qua_dang_dung']} file đệm đang có lượt quét dùng.")
            if ket_qua.get("trich_file"):
                giu = ket_qua["uoc_giu_gb"] if a.xem_truoc else ket_qua["trich_gb_giu"]
                print(f"{'Sẽ cắt giữ' if a.xem_truoc else 'Đã cắt giữ'} đoạn quanh mốc vi phạm của "
                      f"{ket_qua['trich_file']} file ({ket_qua['trich_gb_nguon']:.3f} GB → giữ "
                      f"{'khoảng ' if a.xem_truoc else ''}{giu:.3f} GB) ở {ket_qua['thu_muc_bang_chung']}.")
            if ket_qua.get("giu_chua_ro"):
                print(f"Giữ nguyên {ket_qua['giu_chua_ro']} file ({ket_qua['giu_chua_ro_gb']:.3f} GB) chưa có "
                      "trong lịch sử quét — không biết có là bằng chứng không.")
            for dong in ket_qua.get("canh_bao", []):
                print(f"Lưu ý: {dong}")
            # Thư mục job quét mồ côi: quét xong bình thường là engine tự xoá, nên còn
            # sót nghĩa là có lượt bị kill/crash. Mỗi thư mục giữ chunk WAV đã giải mã,
            # đo thật 246 MB đến 3,2 GB một cái — không dọn thì đầy ổ lúc nào không hay.
            job = don_dep.don_job_quet(
                os.path.join(eng.data_dir, "scan_jobs"),
                max_ngay=eng.config.dem_max_ngay,
                thuc_hien=not a.xem_truoc,
            )
            print(
                f"Thư mục job quét: {job['tong_job']} thư mục, "
                f"{job['tong_gb']:.3f} GB.\n"
                f"{hanh_dong}: {job['xoa_job']} thư mục, {job['xoa_gb']:.3f} GB."
            )
            if job["bo_qua_dang_chay"]:
                print(f"Giữ lại {job['bo_qua_dang_chay']} thư mục còn mới "
                      "(có thể đang có lượt quét chạy).")
            # Cùng lý do cho job dựng kho (mỗi bản làm việc là BẢN SAO cả kho) và file tiến độ
            # tải của ffmpeg: chỉ `finally` của job dọn, kill/crash bỏ qua nó (audit C-7).
            rac = don_dep.don_rac_job_tam(
                eng.data_dir,
                max_ngay=eng.config.dem_max_ngay,
                thuc_hien=not a.xem_truoc,
            )
            print(
                f"Bản làm việc dựng kho + tiến độ tải: {rac['tong_muc']} mục, "
                f"{rac['tong_gb']:.3f} GB.\n"
                f"{hanh_dong}: {rac['xoa_muc']} mục, {rac['xoa_gb']:.3f} GB."
            )
            if rac["bo_qua_dang_chay"]:
                print(f"Giữ lại {rac['bo_qua_dang_chay']} mục còn mới "
                      "(có thể đang dựng kho hoặc tải).")
            loi = ket_qua["loi"] + job["loi"] + rac["loi"]
            if loi:
                print("Lỗi:", *loi, sep="\n  - ")
        return

    if a.lenh == "watch":
        if a.log:
            nhat_ky.mo_nhat_ky(eng.out_dir)
        try:
            _chay_lenh_watch(a, eng, moc_bat_dau)
        finally:
            if a.log:
                nhat_ky.dong_nhat_ky()
        return

    if a.lenh == "dongbo-tuan":
        def dong_bo(url, thu_muc):
            cs = ChannelSync(
                thu_muc,
                player_clients=list(eng.config.ytdlp_player_clients),
                cau_hinh_mang=eng.cau_hinh_mang(),
                data_dir=eng.data_dir,
            )
            cs.nho_lich_tuan = False
            with maintenance_gate.vao_cong_cua(eng, "đồng bộ kênh"):
                return cs.sync(url, None, in_tien_do)

        def tim_kho(thu_muc):
            khoa_muc = lich_tuan.khoa_thu_muc(thu_muc)
            for k in eng.list_khos():
                muc = k.get("thu_muc", "")
                if (muc and muc.strip().strip('"').strip()
                        and k.get("co_van_tay")
                        and lich_tuan.khoa_thu_muc(muc) == khoa_muc):
                    return k["ten"]
            return ""

        def them_clip(ten, thu_muc):
            eng._ap_dung_kho(ten)
            return eng.build_database(thu_muc, "add", in_tien_do)

        bc = lich_tuan.chay_tuan(
            eng.data_dir, dong_bo=dong_bo, tim_kho=tim_kho, them_clip=them_clip
        )
        print("\nTóm tắt:")
        for dong in bc["dong"]:
            print(dong)
        if os.environ.get("TIMCLIP_CHO_DONG_CUA_SO") == "1":   # cửa sổ «Chạy ngay»: đọc xong kết quả mới đóng
            with contextlib.suppress(EOFError):
                input("\nBấm Enter để đóng cửa sổ...")
        if bc["ma_thoat"]:
            raise SystemExit(bc["ma_thoat"])
        return

    if a.lenh == "kenh":
        if not a.muc or not a.kho:
            ap.error('Dùng: python cli.py kenh "https://youtube.com/@Kenh" --kho "D:\\KhoClipGoc"')
        cs = ChannelSync(a.kho,
                         player_clients=list(eng.config.ytdlp_player_clients),
                         cau_hinh_mang=eng.cau_hinh_mang(), data_dir=eng.data_dir)
        with maintenance_gate.vao_cong_cua(eng, "đồng bộ kênh"):
            r = cs.sync(a.muc[0], a.limit, in_tien_do, thu_lai_han_che=a.thu_lai_han_che)
        trang_thai = {"DAY_DU": "XONG", "MOT_PHAN": "XONG MỘT PHẦN", "BI_CHAN": "DỪNG GIỮA CHỪNG",
                      "DA_HUY": "ĐÃ DỪNG"}.get(r.get("trang_thai", ""), "ĐÃ DỪNG" if r.get("da_huy") else "XONG")
        print(f"\n{trang_thai}: có sẵn {r['bo_qua']}, tải mới {r['moi']}, lỗi {r.get('so_loi', 0)}, "
              f"chưa thử {r.get('chua_thu', 0)}, bị hạn chế (chưa tải, không thử lại) {r.get('han_che_bo_qua', 0)}.")
        if r.get("han_che_bo_qua"):
            print("  Thử lại video bị hạn chế: thêm --thu-lai-han-che (tool tự thử lại khi đổi nguồn cookie).")
        if r.get("qua_dai"):
            from channel import GIO_CLIP_TOI_DA
            from scan_ui import CAU_QUA_DAI
            print(" ", CAU_QUA_DAI.format(n=r["qua_dai"], gio=r.get("gio_toi_da", GIO_CLIP_TOI_DA)))
        if r.get("trong_so_khong_file"):
            from scan_ui import CAU_TRONG_SO_KHONG_FILE
            print(" ", CAU_TRONG_SO_KHONG_FILE.format(n=r["trong_so_khong_file"]))
        for x in ("gioi_han_tuoi", "chi_hoi_vien"):
            if r.get(x):
                print(f"  {r[x]} video {'giới hạn độ tuổi' if x == 'gioi_han_tuoi' else 'chỉ hội viên'} bị bỏ qua.")
        if (r.get("xac_thuc") or {}).get("cau"):
            print(f"Đăng nhập YouTube: {r['xac_thuc']['cau']}")
        if r.get("canh_bao_cookie"):
            print(r["canh_bao_cookie"])
        from ui_tien_do_dong_bo import dong_hieu_suat
        for _muc, cau in dong_hieu_suat(r.get("hieu_suat")):
            print(cau)
        dong_api = dong_trang_thai_api((r.get("youtube") or {}).get("api"))
        if dong_api:
            print(dong_api)
        if r["loi"]:
            print("Lỗi:", *r["loi"][:10], sep="\n  - ")
        if r.get("nghi_hong"):
            print("File nghi hỏng/nén dở (đã tải lại; bản cũ chuyển vào _hong, không xoá):",
                  *r["nghi_hong"][:10], sep="\n  - ")
        if r.get("da_doi_soat"):
            print(f"Đã bổ sung metadata tại chỗ cho {r['da_doi_soat']} file có sẵn trên đĩa.")
        _thoat_neu_youtube_chan(r.get("chan_youtube", ""))
        print("Tiếp theo: python cli.py themclip \"%s\"" % a.kho)
        # Như các lệnh khác: đã dừng / có video lỗi / còn video chưa thử → mã 1, file .bat/lịch chạy biết mà làm lại. Chỉ còn
        # video bị hạn chế (hội viên, giới hạn tuổi) thì KHÔNG: lượt sau cũng không thử lại chúng nếu không có --thu-lai-han-che.
        if r.get("trang_thai") == "DA_HUY" or r.get("da_huy") or r.get("so_loi") or r.get("chua_thu"):
            raise SystemExit(1)
        return

    if a.lenh in ("taodb", "themclip"):
        if not a.muc:
            ap.error("Thiếu đường dẫn thư mục clip gốc.")
        r = eng.build_database(a.muc[0], "new" if a.lenh == "taodb" else "add", in_tien_do)
        from scan_ui import trang_thai_tao_van_tay

        # Chữ trạng thái theo KẾT QUẢ THẬT (audit F-4); mã thoát giữ nguyên — engine cố ý không raise (TCP-02).
        trang_thai = {"DA_HUY": "ĐÃ DỪNG", "KHONG_GHI_CO_LOI": "CHƯA BỔ SUNG ĐƯỢC CLIP NÀO",
                      "MOT_PHAN": "XONG MỘT PHẦN"}.get(trang_thai_tao_van_tay(r), "XONG")
        print(
            f"\n{trang_thai}: {r['da_xu_ly']}/{r['so_clip']} clip; "
            f"tạo mới {r.get('thanh_cong', r['da_xu_ly'])}, "
            f"đã có {r.get('bo_qua', 0)}, lỗi {r.get('that_bai', 0)} "
            f"trong {r['giay']:.0f} giây."
        )
        for canh_bao in r.get("canh_bao") or []:
            print(f"⚠️ {canh_bao}")
        for loi in (r.get("loi_file") or [])[:20]:
            print(f"   {loi}")
        return

    y_dinh = None
    if getattr(a, "destination", ""):
        y_dinh = _y_dinh_lenh(eng, a, lo_id=uuid.uuid4().hex)
        # Preflight khoá CỤC BỘ trước khi quét (như giao diện và Watch — audit B-2): chot_y_dinh không
        # đọc file khoá; khoá mất/sai tài khoản mà vẫn quét thì mọi việc gửi BLOCKED_CONFIG.
        ly_do_khoa = outbox.kiem_khoa_cuc_bo(eng.sqlite_file, y_dinh.dich)
        if ly_do_khoa:
            raise sheet_destinations.LoiDichGui(
                f"Đích «{y_dinh.dich.nhan}» chưa dùng được — {ly_do_khoa} Đã dừng TRƯỚC khi quét "
                "(muốn quét ngay mà không gửi thì bỏ --destination).")
    ghim = eng.ghim_y_dinh_gui(y_dinh) if y_dinh is not None else contextlib.nullcontext()

    if a.lenh == "youtube":
        nguon = list(a.muc)
        if a.file:
            with open(a.file, encoding="utf-8-sig") as f:
                nguon += [x.strip() for x in f
                          if x.strip() and not x.strip().startswith("#")]
        if not nguon:
            ap.error("Chưa có link nào. Dùng --file links.txt hoặc liệt kê link trực tiếp.")
        with maintenance_gate.vao_cong_cua(eng, "quét YouTube (dòng lệnh)"), ghim:
            ket = eng.scan_many(nguon, "youtube", in_tien_do)
    else:
        nguon = []
        for m in a.muc:
            nguon += liet_ke_media(m) if os.path.isdir(m) else [m]
        if not nguon:
            ap.error("Không tìm thấy file nào để quét.")
        with maintenance_gate.vao_cong_cua(eng, "quét file (dòng lệnh)"), ghim:
            ket = eng.scan_many(nguon, "file", in_tien_do)

    print("\n" + "=" * 78)
    for kq in ket:
        print(f"\n▸ {kq.source_name}")
        if kq.status != "ok":
            print(f"   LỖI: {kq.note}")
        elif not kq.matches:
            # Không bao giờ chỉ nói "không tìm thấy": phải chỉ ra tầng đã làm mất
            # kết quả, nếu không thì âm tính đúng trông y hệt một con bug.
            cd = getattr(kq, "chan_doan", None)
            if cd is None:
                print("   Không tìm thấy clip gốc nào.")
            else:
                pham_vi = mo_ta_pham_vi(kq) if kq.quet_mot_phan else ""   # audit F-3
                print(f"   Không có đoạn nào đạt tiêu chí. {cd.mat_o_dau(pham_vi)}")
                print(f"   Phễu: {cd.tom_tat()}")
                if cd.manh_nhat_bi_loai is not None:
                    print(f"   Mạnh nhất bị loại: {cd.manh_nhat_bi_loai.mo_ta()}")
                for mo_ta_toc_do in cd.da_thu_toc_do:
                    print(f"   Đã thử bù tốc độ: {mo_ta_toc_do}")
                if not cd.da_thu_toc_do and cd.ly_do_khong_bu_toc_do:
                    print(f"   Bù tốc độ: {cd.ly_do_khong_bu_toc_do}")
                for canh in cd.canh_bao:
                    print(f"   ⚠️ {canh}")
        cd = getattr(kq, "chan_doan", None)
        if kq.matches and cd is not None and cd.toc_do_tim_duoc:
            print(f"   🔎 Chỉ khớp sau khi bù tốc độ — {cd.toc_do_tim_duoc}")
        if kq.status == "ok" and kq.quet_mot_phan:
            # Dừng sớm / chỉ tải phần đầu / vùng lỗi: không để người đọc tưởng đã quét
            # trọn video (audit TCP-04/TCP-06).
            print(f"   ℹ️ Chưa quét trọn — {mo_ta_pham_vi(kq)}")
        for dong in dong_ket_qua(kq):
            print(dong)
        if bao_cao_v2.la_loi_bao_cao(getattr(kq, "bao_cao", None)):
            # Báo cáo V2 lỗi: bằng chứng khớp ở trên đã lưu lịch sử, nhưng KHÔNG vào CSV theo
            # bất kỳ luật nào (audit P1-02).
            print(f"   LỖI BÁO CÁO V2: {kq.bao_cao.thong_bao()}")
    xuat_duoc, loi_bao_cao = bao_cao_v2.tach_loi_bao_cao(ket)
    print("\n===> Báo cáo CSV:", eng.export_csv(xuat_duoc))
    if loi_bao_cao:
        print(f"===> KHÔNG xuất {len(loi_bao_cao)} kết quả: "
              + bao_cao_v2.thong_bao_ket_qua_loi(loi_bao_cao))
    ma_gui = 0
    if y_dinh is not None:
        print(f"===> Đích Google Sheets: {y_dinh.dich.nhan}")
        tt = outbox.cho_gui_xong(eng.sqlite_file, eng.data_dir, y_dinh.lo_id,
                                 han_s=max(0.0, a.cho))
        so_dong = sum(v.so_dong for v in outbox.ds_viec(
            eng.sqlite_file, lo_id=y_dinh.lo_id, trang_thai=(outbox.SENT,)))
        ma_gui = _in_tong_ket_gui(tt, so_dong)
    phien = getattr(eng, "phien_youtube_cuoi", None)
    if a.lenh == "youtube" and phien is not None:
        so = phien.tom_tat()
        print(f"===> Truy cập YouTube: {so['youtube_operations']} thao tác, "
              f"{so['metadata_requests']} lần lấy thông tin, {so['download_attempts']} lượt tải, "
              f"{so['retries']} lần thử lại, {so['skipped_by_breaker']} video chưa quét.")
        dong_api = dong_trang_thai_api(so.get("api"))     # D-51: không phải lỗi truy cập — không đổi mã thoát
        if dong_api:
            print(f"===> {dong_api}")
        _thoat_neu_youtube_chan(phien.thong_bao_dung())
    # Như Watch (audit B-11): quét lỗi hay báo cáo V2 lỗi là lỗi — mã 0 thì script/lịch tưởng đã xong (audit 09/11).
    if ma_gui or loi_bao_cao or any(kq.status != "ok" for kq in ket):
        raise SystemExit(ma_gui or 1)


def dong_ket_qua(kq) -> list:
    """Các dòng «• clip | mốc» của một kết quả quét. Báo cáo V2 hợp lệ: mốc «Đoạn vi phạm» — đúng mốc trong CSV, dòng
    tinh chỉnh từng giây dùng mốc đo từng giây (D-50); số đo vân tay chỉ in thêm, ghi rõ là chẩn đoán, khi có dòng đã
    tinh chỉnh. Luật cũ (``bao_cao`` None) hay V2 lỗi: số đo vân tay như trước."""
    van_tay = [f"   • {m.clip} | {m.start_hhmmss} → {m.end_hhmmss} | {m.hashes} hash ({m.confidence})"
               for m in kq.matches]
    bc = getattr(kq, "bao_cao", None)
    if bc is None or bao_cao_v2.la_loi_bao_cao(bc) or not bc.doan:
        return van_tay
    ra = [f"   • {d.goc.clip} | {bao_cao_v2.hien_thi_moc(d.giay_bat_dau)} → {bao_cao_v2.hien_thi_moc(d.giay_ket_thuc)}"
          f"{' (tinh chỉnh từng giây)' if d.da_tinh_chinh else ''} | {d.hashes} hash ({d.confidence})" for d in bc.doan]
    if bc.clip_khac:
        ra += ["   Các clip khác tìm thấy (đạt ngưỡng, ngoài báo cáo):"] + [
            "     · " + x for x in bao_cao_v2.dong_clip_khac(bc)]
    if any(d.da_tinh_chinh for d in bc.doan):
        ra += ["   Số đo vân tay của lượt quét (chẩn đoán — khiếu nại dùng mốc ở trên):"] + ["  " + x for x in van_tay]
    return ra


if __name__ == "__main__":
    main()
