"""
نظام مراقبة الطريق الخارجي - Road Monitoring System
=======================================================
المتطلبات:
- pip install ultralytics opencv-python requests numpy
- يحتاج ملف best.pt (موديل YOLO المدرّب)

المنطق:
1. الكاميرا تكتشف السيارات في الطريق
2. تحسب المسافة التقريبية لكل سيارة مكتشفة
3. تتابع حركة سيارتك (الكاميرا ثابتة في سيارتك)
4. إذا بقيت سيارتك ثابتة لـ 5 دقائق والسيارات الأخرى تتحرك → تنبيه
5. بدون صوت عند الاكتشاف
"""

from ultralytics import YOLO
import cv2
import time
import requests
import numpy as np
from collections import deque
import mysql.connector

DB_CONFIG = {
    "host": "localhost",
    "user": "root",
    "password": "",
    "database": "raqeeb"
}

def save_alert(status):
    try:
        conn = mysql.connector.connect(**DB_CONFIG)
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO alerts (vehicle_id, user_id, alert_type, alert_message, latitude, longitude)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (1, 5, "danger", "Vehicle stopped while traffic is moving", "0.0", "0.0")
        )
        conn.commit()
        print(f"[DB] Success: Alert saved!")
        cursor.close()
        conn.close()
    except Exception as e:
        print(f"[DB] Error: {e}")

# ─────────────────────────────────────────────
# إعدادات عامة
# ─────────────────────────────────────────────

MODEL_PATH = "best.pt"
API_URL = "http://localhost/raqeeb/alert_api.php"# غيّر هذا

# مدة التوقف قبل الإرسال (بالثواني) — 5 دقائق = 300
STOP_ALERT_TIME = 15

# عرض السيارة الحقيقي بالمتر (مرجع لحساب المسافة)
REAL_CAR_WIDTH_M    = 1.8
# البُعد الافتراضي البؤري للكاميرا (calibrate حسب كاميرتك)
FOCAL_LENGTH_PX     = 700.0

# نافذة لحفظ المواضع السابقة للكشف (لتقدير الحركة)
HISTORY_LEN = 30   # آخر 30 فريم

# حد الحركة: أقل من هذا البكسل = ثابت
MOVEMENT_THRESHOLD_PX = 15

# نسبة السيارات المتحركة التي تعني أن الطريق متحرك
MOVING_RATIO_THRESHOLD = 0.5

# ── تثبيت القرار: نسبة الفريمات التي يجب أن تقول "واقف" داخل النافذة
# 0.80 = 80% من آخر N فريم يقولون واقف → نعتبره واقفاً حقاً
STOPPED_VOTE_RATIO   = 0.80   # للحكم بأن سيارتنا واقفة
MOVING_VOTE_RATIO    = 0.60   # للحكم بأن الطريق يتحرك
VOTE_WINDOW          = 60     # عدد الفريمات في نافذة التصويت (~2 ثانية بـ30fps)

# فترة سماح: لو "تحرك" أقل من هذه الثواني لا نعيد العداد (زحمة / إشارة)
GRACE_PERIOD_SEC     = 20    # ثانية — تجاهل الحركة القصيرة

# ─────────────────────────────────────────────
# دوال مساعدة
# ─────────────────────────────────────────────

def estimate_distance(bbox_width_px: float) -> float:
    """
    حساب المسافة التقريبية بالمتر باستخدام صيغة المثلثات المتشابهة:
        distance = (عرض_حقيقي × البُعد_البؤري) / عرض_bbox_بالبكسل
    """
    if bbox_width_px <= 0:
        return float('inf')
    return (REAL_CAR_WIDTH_M * FOCAL_LENGTH_PX) / bbox_width_px


def get_center(box) -> tuple:
    """إرجاع مركز الـ bounding box."""
    x1, y1, x2, y2 = box
    return ((x1 + x2) / 2, (y1 + y2) / 2)


def boxes_iou(b1, b2) -> float:
    """حساب نسبة التقاطع بين صندوقين."""
    xa = max(b1[0], b2[0]); ya = max(b1[1], b2[1])
    xb = min(b1[2], b2[2]); yb = min(b1[3], b2[3])
    inter = max(0, xb - xa) * max(0, yb - ya)
    area1 = (b1[2]-b1[0]) * (b1[3]-b1[1])
    area2 = (b2[2]-b2[0]) * (b2[3]-b2[1])
    union = area1 + area2 - inter
    return inter / union if union > 0 else 0.0


def send_alert(status: str, details: dict):
    """إرسال تنبيه للخادم."""
    try:
        payload = {"status": status, "time": time.time(), **details}
        requests.post(API_URL, json=payload, timeout=5)
        print(f"[API] تم إرسال التنبيه: {status}")
    except Exception as e:
        print(f"[API] ⚠️ فشل إرسال التنبيه: {e}")


# ─────────────────────────────────────────────
# تتبع السيارات
# ─────────────────────────────────────────────

class VehicleTracker:
    """
    يتتبع السيارات المكتشفة ويحسب:
    - نسبة السيارات المتحركة
    - حركة "سيارتنا" (عبر متوسط الإزاحة الكلي للمشهد)
    """

    def __init__(self):
        self.tracks: dict[int, deque] = {}   # id → deque of centers
        self.next_id = 0

    def update(self, current_boxes: list) -> dict:
        """
        تحديث التتبع وإرجاع dict:
            {track_id: {"box": ..., "dist_m": ..., "moving": bool}}
        """
        if not current_boxes:
            return {}

        # مطابقة بالـ IoU مع التراك السابق
        matched_ids = {}
        used_tracks = set()

        for box in current_boxes:
            best_id, best_iou = None, 0.3  # حد أدنى للـ IoU
            for tid, hist in self.tracks.items():
                if tid in used_tracks:
                    continue
                last_box = hist[-1]["box"]
                iou = boxes_iou(box, last_box)
                if iou > best_iou:
                    best_iou = iou
                    best_id = tid

            if best_id is None:
                best_id = self.next_id
                self.next_id += 1
                self.tracks[best_id] = deque(maxlen=HISTORY_LEN)

            cx, cy = get_center(box)
            dist    = estimate_distance(box[2] - box[0])
            self.tracks[best_id].append({"box": box, "cx": cx, "cy": cy, "dist": dist})
            matched_ids[best_id] = box
            used_tracks.add(best_id)

        # حذف التراكات القديمة غير المرئية
        for tid in list(self.tracks.keys()):
            if tid not in matched_ids:
                del self.tracks[tid]

        # بناء النتيجة
        result = {}
        for tid, box in matched_ids.items():
            hist  = self.tracks[tid]
            dist  = hist[-1]["dist"]

            # تحديد الحركة: فرق المراكز بين أول وآخر نقطة
            moving = False
            if len(hist) >= 5:
                dx = hist[-1]["cx"] - hist[0]["cx"]
                dy = hist[-1]["cy"] - hist[0]["cy"]
                if (dx**2 + dy**2) ** 0.5 > MOVEMENT_THRESHOLD_PX:
                    moving = True

            result[tid] = {"box": box, "dist_m": dist, "moving": moving}

        return result


# ─────────────────────────────────────────────
# نظام قرار التوقف
# ─────────────────────────────────────────────

class StopDetector:
    """
    يقرر إذا كانت سيارتنا متوقفة بينما الطريق متحرك.

    المنطق المحسّن:
    ─────────────────────────────────────────────────────
    1. نافذة تصويت (VOTE_WINDOW فريم):
       - نجمع "أصوات" كل فريم: هل سيارتنا واقفة؟ هل الطريق يتحرك؟
       - نحكم بالأغلبية (STOPPED_VOTE_RATIO / MOVING_VOTE_RATIO)
       → يمنع انقطاع العداد من اهتزازة كاميرا واحدة

    2. فترة سماح (GRACE_PERIOD_SEC):
       - لو ظهرت "حركة" لمدة قصيرة (إشارة / زحمة تمشي ببطء)
         لا نعيد العداد من الصفر
       - نعيد العداد فقط لو الحركة استمرت > GRACE_PERIOD_SEC
       → يتعامل مع الزحمة وإشارات المرور بشكل صحيح
    """

    def __init__(self):
        self.stop_since:      float | None = None
        self.alert_sent:      bool         = False
        self.moving_since:    float | None = None   # متى بدأنا نرصد حركة (للسماح)

        # optical flow
        self.prev_gray   = None
        self.flow_history = deque(maxlen=HISTORY_LEN)

        # نوافذ التصويت
        self.our_car_votes = deque(maxlen=VOTE_WINDOW)   # True = واقف في هذا الفريم
        self.road_votes    = deque(maxlen=VOTE_WINDOW)   # True = الطريق يتحرك

    # ── Optical Flow ──────────────────────────────────────────────────────────
    def _scene_motion(self, gray_frame) -> float:
        """
        متوسط حركة المشهد الكلي.
        قيمة عالية  → الكاميرا تتحرك (سيارتنا تسير).
        قيمة منخفضة → الكاميرا ثابتة (سيارتنا واقفة).
        """
        if self.prev_gray is None:
            self.prev_gray = gray_frame
            return 0.0
        flow = cv2.calcOpticalFlowFarneback(
            self.prev_gray, gray_frame,
            None, 0.5, 3, 15, 3, 5, 1.2, 0
        )
        self.prev_gray = gray_frame
        mag = np.sqrt(flow[..., 0] ** 2 + flow[..., 1] ** 2)
        return float(np.mean(mag))

    # ── تحديث رئيسي ───────────────────────────────────────────────────────────
    def update(self, frame, tracked: dict) -> dict:
        now  = time.time()
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

        # ── 1. قياس حركة المشهد ────────────────────────────────────────────
        scene_flow = self._scene_motion(gray)
        self.flow_history.append(scene_flow)
        avg_flow = float(np.mean(self.flow_history))

        # تصويت الفريم الحالي لسيارتنا (واقفة إذا flow منخفض)
        our_stopped_now = avg_flow <= 1.5
        self.our_car_votes.append(our_stopped_now)

        # ── 2. حالة السيارات الأخرى ────────────────────────────────────────
        moving_count = sum(1 for v in tracked.values() if v["moving"])
        total        = len(tracked)
        road_moving_now = (total > 0) and (moving_count / total >= MOVING_RATIO_THRESHOLD)
        self.road_votes.append(road_moving_now)

        # ── 3. قرار بالأغلبية (نافذة التصويت) ─────────────────────────────
        if len(self.our_car_votes) >= VOTE_WINDOW // 2:
            our_stopped_decided = (
                sum(self.our_car_votes) / len(self.our_car_votes) >= STOPPED_VOTE_RATIO
            )
            road_moving_decided = (
                sum(self.road_votes)    / len(self.road_votes)    >= MOVING_VOTE_RATIO
            )
        else:
            # لم تكتمل النافذة بعد → لا نحكم
            our_stopped_decided = False
            road_moving_decided = False

        our_car_moving = not our_stopped_decided

        # ── 4. منطق العداد مع فترة السماح ─────────────────────────────────
        stopped_seconds = 0.0
        alert           = False

        if our_stopped_decided and road_moving_decided:
            # سيارتنا واقفة + الطريق يتحرك
            self.moving_since = None          # ألغِ أي توقيت سماح سابق

            if self.stop_since is None:
                self.stop_since = now
                self.alert_sent = False
                print(f"[{time.strftime('%H:%M:%S')}] My car appears stopped — timer started")

            stopped_seconds = now - self.stop_since

            if stopped_seconds >= STOP_ALERT_TIME and not self.alert_sent:
                alert           = True
                self.alert_sent = True

        else:
            # سيارتنا تتحرك أو الطريق واقف
            if self.stop_since is not None:
                # ── فترة السماح: لا نعيد العداد فوراً ──────────────────────
                if self.moving_since is None:
                    self.moving_since = now   # سجّل بداية "الحركة المحتملة"

                grace_elapsed = now - self.moving_since

                if grace_elapsed >= GRACE_PERIOD_SEC:
                    # الحركة حقيقية (مش إشارة أو زحمة قصيرة) → أعد العداد
                    print(f"[{time.strftime('%H:%M:%S')}] Movement confirmed — timer reset")
                    self.stop_since   = None
                    self.moving_since = None
                    self.alert_sent   = False
                else:
                    # لا نزال في فترة السماح → احتفظ بالعداد
                    stopped_seconds = now - self.stop_since
            else:
                self.moving_since = None

        return {
            "our_car_moving" : our_car_moving,
            "road_moving"    : road_moving_decided,
            "stopped_seconds": stopped_seconds,
            "alert"          : alert,
            "flow"           : round(avg_flow, 2),
        }


# ─────────────────────────────────────────────
# رسم المعلومات على الإطار
# ─────────────────────────────────────────────

def draw_overlay(frame, tracked: dict, status: dict):
    h, w = frame.shape[:2]

    for tid, info in tracked.items():
        x1, y1, x2, y2 = [int(v) for v in info["box"]]
        dist   = info["dist_m"]
        moving = info["moving"]

        color = (0, 200, 0) if moving else (0, 100, 255)
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)

        label = f"ID{tid} | {dist:.1f}m | {'متحرك' if moving else 'واقف'}"
        cv2.putText(frame, label, (x1, y1 - 8),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 2)

    # شريط المعلومات العلوي
    our_status  = ">> My Car: MOVING"  if status["our_car_moving"] else "|| My Car: STOPPED"
    road_status = ">> Road:  MOVING"   if status["road_moving"]    else "-- Road:  STILL"
    stopped_s   = int(status["stopped_seconds"])
    stop_text   = f"Stopped for: {stopped_s // 60}m {stopped_s % 60}s  |  Flow: {status.get('flow', 0):.2f}"

    cv2.rectangle(frame, (0, 0), (w, 80), (20, 20, 20), -1)
    cv2.putText(frame, our_status,  (10, 22),  cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255,255,255), 2)
    cv2.putText(frame, road_status, (10, 47),  cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255,255,255), 2)
    cv2.putText(frame, stop_text,   (10, 72),  cv2.FONT_HERSHEY_SIMPLEX, 0.50, (180,180,180), 1)

    if status["alert"]:
        cv2.rectangle(frame, (0, h-60), (w, h), (0, 0, 200), -1)
        cv2.putText(frame, "⚠️ تنبيه: سيارتك متوقفة والطريق يتحرك!",
                    (10, h - 20), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (255,255,255), 2)

    return frame


# ─────────────────────────────────────────────
# الحلقة الرئيسية
# ─────────────────────────────────────────────

def main():
    print("[نظام مراقبة الطريق] جاري التشغيل...")

    model   = YOLO(MODEL_PATH)
    cap     = cv2.VideoCapture(0)

    if not cap.isOpened():
        print("❌ تعذّر فتح الكاميرا")
        return
        time.sleep(2)

    tracker  = VehicleTracker()
    detector = StopDetector()

    while True:
        ret, frame = cap.read()
        if not ret:
            break

        # ───── YOLO: كشف السيارات (بدون صوت – verbose=False) ─────
        results = model(frame, verbose=False)

        current_boxes = []
        if results[0].boxes is not None:
            for box in results[0].boxes.xyxy.tolist():
                current_boxes.append(box)

        # ───── تتبع السيارات وحساب المسافات ─────
        tracked = tracker.update(current_boxes)

        # ───── قرار التوقف ─────
        status = detector.update(frame, tracked)

        # ───── إرسال تنبيه لو احتجنا ─────
        if status["alert"]:
            moving_vehicles = {
                tid: {"dist_m": round(v["dist_m"], 1)}
                for tid, v in tracked.items() if v["moving"]
            }
            send_alert("car_stopped_in_traffic", {
                "stopped_for_seconds": int(status["stopped_seconds"]),
                "moving_vehicles_nearby": moving_vehicles,
            })
            save_alert("car_stopped_in_traffic")

        # ───── رسم النتائج ─────
        annotated = draw_overlay(frame.copy(), tracked, status)
        cv2.imshow("Road Monitoring System", annotated)

        if cv2.waitKey(1) & 0xFF == ord('q'):
            break

    cap.release()
    cv2.destroyAllWindows()
    print("[نظام مراقبة الطريق] انتهى.")


if __name__ == "__main__":
    main()
