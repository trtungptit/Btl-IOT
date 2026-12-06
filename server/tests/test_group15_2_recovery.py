"""Kiểm thử mô hình dự đoán hồi phục & tính điện năng (Nhóm 15.2)."""

import math

import pytest

from server import group15_2_recovery as rec
from server.mqtt_handler import load_config


def test_fit_k_pump_ridge_hoc_dung_he_so():
    k_true = 0.012
    t_start, t_env = 34.0, 27.0
    rows = []
    for dt in range(0, 125, 5):
        temp = t_env + (t_start - t_env) * math.exp(-k_true * dt)
        rows.append({
            "dt_s": dt,
            "temp_c": temp,
            "temp_start_c": t_start,
            "temp_env_c": t_env,
            "pump_on": 1,
        })
    k_learned = rec.fit_k_pump_ridge(rows, alpha=0.01)
    assert k_learned == pytest.approx(k_true, rel=1e-3)


def test_predict_pump_time_va_dieu_kien_chan():
    # Đã mát sẵn -> 0 giây
    assert rec.predict_pump_time(29.5, 30.0, 27.0, 0.012) == 0.0
    # Nước cấp nóng hơn mục tiêu -> None (không lỗi math domain)
    assert rec.predict_pump_time(33.0, 30.0, 31.0, 0.012) is None
    # k_pump <= 0 -> None
    assert rec.predict_pump_time(33.0, 30.0, 27.0, 0.0) is None
    # Trường hợp bình thường: T_start=34, T_target=30.5, T_env=27 -> ln(3.5/7)/(-0.012)
    t_s = rec.predict_pump_time(34.0, 30.5, 27.0, 0.012)
    assert t_s == pytest.approx(math.log(2) / 0.012, rel=1e-4)


def test_predict_aerator_time_hop_ly():
    cfg = load_config()
    t_sim = rec.predict_aerator_time(2.5, 5.5, 28.0, cfg["do_model"], method="sim")
    t_lin = rec.predict_aerator_time(2.5, 5.5, 28.0, cfg["do_model"], method="linear")
    assert t_sim is not None and t_sim > 0
    assert t_lin is not None and t_lin > 0
    assert rec.predict_aerator_time(6.0, 5.5, 28.0, cfg["do_model"]) == 0.0


def test_compute_energy_stats_va_recovery_tracker():
    events = [
        {"ts": 1000, "device": "pump", "on_off": 1},
        {"ts": 1060, "device": "pump", "on_off": 0},      # 60s @ 5W
        {"ts": 1000, "device": "aerator", "on_off": 1},
        {"ts": 1120, "device": "aerator", "on_off": 0},   # 120s @ 5W
    ]
    stats = rec.compute_energy_stats(events, now_ts=1200)
    assert stats["devices"]["pump"]["run_s"] == 60.0
    assert stats["devices"]["aerator"]["run_s"] == 120.0
    assert stats["total_wh"] == pytest.approx((180 / 3600) * 5.0, rel=1e-3)

    cfg = load_config()
    tracker = rec.RecoveryTracker(cfg)
    tracker.on_device_state("pump", True, 1000, current_temp=33.5)
    tracker.on_device_state("pump", False, 1055, current_temp=30.4)
    assert tracker.last_pump_eval is not None
    assert tracker.last_pump_eval["actual_s"] == 55.0
    assert tracker.last_pump_eval["pred_s"] is not None


def test_retrain_from_db_hoc_lai_va_chan_thieu_du_lieu(tmp_path):
    from server import db

    cfg = load_config()
    db_path = tmp_path / "pond_test.db"
    model_path = tmp_path / "model.json"
    db.init_db(db_path)

    tracker = rec.RecoveryTracker(cfg, model_path=model_path)

    # DB trống -> phải báo lỗi rõ ràng, không cập nhật
    with pytest.raises(ValueError, match="Cần ít nhất"):
        tracker.retrain_from_db(db_path, min_cycles=2)

    # Tạo 2 chu kỳ bơm làm mát chuẩn Newton với k_true = 0.02
    k_true = 0.02
    t_env = tracker.t_env_c
    base_ts = 10000
    for c_idx, t_start in enumerate((34.0, 33.0)):
        t_on = base_ts + c_idx * 500
        db.add_device_event(t_on, "pump", True, "auto", db_path)
        for dt in range(0, 55, 5):
            temp = t_env + (t_start - t_env) * math.exp(-k_true * dt)
            db.add_reading(t_on + dt, temp, 7.4, None, 5.0, None, db_path)
        db.add_device_event(t_on + 50, "pump", False, "auto", db_path)

    res = tracker.retrain_from_db(db_path, min_cycles=2, alpha=0.01)
    assert res["valid_cycles"] == 2
    assert res["k_pump_new"] == pytest.approx(k_true, rel=1e-2)
    assert tracker.k_pump == pytest.approx(k_true, rel=1e-2)
    assert model_path.exists()


def test_on_device_state_ghi_recovery_logs(tmp_path):
    from server import db

    cfg = load_config()
    db_path = tmp_path / "logs.db"
    db.init_db(db_path)
    tracker = rec.RecoveryTracker(cfg, model_path=tmp_path / "m.json")

    tracker.on_device_state("pump", True, 1000, current_temp=33.5, current_do=5.0, db_path=db_path)
    tracker.on_device_state("pump", False, 1040, current_temp=30.4, current_do=5.0, db_path=db_path)

    tracker.on_device_state("aerator", True, 2000, current_temp=28.0, current_do=2.8, db_path=db_path)
    tracker.on_device_state("aerator", False, 2025, current_temp=28.0, current_do=5.6, db_path=db_path)

    logs = db.get_latest_recovery_logs(10, db_path)
    assert len(logs) == 2
    assert logs[0]["device"] == "aerator"
    assert logs[0]["actual_s"] == 25.0
    assert logs[1]["device"] == "pump"
    assert logs[1]["actual_s"] == 40.0
    assert logs[1]["k_pump"] is not None


