"""D-69: lịch tuần dùng dữ liệu tạm và callback giả, không gọi mạng."""

import contextlib
import json
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

import khoa
import lich_tuan
import luu_tru
import truy_cap_youtube


_MOC = datetime(2026, 12, 7, 12, 3, 10)


def _ket_qua(moi=0, **them):
    return {
        "moi": moi, "bo_qua": 2, "so_loi": 0, "chua_thu": 0,
        "han_che_bo_qua": 0, "trang_thai": "DAY_DU", "da_huy": False,
        "chan_youtube": "", **them,
    }


def _tao(tmp_path, *ten):
    data_dir = str(tmp_path / "data")
    thu_muc = [str(tmp_path / x) for x in ten]
    for x, muc in zip(ten, thu_muc, strict=True):
        lich_tuan.nho_kenh(data_dir, muc, f"https://www.youtube.com/@{x}")
    return data_dir, thu_muc


def _dat_trang_thai(data_dir, **gia_tri):
    def sua(du_lieu):
        du_lieu["kenh"][0].update(gia_tri)

    luu_tru.cap_nhat_json(os.path.join(data_dir, "lich_dong_bo.json"), sua)


def _chay(data_dir, **them):
    tham_so = {
        "dong_bo": Mock(return_value=_ket_qua()),
        "tim_kho": Mock(return_value="Kho A"),
        "them_clip": Mock(return_value={"thanh_cong": 3, "that_bai": 0}),
        "bay_gio": lambda: _MOC,
        "in_ra": Mock(),
    }
    tham_so.update(them)
    return lich_tuan.chay_tuan(data_dir, **tham_so)


def test_doc_mac_dinh(tmp_path):
    assert lich_tuan.doc(tmp_path) == {"phien_ban": 1, "kenh": [], "lan_chay": {}}


@pytest.mark.parametrize("du_lieu", [[], "sai", None, {"kenh": {}}, {"kenh": None}])
def test_doc_sai_kieu(tmp_path, du_lieu):
    (tmp_path / "lich_dong_bo.json").write_text(json.dumps(du_lieu), encoding="utf-8")
    with pytest.raises(ValueError):
        lich_tuan.doc(tmp_path)


@pytest.mark.parametrize(
    "url, hop_le",
    [
        ("https://www.youtube.com/@abc", True),
        ("http://youtube.com/channel/abc", True),
        ("https://m.youtube.com/@abc", True),
        ("ftp://youtube.com/@abc", False),
        ("https://youtube.com.example.org/@abc", False),
        ("https://youtube.com@evil.example/@abc", False),
        ("https://[", False),
        ("", False),
    ],
)
def test_link_kenh(url, hop_le):
    assert lich_tuan.la_link_kenh(url) is hop_le


def test_nho_kenh_giu_trang_thai(tmp_path):
    data_dir, (thu_muc,) = _tao(tmp_path, "A")
    muc = lich_tuan.doc(data_dir)["kenh"][0]
    assert muc["bat"] is True
    assert muc["lan_dong_bo"] == ""
    assert muc["cho_them_clip"] is False
    _dat_trang_thai(
        data_dir, bat=False, lan_dong_bo=_MOC.isoformat(),
        cho_them_clip=True, ket_qua="Đang chờ kho",
    )
    lich_tuan.nho_kenh(data_dir, f' "{thu_muc}" ', "https://youtube.com/@doi")
    muc = lich_tuan.doc(data_dir)["kenh"][0]
    assert muc["kenh_url"] == "https://youtube.com/@doi"
    assert muc["bat"] is False
    assert muc["lan_dong_bo"] == ""        # đổi link = kênh mới: mốc/kết quả cũ bỏ, cờ chờ giữ
    assert muc["cho_them_clip"] is True
    assert muc["ket_qua"] == ""
    truoc = lich_tuan.doc(data_dir)
    lich_tuan.nho_kenh(data_dir, thu_muc, "https://example.org/@abc")
    lich_tuan.nho_kenh(data_dir, ' "" ', "https://youtube.com/@abc")
    assert lich_tuan.doc(data_dir) == truoc


def test_dat_danh_sach_bo_hang_rong_va_giu_trang_thai(tmp_path):
    data_dir, (thu_muc_a, _) = _tao(tmp_path, "A", "B")
    _dat_trang_thai(
        data_dir, lan_dong_bo=_MOC.isoformat(), cho_them_clip=True, ket_qua="Chờ bổ sung"
    )
    lich_tuan.dat_danh_sach(data_dir, [
        {"bat": False, "kenh_url": "https://youtube.com/@doi", "thu_muc": thu_muc_a},
        {"bat": True, "kenh_url": "  ", "thu_muc": ""},
    ])
    (muc,) = lich_tuan.doc(data_dir)["kenh"]
    assert muc["bat"] is False
    assert muc["lan_dong_bo"] == ""        # đổi link = kênh mới
    assert muc["cho_them_clip"] is True
    assert muc["ket_qua"] == ""
    assert muc["kenh_url"] == "https://youtube.com/@doi"


def test_dat_danh_sach_bao_dung_hang_va_khong_ghi_do(tmp_path):
    data_dir, (thu_muc,) = _tao(tmp_path, "A")
    truoc = lich_tuan.doc(data_dir)
    hang = {"bat": True, "kenh_url": "https://youtube.com/@A", "thu_muc": thu_muc}
    for sai in (
        {**hang, "kenh_url": "https://example.org/@B"},
        {**hang, "thu_muc": ""},
        {**hang, "thu_muc": f' "{thu_muc}" '},
    ):
        with pytest.raises(ValueError, match="hàng 2"):
            lich_tuan.dat_danh_sach(data_dir, [hang, sai])
        assert lich_tuan.doc(data_dir) == truoc


def test_dong_bo_hai_kenh_va_khoang_ngay(tmp_path):
    data_dir, (thu_muc_a, thu_muc_b) = _tao(tmp_path, "A", "B")
    dong_bo = Mock(side_effect=[_ket_qua(3), _ket_qua()])
    tim_kho = Mock(return_value="Kho A")
    them_clip = Mock(return_value={"thanh_cong": 3, "that_bai": 0})
    in_ra = Mock()
    bc = _chay(data_dir, dong_bo=dong_bo, tim_kho=tim_kho, them_clip=them_clip, in_ra=in_ra)
    assert bc["ma_thoat"] == 0
    assert [m["trang_thai"] for m in bc["kenh"]] == ["xong", "xong"]
    assert dong_bo.call_args_list == [
        call("https://www.youtube.com/@A", thu_muc_a),
        call("https://www.youtube.com/@B", thu_muc_b),
    ]
    assert tim_kho.call_args_list == [call(thu_muc_a), call(thu_muc_b)]
    assert them_clip.call_args_list == [call("Kho A", thu_muc_a), call("Kho A", thu_muc_b)]
    du_lieu = lich_tuan.doc(data_dir)
    assert all(m["lan_dong_bo"] == _MOC.isoformat() for m in du_lieu["kenh"])
    assert all(m["cho_them_clip"] is False for m in du_lieu["kenh"])
    assert du_lieu["lan_chay"] == {
        "bat_dau": _MOC.isoformat(), "ket_thuc": _MOC.isoformat(),
        "ma_thoat": 0, "dong": bc["dong"],
    }
    for dong in bc["dong"]:
        assert call(dong) in in_ra.call_args_list

    dong_bo = Mock(return_value=_ket_qua())
    them_clip.reset_mock()
    bc = _chay(
        data_dir, dong_bo=dong_bo, them_clip=them_clip,
        bay_gio=lambda: _MOC + timedelta(days=1),
    )
    dong_bo.assert_not_called()
    them_clip.assert_not_called()
    assert all(m["trang_thai"] == "bo_qua" for m in bc["kenh"])
    assert all("đã đồng bộ ngày" in dong and "bỏ qua" in dong for dong in bc["dong"])
    _chay(data_dir, dong_bo=dong_bo, bay_gio=lambda: _MOC + timedelta(days=7))
    assert dong_bo.call_count == 2


def test_bo_sung_ban_thi_thu_lai_khong_dong_bo_lai(tmp_path):
    data_dir, (thu_muc,) = _tao(tmp_path, "A")
    bc = _chay(
        data_dir, dong_bo=Mock(return_value=_ket_qua(3)),
        them_clip=Mock(side_effect=khoa.DangChayRoi("Máy đang dựng kho")),
    )
    assert bc["ma_thoat"] == 2
    assert bc["kenh"][0]["trang_thai"] == "ban"
    assert lich_tuan.doc(data_dir)["kenh"][0]["cho_them_clip"] is True
    dong_bo = Mock()
    them_clip = Mock(return_value={"thanh_cong": 3, "that_bai": 0})
    bc = _chay(
        data_dir, dong_bo=dong_bo, them_clip=them_clip,
        bay_gio=lambda: _MOC + timedelta(days=1),
    )
    dong_bo.assert_not_called()
    them_clip.assert_called_once_with("Kho A", thu_muc)
    assert bc["ma_thoat"] == 0
    assert lich_tuan.doc(data_dir)["kenh"][0]["cho_them_clip"] is False


@pytest.mark.parametrize("ngoai_le", [False, True])
def test_youtube_chan_dung_ca_luot(tmp_path, ngoai_le):
    data_dir, (thu_muc_a, _) = _tao(tmp_path, "A", "B")
    if ngoai_le:
        loi = truy_cap_youtube.LoiTruyCapYouTube(SimpleNamespace(
            la_loi_truy_cap=True, human_message_vi="YouTube chặn", technical_summary=""
        ))
        dong_bo = Mock(side_effect=loi)
    else:
        dong_bo = Mock(return_value=_ket_qua(1, chan_youtube="bot", trang_thai="BI_CHAN"))
    them_clip = Mock()
    bc = _chay(data_dir, dong_bo=dong_bo, them_clip=them_clip)
    assert bc["ma_thoat"] == 3
    assert bc["kenh"][0]["trang_thai"] == "chan"
    dong_bo.assert_called_once_with("https://www.youtube.com/@A", thu_muc_a)
    them_clip.assert_not_called()
    du_lieu = lich_tuan.doc(data_dir)
    assert all(m["lan_dong_bo"] == "" for m in du_lieu["kenh"])
    assert du_lieu["kenh"][1]["ket_qua"] == ""
    assert du_lieu["lan_chay"]["ma_thoat"] == 3
    if not ngoai_le:
        assert du_lieu["kenh"][0]["cho_them_clip"] is True


def test_chua_co_kho_chi_tai(tmp_path):
    data_dir, _ = _tao(tmp_path, "A")
    them_clip = Mock()
    bc = _chay(
        data_dir, dong_bo=Mock(return_value=_ket_qua(3)),
        tim_kho=Mock(return_value=""), them_clip=them_clip,
    )
    assert bc["ma_thoat"] == 0
    assert "chưa có kho" in bc["dong"][0]
    them_clip.assert_not_called()
    assert lich_tuan.doc(data_dir)["kenh"][0]["cho_them_clip"] is False


def test_khoa_ca_luot(tmp_path):
    data_dir, _ = _tao(tmp_path, "A")
    assert lich_tuan.dang_chay(data_dir) is False
    with khoa.KhoaTienTrinh(
        os.path.join(data_dir, "lich_dong_bo_chay.lock"), "lịch đồng bộ tuần"
    ):
        assert lich_tuan.dang_chay(data_dir) is True
        with pytest.raises(khoa.DangChayRoi):
            _chay(data_dir)
    assert lich_tuan.dang_chay(data_dir) is False


@pytest.mark.parametrize("tat_kenh", [False, True])
def test_khong_co_kenh_bat(tmp_path, tat_kenh):
    data_dir, _ = _tao(tmp_path, *("A",) if tat_kenh else ())
    if tat_kenh:
        _dat_trang_thai(data_dir, bat=False)
    dong_bo = Mock()
    bc = _chay(data_dir, dong_bo=dong_bo)
    dong_bo.assert_not_called()
    assert bc == {
        "ma_thoat": 0, "kenh": [],
        "dong": ["Chưa có kênh nào bật — thêm ở trang «Lịch đồng bộ tuần»."],
    }
    assert lich_tuan.doc(data_dir)["lan_chay"]["ma_thoat"] == 0


@pytest.mark.parametrize("lan_truoc", ["không đọc được", "", "2026-12-01T12:03:10"])
def test_moc_hong_hoac_du_sau_ngay_thi_dong_bo(tmp_path, lan_truoc):
    data_dir, _ = _tao(tmp_path, "A")
    _dat_trang_thai(data_dir, lan_dong_bo=lan_truoc)
    dong_bo = Mock(return_value=_ket_qua())
    _chay(data_dir, dong_bo=dong_bo)
    dong_bo.assert_called_once()


@pytest.mark.parametrize(
    "ket_qua, ma, cho",
    [
        ({"da_huy": True}, 1, True),
        ({"thanh_cong": 0, "that_bai": 1, "da_ghi_kho": False}, 1, True),
        ({"thanh_cong": 0, "that_bai": 0}, 0, False),
        ({"thanh_cong": 1, "that_bai": 1, "da_ghi_kho": True}, 1, True),
        ({"thanh_cong": 3, "that_bai": 0}, 0, False),
    ],
)
def test_trang_thai_bo_sung(tmp_path, ket_qua, ma, cho):
    data_dir, _ = _tao(tmp_path, "A")
    bc = _chay(
        data_dir, dong_bo=Mock(return_value=_ket_qua(3)),
        them_clip=Mock(return_value=ket_qua),
    )
    assert bc["ma_thoat"] == ma
    assert lich_tuan.doc(data_dir)["kenh"][0]["cho_them_clip"] is cho


@pytest.mark.parametrize(
    "loi, ma, trang_thai",
    [(RuntimeError("Lỗi tải"), 1, "loi"), (khoa.DangChayRoi("Kho đang bận"), 2, "ban")],
)
def test_loi_dong_bo_van_chay_kenh_sau(tmp_path, loi, ma, trang_thai):
    data_dir, _ = _tao(tmp_path, "A", "B")
    dong_bo = Mock(side_effect=[loi, _ket_qua()])
    bc = _chay(data_dir, dong_bo=dong_bo)
    assert bc["ma_thoat"] == ma
    assert [m["trang_thai"] for m in bc["kenh"]] == [trang_thai, "xong"]
    assert dong_bo.call_count == 2
    assert lich_tuan.doc(data_dir)["kenh"][0]["lan_dong_bo"] == ""


@pytest.mark.parametrize("ket_qua", [{"da_huy": True}, {"trang_thai": "DA_HUY"}])
def test_huy_dong_bo_khong_dat_moc(tmp_path, ket_qua):
    data_dir, _ = _tao(tmp_path, "A")
    them_clip = Mock()
    bc = _chay(data_dir, dong_bo=Mock(return_value=ket_qua), them_clip=them_clip)
    assert bc["ma_thoat"] == 1
    assert lich_tuan.doc(data_dir)["kenh"][0]["lan_dong_bo"] == ""
    them_clip.assert_not_called()


def test_loi_bo_sung_giu_co_cho(tmp_path):
    data_dir, _ = _tao(tmp_path, "A")
    bc = _chay(
        data_dir, dong_bo=Mock(return_value=_ket_qua(1)),
        them_clip=Mock(side_effect=RuntimeError("Không ghi được kho")),
    )
    assert bc["ma_thoat"] == 1
    assert lich_tuan.doc(data_dir)["kenh"][0]["cho_them_clip"] is True


def test_luu_tung_muc_va_khong_ghi_de_sua_tu_giao_dien(tmp_path):
    data_dir, (thu_muc_a, thu_muc_b) = _tao(tmp_path, "A", "B")
    thu_muc_c = str(tmp_path / "C")

    def dong_bo(url, thu_muc):
        if thu_muc == thu_muc_a:
            lich_tuan.dat_danh_sach(data_dir, [
                {"bat": False, "kenh_url": "https://youtube.com/@doi", "thu_muc": thu_muc_a},
                {"bat": True, "kenh_url": "https://youtube.com/@C", "thu_muc": thu_muc_c},
            ])
        else:
            assert thu_muc == thu_muc_b
            assert lich_tuan.doc(data_dir)["kenh"][0]["lan_dong_bo"] == ""   # link A đổi giữa lượt
        return _ket_qua()

    _chay(data_dir, dong_bo=dong_bo)
    danh_sach = lich_tuan.doc(data_dir)["kenh"]
    assert [m["thu_muc"] for m in danh_sach] == [thu_muc_a, thu_muc_c]
    assert danh_sach[0]["bat"] is False
    assert danh_sach[0]["kenh_url"] == "https://youtube.com/@doi"
    assert danh_sach[0]["ket_qua"] == ""
    assert danh_sach[1]["lan_dong_bo"] == ""


@pytest.mark.parametrize(
    "ket_qua, so_muc",
    [({"trang_thai": "DAY_DU", "moi": 0}, 1), ({"da_huy": True}, 0), ({"trang_thai": "DA_HUY"}, 0)],
)
def test_channel_sync_nho_kenh(tmp_path, monkeypatch, ket_qua, so_muc):
    import channel

    dong_bo = Mock(return_value=ket_qua)
    monkeypatch.setattr(channel.ChannelSync, "_sync_mot_luot", dong_bo)
    data_dir = str(tmp_path / "data")
    cs = channel.ChannelSync(str(tmp_path / "kho"), data_dir=data_dir)
    assert cs.sync("https://www.youtube.com/@abc") == ket_qua
    dong_bo.assert_called_once_with("https://www.youtube.com/@abc", None, None, None, False)
    danh_sach = lich_tuan.doc(data_dir)["kenh"]
    assert len(danh_sach) == so_muc
    if so_muc:
        assert danh_sach[0]["thu_muc"] == cs.dest
        assert danh_sach[0]["kenh_url"] == "https://www.youtube.com/@abc"


def test_channel_khong_hong_luot_khi_loi_nho_kenh(tmp_path, monkeypatch, caplog):
    import channel

    ket_qua = _ket_qua()
    monkeypatch.setattr(channel.ChannelSync, "_sync_mot_luot", Mock(return_value=ket_qua))
    monkeypatch.setattr(lich_tuan, "nho_kenh", Mock(side_effect=OSError("Không ghi được lịch")))
    cs = channel.ChannelSync(str(tmp_path / "kho"), data_dir=str(tmp_path / "data"))
    assert cs.sync("https://youtube.com/@abc") is ket_qua
    assert "Không lưu được link kênh" in caplog.text


def test_cli_dongbo_tuan_chon_dung_kho_truoc_khi_them(tmp_path, monkeypatch):
    import cli

    data_dir, (thu_muc,) = _tao(tmp_path, "A")
    da_goi = []

    class EngineGia:
        def __init__(self):
            self.data_dir = data_dir
            self.config = SimpleNamespace(ytdlp_player_clients=[])

        def cau_hinh_mang(self):
            return None

        def list_khos(self):
            return [
                {"ten": "Rỗng", "thu_muc": "", "co_van_tay": True},
                {"ten": "Kho khác", "thu_muc": str(tmp_path / "khac"), "co_van_tay": True},
                {"ten": "Chưa dựng", "thu_muc": thu_muc, "co_van_tay": False},
                {"ten": "Kho đúng", "thu_muc": f'"{thu_muc}"', "co_van_tay": True},
            ]

        def _ap_dung_kho(self, ten):
            da_goi.append(("chon", ten))

        def use_kho(self, ten):
            pytest.fail("Lịch tuần không được ghi kho đang dùng")

        def build_database(self, muc, kieu, tien_do):
            da_goi.append(("them", muc, kieu))
            assert tien_do is cli.in_tien_do
            return {"thanh_cong": 3, "that_bai": 0}

    class KenhGia:
        def __init__(self, muc, **tham_so):
            assert muc == thu_muc
            assert tham_so == {
                "player_clients": [], "cau_hinh_mang": None, "data_dir": data_dir
            }

        def sync(self, url, limit, progress):
            assert url == "https://www.youtube.com/@A"
            assert limit is None
            assert progress is cli.in_tien_do
            return _ket_qua(3)

    eng = EngineGia()
    cong = Mock(return_value=contextlib.nullcontext())
    monkeypatch.setattr(cli, "Engine", lambda: eng)
    monkeypatch.setattr(cli, "ChannelSync", KenhGia)
    monkeypatch.setattr(cli.maintenance_gate, "vao_cong_cua", cong)
    monkeypatch.setattr(sys, "argv", ["cli.py", "dongbo-tuan"])
    cli.main()
    cong.assert_called_once_with(eng, "đồng bộ kênh")
    assert da_goi == [("chon", "Kho đúng"), ("them", thu_muc, "add")]
    assert lich_tuan.doc(data_dir)["lan_chay"]["ma_thoat"] == 0


def test_mot_phan_chi_vi_video_han_che_khong_phai_loi(tmp_path):
    """Như lệnh `kenh`: chỉ còn video hội viên / giới hạn tuổi (không lỗi, không chưa thử) thì mã 0."""
    import lich_tuan as lt
    data = str(tmp_path / "data")
    lt.nho_kenh(data, str(tmp_path / "kho"), "https://www.youtube.com/@abc")
    bc = lt.chay_tuan(
        data,
        dong_bo=lambda url, tm: {"trang_thai": "MOT_PHAN", "moi": 0, "bo_qua": 5, "so_loi": 0,
                                 "chua_thu": 0, "han_che_bo_qua": 1},
        tim_kho=lambda tm: "",
        them_clip=lambda ten, tm: {},
        in_ra=lambda *_: None,
    )
    assert bc["ma_thoat"] == 0
    assert bc["kenh"][0]["trang_thai"] == "xong"


def test_co_cho_ghi_ben_truoc_khi_dong_bo(tmp_path):
    """Tiến trình chết giữa lượt đồng bộ (đã tải file, chưa bổ sung): lượt sau vẫn phải bổ sung kho."""
    data_dir, _ = _tao(tmp_path, "A")
    with pytest.raises(KeyboardInterrupt):
        _chay(data_dir, dong_bo=Mock(side_effect=KeyboardInterrupt))
    assert lich_tuan.doc(data_dir)["kenh"][0]["cho_them_clip"] is True


def test_luon_bo_sung_sau_dong_bo_du_khong_co_video_moi(tmp_path):
    """Video tải tay mà chưa bấm «Bổ sung»: lượt tuần sync ra moi=0 vẫn phải bổ sung kho."""
    data_dir, (thu_muc,) = _tao(tmp_path, "A")
    them_clip = Mock(return_value={"thanh_cong": 3, "that_bai": 0})
    _chay(data_dir, dong_bo=Mock(return_value=_ket_qua(0)), them_clip=them_clip)
    them_clip.assert_called_once_with("Kho A", thu_muc)


def test_luot_lich_tuan_khong_tu_nho_kenh(tmp_path, monkeypatch):
    import channel

    monkeypatch.setattr(channel.ChannelSync, "_sync_mot_luot",
                        lambda self, *a, **k: {"trang_thai": "DAY_DU", "moi": 0})
    data_dir = str(tmp_path / "data")
    cs = channel.ChannelSync(str(tmp_path / "kho"), data_dir=data_dir)
    cs.nho_lich_tuan = False
    cs.sync("https://www.youtube.com/@abc")
    assert lich_tuan.doc(data_dir)["kenh"] == []


def test_doi_link_giua_luot_khong_gan_moc_cu_cho_kenh_moi(tmp_path):
    data_dir, (thu_muc,) = _tao(tmp_path, "A")

    def dong_bo(url, tm):
        lich_tuan.dat_danh_sach(data_dir, [{"bat": True, "kenh_url": "https://www.youtube.com/@B", "thu_muc": tm}])
        return _ket_qua(1)

    _chay(data_dir, dong_bo=dong_bo)
    muc = lich_tuan.doc(data_dir)["kenh"][0]
    assert muc["kenh_url"] == "https://www.youtube.com/@B"
    assert muc["lan_dong_bo"] == ""          # @B chưa từng đồng bộ: lượt sau phải chạy


def test_doi_link_xoa_moc_cu(tmp_path):
    data_dir, (thu_muc,) = _tao(tmp_path, "A")
    _dat_trang_thai(data_dir, lan_dong_bo=_MOC.isoformat(), cho_them_clip=True)
    lich_tuan.nho_kenh(data_dir, thu_muc, "https://www.youtube.com/@B")
    muc = lich_tuan.doc(data_dir)["kenh"][0]
    assert (muc["lan_dong_bo"], muc["cho_them_clip"]) == ("", True)
    _dat_trang_thai(data_dir, lan_dong_bo=_MOC.isoformat())
    lich_tuan.dat_danh_sach(data_dir, [{"bat": True, "kenh_url": "https://www.youtube.com/@C", "thu_muc": thu_muc}])
    muc = lich_tuan.doc(data_dir)["kenh"][0]
    assert (muc["lan_dong_bo"], muc["cho_them_clip"]) == ("", True)
