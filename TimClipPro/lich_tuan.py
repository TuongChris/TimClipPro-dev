"""D-69: nhớ kênh theo thư mục, đồng bộ tuần tự rồi bổ sung đúng kho.

Windows Task Scheduler gọi CLI; module này không tự đăng ký lịch hệ điều hành.
"""

import os
from datetime import datetime
from urllib.parse import urlsplit

import khoa
import luu_tru
import truy_cap_youtube


def khoa_thu_muc(p: str) -> str:
    return os.path.normcase(os.path.abspath(p.strip().strip('"')))


def _mac_dinh() -> dict:
    return {"phien_ban": 1, "kenh": [], "lan_chay": {}}


def _tep(data_dir) -> str:
    return os.path.join(data_dir, "lich_dong_bo.json")


def _kiem_tra(du_lieu) -> dict:
    if not isinstance(du_lieu, dict):
        raise ValueError("Lịch đồng bộ phải là một đối tượng JSON.")
    if not isinstance(du_lieu.get("kenh"), list):
        raise ValueError("Mục «kenh» trong lịch đồng bộ phải là danh sách.")
    if not isinstance(du_lieu.get("lan_chay", {}), dict):
        raise ValueError("Mục «lan_chay» trong lịch đồng bộ phải là một đối tượng JSON.")
    for so, muc in enumerate(du_lieu["kenh"], 1):
        if not isinstance(muc, dict):
            raise ValueError(f"Lịch đồng bộ: hàng {so} phải là một đối tượng JSON.")
        for ten in ("thu_muc", "kenh_url"):
            if not isinstance(muc.get(ten), str):
                raise ValueError(f"Lịch đồng bộ: {ten} ở hàng {so} phải là chuỗi.")
        if not muc["thu_muc"].strip().strip('"').strip():
            raise ValueError(f"Lịch đồng bộ: thư mục ở hàng {so} đang trống.")
    return du_lieu


def doc(data_dir) -> dict:
    return _kiem_tra(luu_tru.doc_json_an_toan(_tep(data_dir), _mac_dinh()))


def _sua(data_dir, ham_sua) -> None:
    def sua_da_kiem_tra(du_lieu):
        ham_sua(_kiem_tra(du_lieu))

    os.makedirs(data_dir, exist_ok=True)
    luu_tru.cap_nhat_json(_tep(data_dir), sua_da_kiem_tra, mac_dinh=_mac_dinh())


def la_link_kenh(url: str) -> bool:
    if not isinstance(url, str):
        return False
    try:
        tach = urlsplit(url.strip())
        return tach.scheme in ("http", "https") and tach.hostname in (
            "youtube.com", "www.youtube.com", "m.youtube.com"
        )
    except ValueError:
        return False


def _muc_moi(thu_muc: str, kenh_url: str) -> dict:
    return {
        "thu_muc": thu_muc,
        "kenh_url": kenh_url,
        "bat": True,
        "lan_dong_bo": "",
        "cho_them_clip": False,
        "ket_qua": "",
    }


def nho_kenh(data_dir, thu_muc: str, kenh_url: str) -> None:
    if not isinstance(thu_muc, str) or not la_link_kenh(kenh_url):
        return
    thu_muc = thu_muc.strip().strip('"')
    if not thu_muc.strip():
        return
    kenh_url = kenh_url.strip()
    khoa_muc = khoa_thu_muc(thu_muc)

    def sua(du_lieu):
        for muc in du_lieu["kenh"]:
            if khoa_thu_muc(muc["thu_muc"]) == khoa_muc:
                if muc["kenh_url"] != kenh_url:   # kênh mới: mốc của kênh cũ không còn đúng
                    muc.update(kenh_url=kenh_url, lan_dong_bo="", ket_qua="")
                return
        du_lieu["kenh"].append(_muc_moi(thu_muc, kenh_url))

    _sua(data_dir, sua)


def dat_danh_sach(data_dir, hang: list[dict]) -> None:
    if not isinstance(hang, list):
        raise ValueError("Danh sách kênh phải là một danh sách các hàng.")
    danh_sach = []
    da_gap = set()
    for so, muc in enumerate(hang, 1):
        if not isinstance(muc, dict):
            raise ValueError(f"Dữ liệu ở hàng {so} không hợp lệ.")
        url = muc.get("kenh_url")
        if url is None or (isinstance(url, str) and not url.strip()):
            continue
        if not la_link_kenh(url):
            raise ValueError(f"Link kênh ở hàng {so} phải là link http(s) của YouTube.")
        thu_muc = muc.get("thu_muc")
        if not isinstance(thu_muc, str) or not thu_muc.strip().strip('"').strip():
            raise ValueError(f"Thư mục kho ở hàng {so} đang trống.")
        thu_muc = thu_muc.strip().strip('"')
        khoa_muc = khoa_thu_muc(thu_muc)
        if khoa_muc in da_gap:
            raise ValueError(f"Thư mục kho ở hàng {so} bị trùng với hàng trước.")
        da_gap.add(khoa_muc)
        moi = _muc_moi(thu_muc, url.strip())
        moi["bat"] = bool(muc.get("bat", False))
        danh_sach.append(moi)

    def sua(du_lieu):
        cu = {khoa_thu_muc(muc["thu_muc"]): muc for muc in du_lieu["kenh"]}
        for muc in danh_sach:
            truoc = cu.get(khoa_thu_muc(muc["thu_muc"]), {})
            muc["cho_them_clip"] = truoc.get("cho_them_clip", False)
            if truoc.get("kenh_url") == muc["kenh_url"]:   # đổi link = kênh mới, chưa từng đồng bộ
                muc["lan_dong_bo"] = truoc.get("lan_dong_bo", "")
                muc["ket_qua"] = truoc.get("ket_qua", "")
        du_lieu["kenh"] = danh_sach

    _sua(data_dir, sua)


def _khoa_chay(data_dir):
    return khoa.KhoaTienTrinh(
        os.path.join(data_dir, "lich_dong_bo_chay.lock"), "lịch đồng bộ tuần"
    )


def dang_chay(data_dir) -> bool:
    try:
        with _khoa_chay(data_dir):
            return False
    except khoa.DangChayRoi:
        return True


def _den_han(lan_dong_bo, hien_tai: datetime, khoang_ngay) -> bool:
    try:
        return (hien_tai - datetime.fromisoformat(lan_dong_bo)).total_seconds() >= khoang_ngay * 86400
    except (TypeError, ValueError):
        return True


def _ghi_co_cho(data_dir, thu_muc: str) -> None:
    khoa_muc = khoa_thu_muc(thu_muc)

    def sua(du_lieu):
        for muc in du_lieu["kenh"]:
            if khoa_thu_muc(muc["thu_muc"]) == khoa_muc:
                muc["cho_them_clip"] = True

    _sua(data_dir, sua)


def _loi(e: Exception) -> str:
    return " ".join(truy_cap_youtube.che_bi_mat(str(e)).split()) or type(e).__name__


def chay_tuan(
    data_dir, *, dong_bo, tim_kho, them_clip, bay_gio=None, in_ra=print, khoang_ngay=6
) -> dict:
    bay_gio = bay_gio or datetime.now

    def xu_ly(muc):
        thu_muc = muc["thu_muc"]
        can_dong_bo = _den_han(muc.get("lan_dong_bo", ""), bay_gio(), khoang_ngay)
        if not can_dong_bo and not muc.get("cho_them_clip", False):
            return 0, "bo_qua", f"đã đồng bộ ngày {muc['lan_dong_bo']}, bỏ qua"

        ma = 0
        dong = f"đã đồng bộ ngày {muc.get('lan_dong_bo', '')}, không đồng bộ lại"
        if can_dong_bo:
            # Ghi cờ chờ XUỐNG ĐĨA trước khi tải: tiến trình chết giữa chừng thì lượt sau vẫn bổ sung kho (file đã
            # tải sẽ ra moi=0). Sau đồng bộ luôn «Bổ sung» — gom cả video người dùng tải tay mà chưa bổ sung.
            muc["cho_them_clip"] = True
            _ghi_co_cho(data_dir, thu_muc)
            in_ra(f"{thu_muc}: đang đồng bộ kênh…")
            try:
                r = dong_bo(muc["kenh_url"], thu_muc)
            except khoa.DangChayRoi as e:
                return 2, "ban", f"đồng bộ bận: {_loi(e)}; chưa bổ sung kho"
            except truy_cap_youtube.LoiTruyCapYouTube as e:
                if e.that_bai.la_loi_truy_cap:
                    return 3, "chan", f"YouTube chặn: {_loi(e)}; dừng cả lượt"
                return 1, "loi", f"lỗi đồng bộ: {_loi(e)}; chưa bổ sung kho"
            except Exception as e:
                return 1, "loi", f"lỗi đồng bộ: {_loi(e)}; chưa bổ sung kho"

            dong = (
                f"video mới {r.get('moi', 0)}, có sẵn {r.get('bo_qua', 0)}, "
                f"lỗi {r.get('so_loi', 0)}, chưa thử {r.get('chua_thu', 0)}, "
                f"bị hạn chế {r.get('han_che_bo_qua', 0)}"
            )
            if r.get("chan_youtube"):
                ly_do = " ".join(truy_cap_youtube.che_bi_mat(str(r["chan_youtube"])).split())
                return 3, "chan", f"{dong}; YouTube chặn: {ly_do}; dừng cả lượt"
            if r.get("da_huy") or r.get("trang_thai") == "DA_HUY":
                return 1, "loi", f"{dong}; lỗi: đồng bộ đã hủy; chưa bổ sung kho"
            if r.get("trang_thai") == "BI_CHAN":
                return 1, "loi", f"{dong}; lỗi: đồng bộ dừng giữa chừng; chưa bổ sung kho"
            muc["lan_dong_bo"] = bay_gio().isoformat(timespec="seconds")
            # Như lệnh `kenh`: MOT_PHAN chỉ vì video bị hạn chế (hội viên, giới hạn tuổi) không phải lỗi.
            if r.get("so_loi") or r.get("chua_thu"):
                ma = 1

        if muc.get("cho_them_clip", False):
            try:
                ten = tim_kho(thu_muc)
                if not ten:
                    dong += "; thư mục chưa có kho vân tay — chỉ tải, chưa bổ sung"
                    muc["cho_them_clip"] = False
                else:
                    in_ra(f"{thu_muc}: đang bổ sung clip vào kho «{ten}»…")
                    r = them_clip(ten, thu_muc)
                    # Nạp lúc chạy để channel có thể nhập lich_tuan mà không kéo theo lớp UI.
                    from scan_ui import trang_thai_tao_van_tay

                    trang_thai = trang_thai_tao_van_tay(r)
                    nhan = {
                        "DA_HUY": "đã hủy",
                        "KHONG_GHI_CO_LOI": "chưa ghi được kho, có lỗi",
                        "KHONG_CO_GI_MOI": "không có clip mới",
                        "MOT_PHAN": "xong một phần",
                        "DAY_DU": "xong",
                    }[trang_thai]
                    dong += (
                        f"; bổ sung kho «{ten}»: {nhan}, "
                        f"thành công {r.get('thanh_cong', 0)}, lỗi {r.get('that_bai', 0)}"
                    )
                    if trang_thai in ("DAY_DU", "KHONG_CO_GI_MOI"):
                        muc["cho_them_clip"] = False
                    else:   # còn clip lỗi / chưa ghi: giữ cờ để lượt sau thử lại
                        ma = max(ma, 1)
            except khoa.DangChayRoi as e:
                ma = max(ma, 2)
                dong += f"; bổ sung kho bận, chờ lượt sau: {_loi(e)}"
            except Exception as e:
                ma = max(ma, 1)
                dong += f"; lỗi bổ sung kho, chờ lượt sau: {_loi(e)}"
        else:
            dong += "; không có clip chờ bổ sung kho"
        return ma, {0: "xong", 1: "loi", 2: "ban"}[ma], dong

    with _khoa_chay(data_dir):
        bat_dau = bay_gio().isoformat(timespec="seconds")
        danh_sach = [dict(muc) for muc in doc(data_dir)["kenh"] if muc.get("bat", False)]
        bc = {"ma_thoat": 0, "dong": [], "kenh": []}
        if not danh_sach:
            dong = "Chưa có kênh nào bật — thêm ở trang «Lịch đồng bộ tuần»."
            bc["dong"].append(dong)
            in_ra(dong)

        for muc in danh_sach:
            ma, trang_thai, ket_qua = xu_ly(muc)
            ket_qua = " ".join(ket_qua.split())
            muc["ket_qua"] = ket_qua
            khoa_muc = khoa_thu_muc(muc["thu_muc"])

            def luu_muc(du_lieu):
                for hien_tai in du_lieu["kenh"]:
                    if khoa_thu_muc(hien_tai["thu_muc"]) == khoa_muc:
                        # Giữ link và nút bật giao diện vừa sửa. Link đổi giữa lượt: mốc/kết quả của kênh CŨ không
                        # được gán cho kênh mới — chỉ giữ cờ chờ (file đã tải nằm trong thư mục).
                        hien_tai["cho_them_clip"] = muc.get("cho_them_clip", False)
                        if hien_tai.get("kenh_url") == muc["kenh_url"]:
                            hien_tai["lan_dong_bo"] = muc.get("lan_dong_bo", "")
                            hien_tai["ket_qua"] = muc.get("ket_qua", "")
                        break

            _sua(data_dir, luu_muc)
            bc["ma_thoat"] = max(bc["ma_thoat"], ma)
            bc["kenh"].append({
                "thu_muc": muc["thu_muc"], "trang_thai": trang_thai, "ket_qua": ket_qua
            })
            dong = f"{muc['thu_muc']}: {ket_qua}"
            bc["dong"].append(dong)
            in_ra(dong)
            if ma == 3:
                break

        def luu_luot(du_lieu):
            du_lieu["lan_chay"] = {
                "bat_dau": bat_dau,
                "ket_thuc": bay_gio().isoformat(timespec="seconds"),
                "ma_thoat": bc["ma_thoat"],
                "dong": bc["dong"],
            }

        _sua(data_dir, luu_luot)
        return bc
