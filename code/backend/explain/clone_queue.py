# explain/clone_queue.py
# ============================================================
# 声音复刻排队与批量采购调度
#
# 为什么要排队而不是即时训练：
#   音色槽位按「单次下单数量」阶梯计价（138/88/58/38/28 元），
#   攒够一批再采购能显著降本。极端例子：买 51 个比买 50 个还便宜 2412 元。
#
# 但排队不能无限等：
#   用户提交后最长等 3 天，所以到 2.5 天（可配）就必须强制触发采购，
#   哪怕数量没凑到下一档。用户体验优先于省钱。
#
# 采购本身是人工动作（控制台下单），系统负责：
#   1. 判断何时该下单、下多少
#   2. 生成管理员告警
#   3. 管理员录入拿到的 speaker_id 后，自动分配槽位并训练
# ============================================================

import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from config import (
    CLONE_BATCH_DEADLINE_HOURS,
    CLONE_BATCH_MIN_QUANTITY,
    CLONE_MAX_WAIT_HOURS,
    VOICE_CLONE_MONITOR_ENABLED,
    VOICE_CLONE_MONITOR_INTERVAL_SECONDS,
)
from payment.voice_slot_pricing import next_tier_hint, plan_purchase
from core.time_utils import utc_now

logger = logging.getLogger(__name__)


@dataclass
class BatchDecision:
    should_order: bool
    reason: str                       # tier_reached | deadline | none
    pending_count: int
    plan: Optional[Dict[str, Any]]
    hint: Optional[Dict[str, Any]]    # 距离下一档还差几个
    hours_to_deadline: Optional[float]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "should_order": self.should_order,
            "reason": self.reason,
            "pending_count": self.pending_count,
            "plan": self.plan,
            "next_tier_hint": self.hint,
            "hours_to_deadline": self.hours_to_deadline,
        }


class VoiceCloneQueue:
    """排队、批量采购决策、槽位分配与训练。"""

    def __init__(self, db, clone_service):
        self.db = db
        self.clone_service = clone_service

    # ------------------------------------------------------------------
    # 排队
    # ------------------------------------------------------------------

    def enqueue(
        self,
        user_id: int,
        audio_bytes: bytes,
        voice_name: str,
        audio_format: str = "wav",
        reference_text: str = "",
        storage_dir: str = "",
    ) -> Dict[str, Any]:
        """把录音落盘并排队。

        注意：这里必须持久化录音——训练要等到攒批之后才发生。
        录音属于家长声纹，训练成功后由 cleanup_audio() 删除，不长期保留。
        """
        storage_dir = storage_dir or self._default_storage_dir()
        os.makedirs(storage_dir, exist_ok=True)
        previous = self.db.get_voice_clone_request(user_id) or {}
        filename = f"clone_{user_id}_{int(utc_now().timestamp())}_{os.urandom(4).hex()}.{audio_format}"
        path = os.path.join(storage_dir, filename)
        with open(path, "wb") as target:
            target.write(audio_bytes)

        request = self.db.create_voice_clone_request(
            user_id=user_id,
            audio_path=path,
            voice_name=voice_name,
            audio_format=audio_format,
            reference_text=reference_text,
            max_wait_hours=CLONE_MAX_WAIT_HOURS,
        )
        old_path = str(previous.get("audio_path") or "")
        if old_path and old_path != path:
            self.cleanup_audio(old_path)
        logger.info(
            "声音复刻已排队 user=%s request=%s 截止=%s",
            user_id, request.get("id"), request.get("deadline_at"),
        )
        return request

    @staticmethod
    def _default_storage_dir() -> str:
        from config import DATA_DIR

        return os.path.join(DATA_DIR, "voice_samples")

    def queue_position(self, user_id: int) -> int:
        """用户在队列中的位置（从 1 开始），不在队列返回 0。"""
        queued = self.db.list_voice_clone_requests(status="queued")
        for index, item in enumerate(queued, start=1):
            if item.get("user_id") == user_id:
                return index
        return 0

    # ------------------------------------------------------------------
    # 批量采购决策
    # ------------------------------------------------------------------

    def evaluate_batch(self, now: Optional[datetime] = None) -> BatchDecision:
        """判断现在是否该下单采购槽位，以及买多少最划算。"""
        now = now or utc_now()
        pending = self.db.count_queued_voice_clone_requests()
        if pending <= 0:
            return BatchDecision(False, "none", 0, None, None, None)

        # 已有空闲槽位可以直接消化的部分不用再买
        free_slots = self.db.count_free_voice_slots()
        need = max(0, pending - free_slots)

        plan = plan_purchase(need) if need > 0 else None
        hint = next_tier_hint(need) if need > 0 else None

        earliest = self.db.earliest_queued_deadline()
        hours_left = None
        deadline_hit = False
        if earliest:
            hours_left = (earliest - now).total_seconds() / 3600
            # 留出余量：最早那条到期前 CLONE_BATCH_DEADLINE_HOURS 小时就必须动手，
            # 采购和训练本身也要时间
            deadline_hit = hours_left <= CLONE_BATCH_DEADLINE_HOURS

        if need <= 0:
            # 槽位够用，不需要采购，直接可以训练
            return BatchDecision(False, "slots_available", pending, None, hint, hours_left)

        if deadline_hit:
            return BatchDecision(True, "deadline", pending, plan.to_dict() if plan else None, hint, hours_left)
        if need >= CLONE_BATCH_MIN_QUANTITY:
            return BatchDecision(True, "tier_reached", pending, plan.to_dict() if plan else None, hint, hours_left)
        return BatchDecision(False, "waiting", pending, plan.to_dict() if plan else None, hint, hours_left)

    def raise_purchase_alert(self, decision: BatchDecision) -> None:
        """通知管理员去控制台下单。采购是人工动作，系统只负责提醒。"""
        plan = decision.plan or {}
        urgency = "即将超时" if decision.reason == "deadline" else "已达批量档位"
        message = (
            f"声音复刻待处理 {decision.pending_count} 人（{urgency}）。"
            f"建议采购 {plan.get('quantity')} 个音色槽位，"
            f"单价 {plan.get('unit_price_cents', 0) / 100:.0f} 元，"
            f"合计 {plan.get('total_cents', 0) / 100:.0f} 元"
        )
        if plan.get("saving_cents"):
            message += f"（比按需采购省 {plan['saving_cents'] / 100:.0f} 元，多 {plan.get('spare', 0)} 个备用槽）"
        self.db.create_admin_alert(
            "voice_slot_purchase_needed",
            message,
            severity="warning" if decision.reason != "deadline" else "error",
            details=decision.to_dict(),
        )
        logger.warning("声音复刻采购提醒：%s", message)

    # ------------------------------------------------------------------
    # 槽位到货后：分配 + 训练
    # ------------------------------------------------------------------

    def process_queue(self, limit: int = 50) -> Dict[str, int]:
        """把排队中的申请分配到空闲槽位并训练。槽位不足时到此为止。"""
        stats = {"trained": 0, "failed": 0, "no_slot": 0}
        for request in self.db.list_voice_clone_requests(status="queued", limit=limit):
            if not self.db.claim_voice_clone_request_for_training(request["id"]):
                continue
            slot = self.db.claim_voice_slot(request["user_id"])
            if not slot:
                self.db.update_voice_clone_request(
                    request["id"], status="queued", submitted_at=None
                )
                stats["no_slot"] += 1
                break  # 槽位用完了，后面的也不用试
            try:
                self._train(request, slot)
                stats["trained"] += 1
            except Exception as exc:
                logger.exception("复刻训练失败 request=%s", request["id"])
                self.db.update_voice_clone_request(
                    request["id"], status="failed", error_message=str(exc)[:500]
                )
                stats["failed"] += 1
        return stats

    def _train(self, request: Dict[str, Any], slot: Dict[str, Any]) -> None:
        path = request.get("audio_path", "")
        if not path or not os.path.isfile(path):
            raise RuntimeError("录音文件已丢失，请提醒用户重新录制")

        self.db.update_voice_clone_request(request["id"], speaker_id=slot["speaker_id"])
        with open(path, "rb") as source:
            audio_bytes = source.read()

        cloned = self.clone_service.clone(
            user_id=request["user_id"],
            audio_bytes=audio_bytes,
            voice_name=request.get("voice_name", "我的声音"),
            audio_format=request.get("audio_format", "wav"),
            reference_text=request.get("reference_text", ""),
            existing_voice_id=slot["speaker_id"],
        )
        # 训练结果必须先写入用户资料，前端才能试听并在确认后启用该音色。
        # 延迟导入可避免 explain 与 user 包在应用启动时互相依赖。
        from user import save_cloned_voice

        save_cloned_voice(self.db, request["user_id"], cloned.to_dict())
        self.db.consume_slot_training(slot["speaker_id"])
        self.db.update_voice_clone_request(
            request["id"], status="pending_confirm", completed_at=utc_now(), audio_path="", reference_text=""
        )
        self.cleanup_audio(path)
        logger.info(
            "复刻训练完成 user=%s speaker=%s", request["user_id"], slot["speaker_id"]
        )
        return cloned

    @staticmethod
    def cleanup_audio(path: str) -> None:
        """训练完成后删除录音样本。

        家长声纹属于生物识别信息，没有继续保留的必要——
        训练结果已经在火山那边，本地留着只是风险。
        """
        try:
            if path and os.path.isfile(path):
                os.remove(path)
        except OSError as exc:
            logger.warning("清理录音样本失败 path=%s: %s", path, exc)


class VoiceClonePurchaseMonitor:
    """定期评估复刻队列，并按采购紧急程度去重、升级运营提醒。"""

    ALERT_TYPE = "voice_slot_purchase_needed"
    _STAGE_RANKS = {"threshold": 0, "deadline_12h": 1, "deadline_6h": 2, "deadline_2h": 3}

    def __init__(
        self,
        db,
        clone_queue: VoiceCloneQueue,
        notification_service,
        interval_seconds: int = VOICE_CLONE_MONITOR_INTERVAL_SECONDS,
        enabled: bool = VOICE_CLONE_MONITOR_ENABLED,
    ):
        self.db = db
        self.clone_queue = clone_queue
        self.notification_service = notification_service
        self.interval_seconds = interval_seconds
        self.enabled = enabled
        self._stop = threading.Event()
        self._thread = None

    @staticmethod
    def _notification_stage(decision: BatchDecision) -> str:
        if decision.reason != "deadline":
            return "threshold"
        hours_left = float(decision.hours_to_deadline or 0)
        if hours_left <= 2:
            return "deadline_2h"
        if hours_left <= 6:
            return "deadline_6h"
        return "deadline_12h"

    @staticmethod
    def _message(decision: BatchDecision) -> str:
        plan = decision.plan or {}
        deadline = "未设置"
        if decision.hours_to_deadline is not None:
            deadline = f"约 {max(0, decision.hours_to_deadline):.1f} 小时后"
        return "\n".join([
            f"待处理：{decision.pending_count} 人",
            f"触发原因：{'临近承诺时限' if decision.reason == 'deadline' else '已达到采购阈值'}",
            f"建议采购：{plan.get('quantity', 0)} 个槽位",
            f"预计成本：¥{int(plan.get('total_cents', 0)) / 100:.2f}",
            f"最早承诺截止：{deadline}",
            "请在后台录入采购到的 speaker_id，系统会自动按优先队列训练。",
        ])

    def scan_once(self) -> BatchDecision:
        decision = self.clone_queue.evaluate_batch()
        existing = self.db.get_open_admin_alert(self.ALERT_TYPE)
        if not decision.should_order:
            if existing:
                self.db.resolve_open_admin_alerts(self.ALERT_TYPE)
            return decision

        stage = self._notification_stage(decision)
        details = {**decision.to_dict(), "notification_stage": stage}
        message = self._message(decision)
        severity = "error" if decision.reason == "deadline" else "warning"
        previous_stage = str((existing or {}).get("details", {}).get("notification_stage", ""))
        should_notify = not existing or self._STAGE_RANKS.get(stage, 0) > self._STAGE_RANKS.get(previous_stage, -1)
        if existing:
            alert_id = int(existing["id"])
            self.db.update_admin_alert(alert_id, message=message, severity=severity, details=details)
        else:
            alert_id = self.db.create_admin_alert(
                self.ALERT_TYPE, message, severity=severity, details=details
            )
        if should_notify:
            self.notification_service.voice_slot_purchase_needed(alert_id, message)
        return decision

    def start(self):
        if not self.enabled or (self._thread and self._thread.is_alive()):
            return self._thread
        self._thread = threading.Thread(target=self._run, name="voice-clone-purchase-monitor", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.scan_once()
            except Exception:
                logger.exception("声音复刻采购巡检失败")
            self._stop.wait(self.interval_seconds)
