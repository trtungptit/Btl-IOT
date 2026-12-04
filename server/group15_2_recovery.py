"""Mô hình dự đoán thời gian hồi phục & tối ưu vận hành (Nhóm 15.2).

Gồm 2 mô hình chính:
1. Bơm làm mát (Relay K2): Định luật làm nguội Newton kết hợp Ridge Regression
   để ước lượng hệ số truyền nhiệt thực tế k_pump (s^-1).
       T(t) = T_env + (T_start - T_env) * exp(-k_pump * dt)
       => ln((T(t) - T_env) / (T_start - T_env)) = -k_pump * dt
       => t_pump = -(1 / k_pump) * ln((T_target - T_env) / (T_start - T_env))

2. Máy sục khí (Relay K1): Tính thời gian nâng DO từ hiện tại lên ngưỡng tắt,
   dựa trên mô hình DO trong server/do_model.py.
"""

import json
import math
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from server import db, do_model

DEFAULT_MODEL_PATH = Path(__file__).resolve().parent.parent / "data" / "recovery_model.json"


def fit_k_pump_ridge(rows, alpha=1.0):
    """Huấn luyện Ridge Regression (không intercept) tìm hệ số làm nguội k_pump (s^-1).

    Parameters
    ----------
    rows : iterable[dict]
        Mỗi phần tử chứa các khoá: dt_s, temp_c, temp_start_c, temp_env_c, pump_on.
    alpha : float
        Hệ số điều chuẩn L2 (Ridge penalty), mặc định 1.0.

    Returns
    -------
    float
        Hệ số truyền nhiệt k_pump > 0 (đơn vị s^-1).
    """
    xs = []
    ys = []
    for r in rows:
        if int(r.get("pump_on", 1)) != 1:
            continue
        dt_s = float(r["dt_s"])
        temp_c = float(r["temp_c"])
        t_start = float(r["temp_start_c"])
        t_env = float(r["temp_env_c"])

        # Bỏ qua dt_s <= 0 và các điểm không hợp lệ cho hàm log
        if dt_s <= 0 or temp_c <= t_env or t_start <= t_env:
            continue

        ratio = (temp_c - t_env) / (t_start - t_env)
        if ratio <= 0:
            continue

        xs.append(dt_s)
        ys.append(math.log(ratio))

    if not xs:
        raise ValueError("Không có mẫu hợp lệ để huấn luyện k_pump")

    x = np.asarray(xs, dtype=float)
    y = np.asarray(ys, dtype=float)

    # Nghiệm giải tích Ridge Regression 1 biến không intercept:
    # min_w ||y - w*x||^2 + alpha * w^2  =>  w = (x^T y) / (x^T x + alpha)
    w = float(np.dot(x, y) / (np.dot(x, x) + float(alpha)))
    k_pump = -w
    if k_pump <= 0:
        raise ValueError(f"Hệ số k_pump học được không dương ({k_pump:.6f})")
    return k_pump


def predict_temp_newton(t_start, t_env, k_pump, dt_s):
    """Dự đoán nhiệt độ nước (°C) sau dt_s giây bật bơm theo định luật Newton."""
    return float(t_env + (t_start - t_env) * math.exp(-k_pump * dt_s))


def predict_pump_time(t_start, t_target, t_env, k_pump):
    """Tính thời gian chạy bơm (giây) để hạ nhiệt từ t_start xuống t_target.

    Trả về:
    - 0.0 nếu t_start <= t_target (đã đạt ngưỡng an toàn).
    - None nếu không thể hạ tới t_target (t_env >= t_target hoặc k_pump <= 0).
    """
    if t_start <= t_target:
        return 0.0
    if k_pump is None or k_pump <= 0:
        return None
    if t_env >= t_target or t_start <= t_env:
        return None

    ratio = (t_target - t_env) / (t_start - t_env)
    if ratio <= 0:
        return None
    return float(-(1.0 / k_pump) * math.log(ratio))


def predict_cooling_curve(t_start, t_env, k_pump, duration_s, step_s=5):
    """Sinh đường cong hạ nhiệt mục tiêu (để vẽ nét đứt trên Chart.js)."""
    if k_pump is None or k_pump <= 0 or duration_s < 0:
        return []
    points = []
    t = 0
    while t <= duration_s:
        points.append({
            "dt_s": int(t),
            "temp_c": round(predict_temp_newton(t_start, t_env, k_pump, t), 3),
        })
        t += step_s
    return points


def predict_aerator_time(do_current, do_target, temp_c, do_params, method="sim", max_s=3600):
    """Tính thời gian sục khí (giây) để nâng DO từ do_current lên do_target.

    Parameters
    ----------
    method : str
        - "sim": mô phỏng từng bước 1 giây bằng do_model.step (khớp sát với thực tế server).
        - "linear": dùng công thức xấp xỉ tuyến tính (DO_target - DO_start) / (K_La * (DO_sat - DO_current)).
    """
    if do_current >= do_target:
        return 0.0

    do_sat_val = do_model.do_sat(temp_c)
    if do_target >= do_sat_val:
        return None

    if method == "linear":
        k_la = float(do_params["aerator_k_per_s"])
        denom = k_la * (do_sat_val - do_current)
        if denom <= 0:
            return None
        return float((do_target - do_current) / denom)

    # Mặc định: mô phỏng chính xác theo do_model.step (có tính cả tiêu hao R(T))
    do_val = float(do_current)
    for sec in range(1, max_s + 1):
        next_do = do_model.step(do_val, temp_c, aerator_on=True, dt_s=1.0, params=do_params)
        if next_do <= do_val:
            return None  # tiêu hao >= tốc độ sục, không thể tăng tới ngưỡng
        do_val = next_do
        if do_val >= do_target:
            return float(sec)
    return None


def save_model(payload, path=DEFAULT_MODEL_PATH):
    """Lưu tham số mô hình và kết quả đánh giá ra file JSON."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return p


def load_model(path=DEFAULT_MODEL_PATH):
    """Đọc file JSON mô hình đã huấn luyện (trả về None nếu chưa có)."""
    p = Path(path)
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


# Công suất định mức mặc định (Watt) cho tải 5V của mô hình thu nhỏ
DEFAULT_POWER_W = {"aerator": 5.0, "pump": 5.0}
DEFAULT_K_PUMP = 0.011802
DEFAULT_T_ENV_C = 27.0
K_PUMP_BOUNDS = (0.001, 0.1)  # biên vật lý an toàn cho k_pump (s^-1)


def extract_pump_cooling_rows(readings, events, t_env_c=DEFAULT_T_ENV_C, min_duration_s=15.0, min_drop_c=0.5):
    """Trích xuất các mẫu làm mát hợp lệ từ lịch sử readings & device_events để học lại k_pump.

    Chỉ giữ các chu kỳ bơm chạy >= min_duration_s giây và nhiệt độ thực sự giảm >= min_drop_c °C.
    Trả về (rows, valid_cycles).
    """
    cycles = []
    on_ts = None
    for ev in events:
        if ev.get("device") != "pump":
            continue
        ts = float(ev["ts"])
        if bool(ev.get("on_off")):
            if on_ts is None:
                on_ts = ts
        elif on_ts is not None:
            if ts - on_ts >= min_duration_s:
                cycles.append((on_ts, ts))
            on_ts = None

    rows = []
    valid_cycles = 0
    for t_on, t_off in cycles:
        seg = [
            r for r in readings
            if r.get("temp") is not None and t_on <= float(r["ts"]) <= t_off
        ]
        if len(seg) < 3:
            continue
        t_start = float(seg[0]["temp"])
        t_end = float(seg[-1]["temp"])
        if t_start <= t_env_c + 1.0 or (t_start - t_end) < min_drop_c:
            continue

        valid_cycles += 1
        base_ts = float(seg[0]["ts"])
        for r in seg:
            dt_s = float(r["ts"]) - base_ts
            rows.append({
                "cycle_id": valid_cycles,
                "dt_s": dt_s,
                "temp_c": float(r["temp"]),
                "temp_start_c": t_start,
                "temp_env_c": float(t_env_c),
                "pump_on": 1,
            })

    return rows, valid_cycles


def predict_do_curve(do_start, temp_c, do_params, duration_s, step_s=5):
    """Sinh đường cong hồi phục DO (mg/L) khi bật máy sục khí (vẽ nét đứt trên Chart.js)."""
    if duration_s is None or duration_s < 0:
        return []
    points = [{"dt_s": 0, "do": round(float(do_start), 2)}]
    do_val = float(do_start)
    total_s = int(math.ceil(duration_s))
    for sec in range(1, total_s + 1):
        do_val = do_model.step(do_val, temp_c, aerator_on=True, dt_s=1.0, params=do_params)
        if sec % step_s == 0 or sec == total_s:
            points.append({"dt_s": sec, "do": round(do_val, 2)})
    return points


def compute_energy_stats(events, now_ts, current_devices=None, power_w=None, max_session_s=1800):
    """Tính thời gian chạy (giây) và điện năng tiêu thụ (Wh, kWh) từ danh sách device_events.

    events phải sắp theo thời gian tăng dần (cũ nhất đứng đầu).
    max_session_s: bỏ qua các cặp ON -> OFF kéo dài bất thường (do tắt server/ESP32 đột ngột chưa kịp ghi OFF).
    """
    power = power_w or DEFAULT_POWER_W
    on_since = {}
    run_s = {"aerator": 0.0, "pump": 0.0}

    for ev in events:
        dev = ev.get("device")
        if dev not in run_s:
            continue
        ts = float(ev["ts"])
        is_on = bool(ev.get("on_off"))
        if is_on:
            on_since[dev] = ts
        else:
            if dev in on_since:
                span = max(0.0, ts - on_since.pop(dev))
                if span <= max_session_s:
                    run_s[dev] += span

    # Nếu thiết bị vẫn đang bật tới hiện tại thì cộng nốt đoạn [on_since, now_ts]
    for dev, start_ts in on_since.items():
        if current_devices is None or current_devices.get(dev) is True:
            span = max(0.0, float(now_ts) - start_ts)
            if span <= max_session_s:
                run_s[dev] += span

    devices_out = {}
    total_wh = 0.0
    for dev, secs in run_s.items():
        w = float(power.get(dev, 5.0))
        wh = (secs / 3600.0) * w
        total_wh += wh
        devices_out[dev] = {
            "power_w": w,
            "run_s": round(secs, 1),
            "wh": round(wh, 4),
            "kwh": round(wh / 1000.0, 6),
        }

    return {
        "devices": devices_out,
        "total_wh": round(total_wh, 4),
        "total_kwh": round(total_wh / 1000.0, 6),
    }


class RecoveryTracker:
    """Theo dõi dự đoán thời gian hồi phục và sai số thực nghiệm cho Nhóm 15.2."""

    def __init__(self, config, model_path=DEFAULT_MODEL_PATH):
        self.config = config
        self.model_path = Path(model_path)
        self.model_info = load_model(self.model_path) or {}
        self.k_pump = float(self.model_info.get("k_pump_s_inv", DEFAULT_K_PUMP))
        self.t_env_c = float(config.get("pump", {}).get("env_temp_c", DEFAULT_T_ENV_C))

        # Trạng thái theo dõi chu kỳ bơm & sục khí thật để tính sai số thực nghiệm
        self._pump_cycle = None     # {"started_ts", "t_start_c", "pred_s", "k_pump"}
        self._aerator_cycle = None  # {"started_ts", "do_start", "pred_s"}
        self.last_pump_eval = None
        self.last_snapshot = None

    def retrain_from_db(self, db_path=db.DEFAULT_DB_PATH, min_cycles=2, alpha=1.0):
        """Học lại hệ số k_pump từ dữ liệu thực tế trong SQLite (pond.db) và lưu ra JSON."""
        readings = db.get_readings_since(0, db_path)
        events = db.get_device_events_since(0, db_path)
        rows, valid_cycles = extract_pump_cooling_rows(readings, events, t_env_c=self.t_env_c)

        if valid_cycles < min_cycles:
            raise ValueError(
                f"Cần ít nhất {min_cycles} chu kỳ bơm làm mát hợp lệ (≥15s, giảm ≥0.5°C) "
                f"trong dữ liệu lịch sử (hiện có {valid_cycles})."
            )

        k_new = fit_k_pump_ridge(rows, alpha=alpha)
        lo, hi = K_PUMP_BOUNDS
        if not (lo <= k_new <= hi):
            raise ValueError(
                f"Hệ số k_pump học được ({k_new:.6f} s⁻¹) nằm ngoài biên vật lý an toàn [{lo}, {hi}], "
                "giữ nguyên mô hình cũ."
            )

        k_old = self.k_pump
        self.k_pump = k_new
        self.model_info = {
            **self.model_info,
            "model_type": "newton_cooling_ridge",
            "source": "retrain_from_db",
            "retrained_at_utc": datetime.now(timezone.utc).isoformat(),
            "k_pump_s_inv": round(k_new, 6),
            "k_pump_previous_s_inv": round(k_old, 6),
            "retrain_cycles": valid_cycles,
            "retrain_rows": len(rows),
        }
        save_model(self.model_info, self.model_path)

        return {
            "k_pump_old": round(k_old, 6),
            "k_pump_new": round(k_new, 6),
            "valid_cycles": valid_cycles,
            "total_rows": len(rows),
        }

    def on_device_state(self, device, is_on, ts, current_temp=None, current_do=None, db_path=None):
        """Gọi khi thiết bị đổi trạng thái thật (từ pond1/state), ghi lịch sử dự đoán khi kết thúc chu kỳ."""
        if device == "pump":
            t_target = float(self.config["pump"]["cool_off_below_c"])
            if is_on and self._pump_cycle is None:
                pred_s = (
                    predict_pump_time(current_temp, t_target, self.t_env_c, self.k_pump)
                    if current_temp is not None
                    else None
                )
                self._pump_cycle = {
                    "started_ts": float(ts),
                    "t_start_c": round(current_temp, 2) if current_temp is not None else None,
                    "pred_s": round(pred_s, 1) if pred_s is not None else None,
                    "k_pump": round(self.k_pump, 6),
                }
            elif not is_on and self._pump_cycle is not None:
                actual_s = round(max(0.0, float(ts) - self._pump_cycle["started_ts"]), 1)
                pred_s = self._pump_cycle["pred_s"]
                err_s = round(pred_s - actual_s, 1) if pred_s is not None else None
                t_end = round(current_temp, 2) if current_temp is not None else None
                self.last_pump_eval = {
                    "t_start_c": self._pump_cycle["t_start_c"],
                    "t_end_c": t_end,
                    "pred_s": pred_s,
                    "actual_s": actual_s,
                    "error_s": err_s,
                    "ts": int(ts),
                }
                if db_path is not None and actual_s >= 3.0:
                    db.add_recovery_log(
                        int(ts), "pump", self._pump_cycle["t_start_c"], t_end,
                        pred_s, actual_s, err_s, self._pump_cycle["k_pump"], db_path,
                    )
                self._pump_cycle = None

        elif device == "aerator":
            do_target = float(self.config["do_model"]["aerator_off_above"])
            if is_on and self._aerator_cycle is None:
                pred_s = (
                    predict_aerator_time(current_do, do_target, current_temp, self.config["do_model"])
                    if (current_do is not None and current_temp is not None)
                    else None
                )
                self._aerator_cycle = {
                    "started_ts": float(ts),
                    "do_start": round(current_do, 2) if current_do is not None else None,
                    "pred_s": round(pred_s, 1) if pred_s is not None else None,
                }
            elif not is_on and self._aerator_cycle is not None:
                actual_s = round(max(0.0, float(ts) - self._aerator_cycle["started_ts"]), 1)
                pred_s = self._aerator_cycle["pred_s"]
                err_s = round(pred_s - actual_s, 1) if pred_s is not None else None
                do_end = round(current_do, 2) if current_do is not None else None
                if db_path is not None and actual_s >= 3.0:
                    db.add_recovery_log(
                        int(ts), "aerator", self._aerator_cycle["do_start"], do_end,
                        pred_s, actual_s, err_s, None, db_path,
                    )
                self._aerator_cycle = None

    def compute(self, temp_c, do_est, devices):
        """Tính gói dữ liệu hồi phục gắn vào pond1/twin và trả cho GET /api/recovery."""
        pump_cfg = self.config["pump"]
        do_cfg = self.config["do_model"]

        t_target = float(pump_cfg["cool_off_below_c"])
        do_target = float(do_cfg["aerator_off_above"])

        pump_eta_s = predict_pump_time(temp_c, t_target, self.t_env_c, self.k_pump)
        aerator_eta_s = predict_aerator_time(do_est, do_target, temp_c, do_cfg, method="sim")

        # Vẽ đường cong hạ nhiệt khi nhiệt độ đang cao hơn ngưỡng tắt bơm (hoặc bơm đang bật)
        cooling_curve = []
        if pump_eta_s is not None and pump_eta_s > 0:
            dur = min(pump_eta_s, 300.0)
            cooling_curve = predict_cooling_curve(temp_c, self.t_env_c, self.k_pump, dur, step_s=5)

        # Vẽ đường cong hồi phục DO khi DO đang thấp hơn ngưỡng tắt sục khí (hoặc sục khí đang bật)
        do_curve = []
        if aerator_eta_s is not None and aerator_eta_s > 0 and (
            do_est < do_target and (devices.get("aerator") or do_est < float(do_cfg["aerator_on_below"]) + 1.0)
        ):
            dur = min(aerator_eta_s, 300.0)
            do_curve = predict_do_curve(do_est, temp_c, do_cfg, dur, step_s=5)

        test_mae_s = (self.model_info.get("test_metrics_time_to_30c") or {}).get("mae_s")
        test_r2 = (self.model_info.get("test_metrics_temp") or {}).get("r2")

        snapshot = {
            "k_pump": round(self.k_pump, 6),
            "t_env_c": self.t_env_c,
            "t_target_c": t_target,
            "do_target": do_target,
            "pump_eta_s": round(pump_eta_s, 1) if pump_eta_s is not None else None,
            "aerator_eta_s": round(aerator_eta_s, 1) if aerator_eta_s is not None else None,
            "cooling_curve": cooling_curve,
            "do_curve": do_curve,
            "last_pump_eval": self.last_pump_eval,
            "model_mae_s": test_mae_s,
            "model_r2": test_r2,
        }
        self.last_snapshot = snapshot
        return snapshot
