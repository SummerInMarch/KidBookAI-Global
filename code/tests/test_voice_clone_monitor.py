import unittest
from unittest.mock import Mock

from backend.explain.clone_queue import BatchDecision, VoiceClonePurchaseMonitor


class _FakeDb:
    def __init__(self):
        self.alert = None
        self.resolved = 0

    def get_open_admin_alert(self, _alert_type):
        return self.alert

    def create_admin_alert(self, _alert_type, message, severity, details):
        self.alert = {"id": 1, "message": message, "severity": severity, "details": details}
        return 1

    def update_admin_alert(self, alert_id, *, message, severity, details):
        self.alert.update({"id": alert_id, "message": message, "severity": severity, "details": details})

    def resolve_open_admin_alerts(self, _alert_type):
        self.resolved += 1
        self.alert = None
        return 1


class _FakeQueue:
    def __init__(self, decision):
        self.decision = decision

    def evaluate_batch(self):
        return self.decision


def _decision(reason="tier_reached", hours=None):
    return BatchDecision(
        should_order=reason != "none",
        reason=reason,
        pending_count=51,
        plan={"quantity": 100, "total_cents": 1380000},
        hint=None,
        hours_to_deadline=hours,
    )


class VoiceClonePurchaseMonitorTest(unittest.TestCase):
    def test_notifies_once_then_escalates_only_when_deadline_tightens(self):
        db = _FakeDb()
        queue = _FakeQueue(_decision())
        notifier = Mock()
        monitor = VoiceClonePurchaseMonitor(db, queue, notifier, enabled=False)

        monitor.scan_once()
        monitor.scan_once()
        self.assertEqual(notifier.voice_slot_purchase_needed.call_count, 1)

        queue.decision = _decision("deadline", hours=5)
        monitor.scan_once()
        self.assertEqual(notifier.voice_slot_purchase_needed.call_count, 2)
        self.assertEqual(db.alert["details"]["notification_stage"], "deadline_6h")

    def test_resolves_open_alert_when_purchase_is_no_longer_needed(self):
        db = _FakeDb()
        queue = _FakeQueue(_decision())
        monitor = VoiceClonePurchaseMonitor(db, queue, Mock(), enabled=False)
        monitor.scan_once()

        queue.decision = _decision("none")
        monitor.scan_once()
        self.assertEqual(db.resolved, 1)


if __name__ == "__main__":
    unittest.main()
