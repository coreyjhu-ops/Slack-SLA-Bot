from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.append(str(Path(__file__).resolve().parents[1]))

import database
from ai_classifier import classify_customer_message, validate_employee_response_to_case
from sla_engine import SLAEngine
from utils import utc_now


class FakeMessenger:
    def __init__(self) -> None:
        self.case_created_posts = 0
        self.first_response_posts = 0

    def post_case_created(self, case):
        self.case_created_posts += 1
        return f"case-created-{self.case_created_posts}"

    def post_first_response_recorded(self, case, response_time_seconds, breached):
        self.first_response_posts += 1
        return f"first-response-{self.first_response_posts}"

    def post_warning(self, case):
        return "warning"

    def post_breach_thread_notice(self, case):
        return "breach"

    def post_escalation(self, case, manager_user_id):
        return "escalation"


class ProductBehaviorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "sla_bot.db")
        database.init_db(self.db_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_message_and_case_creation_are_idempotent(self) -> None:
        now = utc_now()
        message = {
            "slack_channel_id": "C_CLIENT",
            "slack_message_ts": "1710000000.000100",
            "thread_ts": None,
            "user_id": "U_CUSTOMER",
            "text": "Can someone check the export?",
            "created_at": now.isoformat(),
        }
        case = {
            "case_id": "SLA-IDEMPOTENT",
            "slack_channel_id": "C_CLIENT",
            "slack_channel_name": "client",
            "customer_message_ts": message["slack_message_ts"],
            "thread_ts": message["slack_message_ts"],
            "customer_user_id": "U_CUSTOMER",
            "message_text": message["text"],
            "assigned_owner_user_id": "U_SUPPORT",
            "priority": "medium",
            "needs_response": True,
            "sentiment": "neutral",
            "created_at": now.isoformat(),
            "due_at": (now + timedelta(seconds=40)).isoformat(),
        }

        with database.get_connection(self.db_path) as conn:
            database.insert_message(conn, message)
            database.insert_message(conn, message)
            first_case_id = database.create_case(conn, case)
            second_case_id = database.create_case(conn, {**case, "case_id": "SLA-DUPLICATE"})

            message_count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            case_count = conn.execute("SELECT COUNT(*) FROM sla_cases").fetchone()[0]

        self.assertEqual(message_count, 1)
        self.assertEqual(case_count, 1)
        self.assertEqual(first_case_id, second_case_id)

    def test_breached_case_can_be_recovered_by_late_response(self) -> None:
        now = utc_now()
        created_at = now - timedelta(seconds=60)
        due_at = now - timedelta(seconds=20)
        messenger = FakeMessenger()
        engine = SLAEngine({}, messenger)

        case = {
            "case_id": "SLA-LATE",
            "slack_channel_id": "C_CLIENT",
            "slack_channel_name": "client",
            "customer_message_ts": str(created_at.timestamp()),
            "thread_ts": str(created_at.timestamp()),
            "customer_user_id": "U_CUSTOMER",
            "message_text": "The dashboard export failed again. Can you check it?",
            "assigned_owner_user_id": "U_SUPPORT",
            "priority": "medium",
            "needs_response": True,
            "sentiment": "negative",
            "created_at": created_at.isoformat(),
            "due_at": due_at.isoformat(),
        }

        with database.get_connection(self.db_path) as conn:
            database.create_case(conn, case)
            database.mark_breached(conn, case["case_id"])
            stored = conn.execute("SELECT * FROM sla_cases WHERE case_id = ?", (case["case_id"],)).fetchone()

            was_recorded = engine.record_first_response(
                conn,
                stored,
                str(now.timestamp()),
                response_source="thread_reply",
                response_match_reason="Support is investigating the export failure.",
                response_match_confidence=0.8,
            )
            updated = conn.execute("SELECT * FROM sla_cases WHERE case_id = ?", (case["case_id"],)).fetchone()

        self.assertTrue(was_recorded)
        self.assertEqual(updated["status"], "recovered")
        self.assertEqual(updated["breached"], 1)
        self.assertIsNotNone(updated["first_response_at"])
        self.assertEqual(messenger.first_response_posts, 1)

    @patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False)
    def test_thread_response_validation_rejects_empty_acknowledgements(self) -> None:
        case = {"message_text": "The export failed again. Can you check this?"}

        weak = validate_employee_response_to_case("ok", case)
        strong = validate_employee_response_to_case("I'm checking the export issue now.", case)

        self.assertFalse(weak["is_response"])
        self.assertTrue(strong["is_response"])
        self.assertEqual(strong["classifier_source"], "rule_based")

    def test_gemini_string_false_is_not_treated_as_true(self) -> None:
        with patch(
            "ai_classifier._gemini_json_with_retry",
            return_value={
                "needs_response": "false",
                "sentiment": "neutral",
                "priority": "low",
                "reason": "Customer says no help is needed.",
            },
        ):
            result = classify_customer_message("No help needed.")

        self.assertFalse(result["needs_response"])


if __name__ == "__main__":
    unittest.main()
