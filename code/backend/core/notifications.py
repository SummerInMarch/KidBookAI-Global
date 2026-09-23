import logging
from typing import Any, Dict, Optional

import requests

from config import (
    ADMIN_ALERT_WEBHOOK_URL,
    MOCK_WECOM,
    PUBLIC_BASE_URL,
    WECOM_FAILURE_WEBHOOK_URL,
    WECOM_FEEDBACK_WEBHOOK_URL,
    WECOM_OPERATIONS_WEBHOOK_URL,
    WECOM_ORDER_WEBHOOK_URL,
    WECOM_SERVICE_HEALTH_WEBHOOK_URL,
)
from .time_utils import utc_now


logger = logging.getLogger(__name__)


def _send_robot_text(webhook_url: str, content: str, error_message: str) -> bool:
    """发送企业微信机器人文本；通知故障不得影响主业务。"""
    if not webhook_url:
        return False
    if MOCK_WECOM:
        # Local suites must never contact a configured production robot.
        logger.info("Mock notification delivered kind=%s", error_message[:48])
        return True

    # 企业微信机器人文本最大 2048 字节，避免长反馈导致整条通知被拒绝。
    safe_content = (content or "").encode("utf-8")[:1900].decode("utf-8", "ignore")
    try:
        response = requests.post(
            webhook_url,
            json={"msgtype": "text", "text": {"content": safe_content}},
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json() if response.content else {}
        if payload.get("errcode") != 0:
            raise RuntimeError(payload)
        return True
    except Exception:
        logger.exception(error_message)
        return False


class FulfillmentNotificationService:
    def __init__(self, db):
        self.db = db

    def physical_order_ready(self, order_id: int, task_id: str, print_download_url: str) -> bool:
        order = self.db.get_order(order_id)
        if not order or order.get("edition") != "physical":
            return False

        metadata = dict(order.get("metadata") or {})
        if metadata.get("fulfillment_ready_notified_at"):
            return False

        draft = order.get("draft") or {}
        address = metadata.get("shipping_address") or draft.get("shipping_address") or {}
        content = "\n".join(
            [
                "【待发货订单】",
                f"订单号：{order.get('order_no', '')}",
                f"后台ID：{order.get('id', '')}",
                f"套餐：{order.get('page_count', '')}页实物版",
                f"金额：{int(order.get('amount_cents') or 0) / 100:.2f}元",
                f"绘本标题：{draft.get('book_title') or ''}",
                f"孩子姓名：{draft.get('child_name') or ''}",
                f"收件人：{address.get('recipient_name') or ''}",
                f"手机号：{address.get('phone') or ''}",
                f"地址：{self._format_address(address)}",
                f"印厂版PDF（210×210mm，含3mm出血）：{print_download_url}",
                f"任务：{task_id}",
            ]
        )
        if not self._send_text(content):
            return False

        metadata["fulfillment_ready_notified_at"] = utc_now().isoformat()
        self.db.update_order(order_id, metadata=metadata)
        return True

    def order_created(self, order_id: int) -> bool:
        """订单创建提醒，网页/小程序共用同一个企业微信订单机器人。"""
        order = self.db.get_order(order_id)
        if not order:
            return False
        metadata = dict(order.get("metadata") or {})
        if metadata.get("order_created_notified_at"):
            return False
        draft = order.get("draft") or {}
        content = "\n".join(
            [
                "【新绘本订单】",
                f"订单号：{order.get('order_no', '')}",
                f"后台ID：{order.get('id', '')}",
                f"来源：{metadata.get('source', '')}",
                f"套餐：{order.get('page_count', '')}页{'实物版' if order.get('edition') == 'physical' else '电子版'}",
                f"金额：{int(order.get('amount_cents') or 0) / 100:.2f}元",
                f"孩子姓名：{draft.get('child_name') or ''}",
            ]
        )
        if not self._send_text(content):
            return False
        metadata["order_created_notified_at"] = utc_now().isoformat()
        self.db.update_order(order_id, metadata=metadata)
        return True

    def tracking_updated(self, order_id: int, tracking_company: str, tracking_number: str) -> bool:
        order = self.db.get_order(order_id)
        if not order or order.get("edition") != "physical":
            return False

        draft = order.get("draft") or {}
        content = "\n".join(
            [
                "【物流已录入】",
                f"订单号：{order.get('order_no', '')}",
                f"后台ID：{order.get('id', '')}",
                f"绘本标题：{draft.get('book_title') or ''}",
                f"快递公司：{tracking_company}",
                f"快递单号：{tracking_number}",
                f"后台：{PUBLIC_BASE_URL}/internal/admin",
            ]
        )
        return self._send_text(content)

    @staticmethod
    def _format_address(address: Dict[str, Any]) -> str:
        if not address:
            return ""
        parts = [
            address.get("province", ""),
            address.get("city", ""),
            address.get("district", ""),
            address.get("detail", ""),
        ]
        return "".join(str(part or "").strip() for part in parts)

    @staticmethod
    def _send_text(content: str) -> bool:
        if not WECOM_ORDER_WEBHOOK_URL:
            logger.info("WECOM_ORDER_WEBHOOK_URL is empty; skip fulfillment notification")
            return False
        return _send_robot_text(
            WECOM_ORDER_WEBHOOK_URL,
            content,
            "企业微信发货通知发送失败",
        )


class AdminNotificationService:
    def __init__(self, db):
        self.db = db

    def generation_failed(
        self,
        task_id: str,
        order_id: Optional[int],
        user_id: Optional[int],
        message: str,
        details: Optional[Dict[str, Any]] = None,
    ) -> int:
        existing = None
        lookup = getattr(self.db, "get_open_admin_alert_for_task", None)
        if lookup:
            candidate = lookup("generation_failed", task_id, order_id)
            existing = candidate if isinstance(candidate, dict) else None
        if existing:
            alert_id = int(existing["id"])
            self.db.update_admin_alert(
                alert_id,
                message=message,
                severity="error",
                details=details or {},
            )
            created = False
        else:
            alert_id = self.db.create_admin_alert(
                alert_type="generation_failed",
                message=message,
                order_id=order_id,
                task_id=task_id,
                user_id=user_id,
                details=details,
            )
            created = True
        logger.error(
            "generation_failed alert_id=%s task_id=%s order_id=%s user_id=%s message=%s",
            alert_id,
            task_id,
            order_id,
            user_id,
            message,
        )
        if created:
            self._send_group_webhook(alert_id, task_id, order_id, user_id, message)
        return alert_id

    def order_failed(
        self,
        order_id: Optional[int],
        user_id: Optional[int],
        message: str,
        details: Optional[Dict[str, Any]] = None,
    ) -> int:
        """记录支付等订单处理异常，并发送到独立的失败通知机器人。"""
        alert_id = self.db.create_admin_alert(
            alert_type="order_failed",
            message=message,
            order_id=order_id,
            user_id=user_id,
            details=details,
        )
        content = (
            f"【订单处理失败】\n告警ID：{alert_id}\n订单：{order_id or '-'}\n"
            f"用户：{user_id or '-'}\n原因：{message}"
        )
        self._send_failure_webhook(content)
        return alert_id

    def operational_health_changed(self, report) -> int:
        """记录并推送后台依赖的结构化异常说明或恢复状态。"""
        status = getattr(report, "status", "unknown")
        details = report.as_dict() if hasattr(report, "as_dict") else {}
        alert_id = self.db.create_admin_alert(
            alert_type="service_health_changed",
            message=f"服务健康状态变更为 {status}",
            severity="error" if status != "ok" else "info",
            details=details,
        )
        self._send_service_health_webhook(
            self._format_service_health_message(alert_id, status, details)
        )
        return alert_id

    @staticmethod
    def _format_service_health_message(alert_id: int, status: str, details: Dict[str, Any]) -> str:
        services = details.get("services", {}) if isinstance(details, dict) else {}
        if status == "ok":
            return "\n".join([
                "【后台服务已恢复】",
                f"告警ID：{alert_id}",
                "数据库与队列依赖巡检已恢复正常。",
                "无需处理；请确认此前未完成的订单或任务已自动恢复。",
            ])

        guidance = {
            "database": "检查数据库实例、连接串、网络连通性和连接数。",
            "redis": "检查 Redis 服务、网络连通性、密码及容器状态。",
            "queue": "检查本地任务队列线程与 Worker 进程是否仍在运行。",
            "privacy_cleanup": "检查隐私清理任务和数据目录访问权限。",
        }
        names = {"database": "数据库", "redis": "Redis 队列", "queue": "任务队列", "privacy_cleanup": "隐私清理"}
        problems = []
        for key, item in services.items():
            if not isinstance(item, dict) or item.get("status") == "ok":
                continue
            error_type = str(item.get("error") or "状态异常")[:80]
            problems.append(f"- {names.get(key, key)}：{error_type}\n  建议：{guidance.get(key, '检查该服务的运行状态、网络和最近部署变更。')}")
        if not problems:
            problems.append("- 巡检状态异常，但未返回可识别的依赖项；请查看服务端健康检查日志。")
        return "\n".join([
            "【后台服务异常】",
            f"告警ID：{alert_id}",
            "检测到以下依赖不可用：",
            *problems,
            "影响：新订单或后台任务可能延迟，请优先处理后观察下一次巡检。",
        ])

    @staticmethod
    def voice_slot_purchase_needed(alert_id: int, message: str) -> bool:
        """向运营采购群发送声音复刻槽位提醒。"""
        content = f"【声音复刻槽位采购】\n告警ID：{alert_id}\n{message}"
        return _send_robot_text(
            WECOM_OPERATIONS_WEBHOOK_URL,
            content,
            "声音复刻槽位采购机器人通知失败，告警已保存在数据库",
        )

    def _send_group_webhook(
        self,
        alert_id: int,
        task_id: str,
        order_id: Optional[int],
        user_id: Optional[int],
        message: str,
    ) -> None:
        content = (
            f"【绘本生成失败】\n告警ID：{alert_id}\n任务：{task_id}\n"
            f"订单：{order_id or '-'}\n用户：{user_id or '-'}\n原因：{message}"
        )
        self._send_failure_webhook(content)

    @staticmethod
    def _send_failure_webhook(content: str) -> bool:
        # 兼容旧部署：未填写新变量时继续使用历史告警机器人。
        webhook_url = WECOM_FAILURE_WEBHOOK_URL or ADMIN_ALERT_WEBHOOK_URL
        return _send_robot_text(
            webhook_url,
            content,
            "订单失败机器人通知发送失败，告警已保存在数据库",
        )

    @staticmethod
    def _send_service_health_webhook(content: str) -> bool:
        return _send_robot_text(
            WECOM_SERVICE_HEALTH_WEBHOOK_URL,
            content,
            "后台服务健康机器人通知失败，告警已保存在数据库",
        )


class FeedbackNotificationService:
    def customer_feedback(
        self,
        feedback_id: int,
        user_id: Optional[int],
        user_account: str,
        content: str,
        contact: str,
        source: str,
    ) -> bool:
        account_label = user_account.strip() if user_account else "-"
        message = "\n".join(
            [
                "【用户意见反馈】",
                f"反馈ID：{feedback_id}",
                f"来源：{source}",
                f"用户账号：{account_label}（ID：{user_id or '-'}）",
                f"联系方式：{contact or '-'}",
                f"内容：{content}",
            ]
        )
        return _send_robot_text(
            WECOM_FEEDBACK_WEBHOOK_URL,
            message,
            "用户反馈机器人通知发送失败，反馈已保存在数据库",
        )
