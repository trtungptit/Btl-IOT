"""Huấn luyện và đánh giá mô hình dự đoán thời gian hồi phục bơm làm mát (Nhóm 15.2).

Chạy từ thư mục gốc repo:
    .venv\\Scripts\\python.exe tools/train_recovery_model.py
"""

import csv
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

# Đảm bảo import được package `server` khi chạy trực tiếp từ tools/
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from server import group15_2_recovery as recovery

DATA_CSV = ROOT / "data" / "simulated_pump_cooling.csv"
MODEL_OUT = ROOT / "data" / "recovery_model.json"
RIDGE_ALPHA = 1.0
TARGET_TEMP_C = 30.0


def load_csv(path):
    with open(path, "r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def actual_time_to_target(cycle_rows, target_temp):
    """Nội suy tuyến tính thời điểm thực tế (giây) nhiệt độ chạm target_temp."""
    ordered = sorted(cycle_rows, key=lambda r: float(r["dt_s"]))
    for prev, cur in zip(ordered, ordered[1:]):
        t0, y0 = float(prev["dt_s"]), float(prev["temp_c"])
        t1, y1 = float(cur["dt_s"]), float(cur["temp_c"])
        if y0 >= target_temp >= y1 and y0 != y1:
            frac = (y0 - target_temp) / (y0 - y1)
            return t0 + frac * (t1 - t0)
    return None


def evaluate_temp_predictions(rows, k_pump):
    y_true = np.array([float(r["temp_c"]) for r in rows], dtype=float)
    y_pred = np.array(
        [
            recovery.predict_temp_newton(
                float(r["temp_start_c"]),
                float(r["temp_env_c"]),
                k_pump,
                float(r["dt_s"]),
            )
            for r in rows
        ],
        dtype=float,
    )
    err = y_true - y_pred
    mae = float(np.mean(np.abs(err)))
    rmse = float(np.sqrt(np.mean(err**2)))
    ss_res = float(np.sum(err**2))
    ss_tot = float(np.sum((y_true - np.mean(y_true)) ** 2))
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 1.0
    return {"mae_c": round(mae, 4), "rmse_c": round(rmse, 4), "r2": round(r2, 5)}


def evaluate_time_predictions(rows, k_pump, target_temp=TARGET_TEMP_C):
    by_cycle = defaultdict(list)
    for r in rows:
        by_cycle[int(r["cycle_id"])].append(r)

    details = []
    abs_errors = []
    for cid in sorted(by_cycle):
        c_rows = by_cycle[cid]
        actual_s = actual_time_to_target(c_rows, target_temp)
        t_start = float(c_rows[0]["temp_start_c"])
        t_env = float(c_rows[0]["temp_env_c"])
        pred_s = recovery.predict_pump_time(t_start, target_temp, t_env, k_pump)
        if actual_s is not None and pred_s is not None:
            err_s = pred_s - actual_s
            abs_errors.append(abs(err_s))
            details.append({
                "cycle_id": cid,
                "t_start_c": t_start,
                "t_env_c": t_env,
                "actual_s": round(actual_s, 2),
                "pred_s": round(pred_s, 2),
                "error_s": round(err_s, 2),
            })

    mae_s = round(float(np.mean(abs_errors)), 2) if abs_errors else None
    return {"target_temp_c": target_temp, "mae_s": mae_s, "cycles": details}


def main():
    rows = load_csv(DATA_CSV)
    cycle_ids = sorted({int(r["cycle_id"]) for r in rows})
    split_idx = int(len(cycle_ids) * 0.8)  # 80% train, 20% test
    train_ids = set(cycle_ids[:split_idx])
    test_ids = set(cycle_ids[split_idx:])

    train_rows = [r for r in rows if int(r["cycle_id"]) in train_ids]
    test_rows = [r for r in rows if int(r["cycle_id"]) in test_ids]

    # 1. Train trên tập Train (20 chu kỳ) để đánh giá khách quan trên tập Test (5 chu kỳ)
    k_pump_train = recovery.fit_k_pump_ridge(train_rows, alpha=RIDGE_ALPHA)
    temp_metrics = evaluate_temp_predictions(test_rows, k_pump_train)
    time_metrics = evaluate_time_predictions(test_rows, k_pump_train, TARGET_TEMP_C)

    # 2. Huấn luyện cuối cùng trên toàn bộ 25 chu kỳ để triển khai lên server
    k_pump_full = recovery.fit_k_pump_ridge(rows, alpha=RIDGE_ALPHA)

    model_payload = {
        "model_type": "newton_cooling_ridge",
        "trained_at_utc": datetime.now(timezone.utc).isoformat(),
        "dataset": str(DATA_CSV.relative_to(ROOT)),
        "ridge_alpha": RIDGE_ALPHA,
        "total_cycles": len(cycle_ids),
        "total_rows": len(rows),
        "train_cycles": len(train_ids),
        "test_cycles": len(test_ids),
        "k_pump_s_inv": round(k_pump_full, 6),
        "k_pump_train_split_s_inv": round(k_pump_train, 6),
        "test_metrics_temp": temp_metrics,
        "test_metrics_time_to_30c": {
            "target_temp_c": time_metrics["target_temp_c"],
            "mae_s": time_metrics["mae_s"],
        },
    }
    saved_path = recovery.save_model(model_payload, MODEL_OUT)

    print("=== KẾT QUẢ HUẤN LUYỆN MÔ HÌNH BƠM LÀM MÁT (NHÓM 15.2) ===")
    print(f"Tổng dữ liệu       : {len(rows)} mẫu ({len(cycle_ids)} chu kỳ)")
    print(f"Chia tập Train/Test: {len(train_ids)} chu kỳ train / {len(test_ids)} chu kỳ test")
    print(f"k_pump (train 80%) : {k_pump_train:.6f} s^-1")
    print(f"k_pump (full 100%) : {k_pump_full:.6f} s^-1")
    print()
    print("--- Đánh giá trên tập Test (nhiệt độ T(t)) ---")
    print(f"MAE  : {temp_metrics['mae_c']:.4f} °C")
    print(f"RMSE : {temp_metrics['rmse_c']:.4f} °C")
    print(f"R^2  : {temp_metrics['r2']:.5f}")
    print()
    print(f"--- Đánh giá dự đoán thời gian hạ về {TARGET_TEMP_C:.1f} °C (tập Test) ---")
    print(f"MAE thời gian: {time_metrics['mae_s']} giây")
    for c in time_metrics["cycles"]:
        print(
            f"  Cycle {c['cycle_id']:>2}: T_start={c['t_start_c']:.2f}°C, T_env={c['t_env_c']:.2f}°C | "
            f"Thực tế={c['actual_s']:>5.1f}s, Dự đoán={c['pred_s']:>5.1f}s (Lệch {c['error_s']:+.1f}s)"
        )
    print()
    print(f"Đã lưu mô hình tại: {saved_path}")


if __name__ == "__main__":
    main()
