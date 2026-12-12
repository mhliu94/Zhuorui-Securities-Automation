"""Offline integration of holdings refreshes, broker orders and durable Kafka snapshots."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from zhuorui.api.errors import ApiError, SessionExpired
from zhuorui.api.listener import ClientProvider
from zhuorui.api.listener_config import load_listener_settings
from zhuorui.api.publishing import HoldingsPublisher, ListenerState
from zhuorui.api.signing import canonical


NOW = datetime(2026, 9, 29, 20, tzinfo=timezone.utc)


def order(reference="broker-order", *, status="2", created=None, filled=0):
    return {"orderTxnReference": reference, "orderNo": "display-order", "ts": "US", "code": "DEMO",
            "entrustTime": int((created or NOW - timedelta(hours=4)).timestamp() * 1000),
            "entrustStatus": status, "entrustProp": "LO", "entrustBs": "1",
            "entrustAmount": 10, "businessAmount": filled, "entrustPrice": 12.25,
            "costPrice": 11.50}


class OrderPublishingTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.config = {"account_id": "synthetic-account", "account_num_id": 7, "server_id": "test",
                       "kafka": {"bootstrap_servers": "unused.invalid:9092"},
                       "api": {"journal_file": str(self.root / "commands.sqlite3")}}
        self.settings = load_listener_settings(self.root / "config.json", self.config)
        self.state = ListenerState(self.root / "state.json", last_error=None)
        self.current, self.history = [order()], []
        self.client = Mock()
        self.client.query.side_effect = lambda name: {"code": "000000", "data": self.current if name == "orders" else {}}
        self.client.query_orders_for_date.side_effect = lambda day: {"code": "000000", "data": self.history}
        def detail(reference, entrust_time):
            row = next(row for row in self.current + self.history
                       if row["orderTxnReference"] == reference and row["entrustTime"] == entrust_time)
            return {"code": "000000", "data": {**row, "bargainList": [
                {"businessAmount": row["businessAmount"], "businessPrice": "12.125"}]}}
        self.client.query_order_detail.side_effect = detail
        self.producer = Mock()
        self.publisher = self.make_publisher()
        self.addCleanup(self.publisher.close)
        self.enterContext(patch("zhuorui.api.snapshot.account_snapshot",
                                return_value={"account_id": "synthetic-account", "account_num_id": 7, "cash": 1, "ts": "2026-11-11T00:00:00Z", "trading_enabled": True, "positions": []}))
        self.enterContext(patch("builtins.print"))

    def make_publisher(self, provider=None):
        return HoldingsPublisher(self.config, self.settings, self.producer,
                                 provider or (lambda: self.client), self.state, wall=lambda: NOW.timestamp())

    def events(self):
        return [call for call in self.producer.send.call_args_list if call.args[0] == "order-status"]

    def test_published_reference_traces_to_submission_not_its_cancellation(self):
        from zhuorui.api.journal import CommandJournal
        from zhuorui.api.session import binding
        journal = CommandJournal(self.settings.journal_file, binding(self.config))
        row = self.current[0]
        side = {"1":"buy","2":"sell"}[row["entrustBs"]]
        journal.claim("origin", {"order_type":"limit","symbol":row["code"],"side":side})
        journal.update("origin","submitted",reference=row["orderTxnReference"])
        journal.claim("cancel-it", {"order_reference":row["orderTxnReference"],"cancel_all":False})
        journal.update("cancel-it","finished",reference=row["orderTxnReference"])
        journal.close()
        self.publisher.publish("periodic")
        match = next(call.args[1] for call in self.events() if call.args[1]["order_id"]==row["orderTxnReference"])
        self.assertEqual(match["command_id"],"origin")
        self.client.reset_mock()
        self.publisher.accept_replay({"type":"REPLAY_ORDER_STATUS", "account_id":"synthetic-account",
            "target_command_id":"origin","ts":datetime.now(timezone.utc).isoformat()})
        self.publisher._replay.close()
        self.assertEqual(len(self.events()), 2)
        self.assertEqual(self.events()[1], self.events()[0])
        self.client.query.assert_not_called()

    def test_confirmed_terminal_price_survives_broker_detail_outage(self):
        self.current = [order(status="8", filled=10)]
        self.publisher.publish_orders("order_poll")
        self.client.query_order_detail.side_effect = ApiError("unavailable")
        self.publisher.publish_orders("order_poll")
        self.assertEqual(self.client.query_order_detail.call_count, 1)
        self.assertEqual(len(self.events()), 2)
        self.assertEqual(self.events()[-1].args[1], self.events()[0].args[1])

    def test_live_write_is_distinct_from_an_interrupted_or_ambiguous_write(self):
        from zhuorui.api.journal import CommandJournal
        from zhuorui.api.session import binding
        from types import SimpleNamespace
        journal = CommandJournal(self.settings.journal_file, binding(self.config))
        self.addCleanup(journal.close)
        self.publisher.settings = SimpleNamespace(journal_file=journal.path, live_orders_enabled=True)
        journal.claim("ioc", {"order_type":"fok"})
        journal.update("ioc", "dispatching")
        self.assertFalse(self.publisher._effective_enabled())
        with self.publisher.active_write("ioc", "command"):
            self.assertTrue(self.publisher._effective_enabled())
        self.assertFalse(self.publisher._effective_enabled())
        journal.update("ioc", "submitted", reference="ticket", cancel_state="dispatching")
        with self.publisher.active_write("other", "cancel"):
            self.assertFalse(self.publisher._effective_enabled())
        with self.publisher.active_write("ioc", "cancel"):
            self.assertTrue(self.publisher._effective_enabled())
            journal.update("ioc", "submitted", cancel_state="unknown")
            self.assertFalse(self.publisher._effective_enabled())
        self.assertFalse(self.publisher._effective_enabled())

    def test_ambiguous_cancel_keeps_account_held_until_matching_terminal(self):
        from zhuorui.api.journal import CommandJournal
        from zhuorui.api.session import binding
        journal = CommandJournal(self.settings.journal_file, binding(self.config))
        self.addCleanup(journal.close)
        payload = {"order_type":"fok", "symbol":"DEMO", "side":"buy", "quantity":10, "limit_price":"12.241"}
        journal.claim("ioc", payload)
        journal.update("ioc", "submitted", reference="broker-order", cancel_state="unknown")
        self.publisher.publish("periodic")
        self.assertEqual([r["id"] for r in journal.unresolved()], ["ioc"])
        self.current[0].update(entrustStatus="6", entrustAmount=9)
        self.publisher.publish("periodic")
        self.assertEqual([r["id"] for r in journal.unresolved()], ["ioc"])
        self.current[0].update(entrustAmount=10)
        self.current[0].update(entrustProp="MO")
        self.publisher.publish("periodic")
        self.assertEqual([r["id"] for r in journal.unresolved()], ["ioc"])
        self.current[0].update(entrustProp="LO")
        self.publisher.publish("periodic")
        self.assertEqual(journal.unresolved(), [])
        self.assertEqual(journal.get("ioc")["cancel_state"], "reconciled")

    def test_no_ticket_refusals_survive_outage_and_do_not_depend_on_broker_reads(self):
        from zhuorui.api.journal import CommandJournal
        from zhuorui.api.session import binding
        journal = CommandJournal(self.settings.journal_file, binding(self.config))
        payload = {"order_type":"limit","symbol":"DEMO","side":"buy","quantity":10,"limit_price":1.98}
        for state in ("rejected","disabled","blocked","unknown","dispatching"):
            journal.claim(state, payload)
            journal.update(state,state,message="reason")
        journal.claim("with-ticket",payload)
        journal.update("with-ticket","rejected",reference="broker-ticket")
        journal.claim("cancel",{"order_reference":"existing"})
        journal.update("cancel","rejected")
        journal.close()
        self.client.query.side_effect = ApiError("broker offline")
        self.producer.send.return_value.get.side_effect = TimeoutError("Kafka offline")
        self.publisher.publish_orders("test")
        first = self.events()[0].args[1]
        self.publisher.close()
        self.publisher = self.make_publisher()
        self.producer.reset_mock()
        self.producer.send.return_value.get.side_effect = None
        self.publisher.publish_orders("test")
        replies = [call.args[1] for call in self.events()]
        self.assertEqual({r["command_id"] for r in replies}, {"disabled","rejected","blocked"})
        self.assertIn(first,replies)
        self.assertTrue(all(r["status"]=="REJECTED" and r["filled_quantity"]==0 for r in replies))
        self.publisher.publish_orders("test")
        self.assertEqual(len(self.events()),3)
        self.publisher.accept_replay({"type":"REPLAY_ORDER_STATUS", "account_id":"synthetic-account",
            "target_command_id":first["command_id"], "ts":datetime.now(timezone.utc).isoformat()})
        self.publisher._replay.close()
        self.assertEqual(len(self.events()),4)
        self.assertEqual(self.events()[-1].args[1], first)
        self.publisher.close()

    def test_every_refresh_queries_and_publishes_full_order_state(self):
        for reason in ("periodic", "order_submission", "order_cancellation", "login_recovery"):
            self.publisher.publish(reason)
        self.assertEqual([call.args[0] for call in self.client.query.call_args_list],
                         ["account", "cash", "holdings", "orders"] * 4)
        self.assertEqual(self.client.query_orders_for_date.call_count, 1)
        self.client.query_orders_for_date.assert_called_with(NOW.date())
        self.assertEqual(len(self.events()), 4)
        event = self.events()[0].args[1]
        self.assertEqual(event["schema_version"], 1)
        self.assertEqual(event["status"], "NEW")
        self.assertEqual(event["account_num_id"], 7)
        self.assertIsNone(event["average_fill_price"])
        self.assertEqual(self.events()[0].kwargs["key"], b'["synthetic-account","broker-order"]')
        self.assertTrue(all(canonical(call.args[1]) == canonical(event) for call in self.events()))
        self.assertEqual(self.publisher.published, 4)
        self.assertEqual(self.publisher.orders_published, 4)
        self.assertEqual(self.state.values["last_orders_count"], 1)

    def test_follow_missing_inflight_reference_and_query_only_new_history_window(self):
        self.publisher.publish("periodic")
        original = self.current.pop()
        self.history = [dict(original, entrustStatus="8", businessAmount=10)]
        self.client.query_orders_in_window.return_value = {"code": "000000", "data": []}
        self.publisher.wall = lambda: NOW.timestamp()+2
        self.publisher.publish("periodic")
        self.client.query_orders_for_date.assert_called_once()
        self.client.query_orders_in_window.assert_called_once_with(int(NOW.timestamp()*1000), int(NOW.timestamp()*1000)+2000)
        self.client.query_order_detail.assert_called_once_with(original["orderTxnReference"], original["entrustTime"])
        self.assertEqual(self.events()[-1].args[1]["status"], "FILLED")
        self.publisher.wall = lambda: NOW.timestamp()+3
        self.publisher.publish("periodic")
        self.assertEqual(self.client.query_order_detail.call_count, 1)

    def test_empty_success_has_no_order_message_or_sequence_file(self):
        self.client.query.side_effect = lambda name: {"code": "000000"}
        self.client.query_orders_for_date.side_effect = None
        self.client.query_orders_for_date.return_value = {"code": "000000", "data": None}
        self.publisher.publish("periodic")
        self.assertEqual(self.events(), [])
        self.assertEqual(self.publisher.published, 1)
        self.assertEqual(self.state.values["last_orders_count"], 0)
        self.assertIsNone(self.state.values["last_error"])
        self.assertFalse(self.settings.order_snapshot_journal_file.exists())
        self.assertNotIn("last_orders_publish", self.state.values)

    def test_broker_rejected_order_still_publishes_a_broker_snapshot(self):
        self.current = []
        self.history = [order("broker-rejected-order", status="9")]
        self.publisher.publish("order_submission")
        self.assertEqual(len(self.events()), 1)
        event = self.events()[0].args[1]
        self.assertEqual(event["schema_version"], 1)
        self.assertEqual(event["status"], "REJECTED")
        self.assertEqual(event["order_id"], "broker-rejected-order")
        self.assertNotIn("command_id", event)
        self.assertEqual(self.events()[0].kwargs["key"], b'["synthetic-account","broker-rejected-order"]')

    def test_history_includes_completed_orders_and_excludes_other_eastern_dates(self):
        self.current = []
        self.history = [order(status="8", filled=10), order("old", created=NOW - timedelta(days=1)),
                        order("future", created=NOW + timedelta(days=1))]
        self.publisher.publish("periodic")
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.events()[0].args[1]["status"], "FILLED")
        self.assertEqual(self.events()[0].args[1]["average_fill_price"], 12.125)
        self.client.query_order_detail.assert_called_once_with("broker-order", self.history[0]["entrustTime"])

    def test_list_without_execution_prices_uses_detail_for_limit_and_market_orders(self):
        for kind in ("LO", "MO"):
            with self.subTest(kind=kind):
                self.current = [order(kind, status="8", filled=10)]
                self.current[0]["entrustProp"] = kind
                self.publisher.publish("periodic")
                event = self.events()[-1].args[1]
                self.assertEqual(event["average_fill_price"], 12.125)
                self.assertEqual(event["filled_quantity"], 10)
                self.assertEqual(event["order_type"], "LIMIT" if kind == "LO" else "MARKET")
                self.assertEqual(event["sequence"], 1)

    def test_unfilled_or_complete_list_does_not_query_detail(self):
        self.publisher.publish("periodic")
        self.current = [order(status="8", filled=10)]
        self.current[0]["bargainList"] = [{"businessAmount": 10, "businessPrice": 12}]
        self.publisher.publish("periodic")
        self.client.query_order_detail.assert_not_called()
        self.assertEqual(self.events()[-1].args[1]["average_fill_price"], 12)

    def test_detail_failure_preserves_known_fill_and_retries_without_blocking_holdings(self):
        # A partial execution can change. It must still request fresh prices
        # even when an earlier poll already supplied an average.
        self.current = [order(status="7", filled=4)]
        self.publisher.publish("periodic")
        original = deepcopy(self.events()[-1].args[1])
        self.client.query_order_detail.side_effect = ApiError("Order detail unavailable")
        self.publisher.publish("periodic")
        self.assertEqual(self.publisher.published, 2)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.state.values["last_orders_error"], "Order detail unavailable")
        self.client.query_order_detail.side_effect = None
        self.client.query_order_detail.return_value = {"code": "000000", "data": self.current[0]}
        self.publisher.publish("periodic")
        self.assertEqual(len(self.events()), 1)
        self.assertIn("complete execution prices", self.state.values["last_orders_error"])
        self.client.query_order_detail.return_value["data"] = {
            **self.current[0], "bargainList": [{"businessAmount": 4, "businessPrice": "12.125"}]}
        self.publisher.publish("periodic")
        self.assertEqual(canonical(self.events()[-1].args[1]), canonical(original))
        self.assertIsNone(self.state.values["last_orders_error"])
        self.assertEqual(self.publisher.published, 4)

    def test_backfill_increments_existing_null_price_sequence(self):
        from zhuorui.api.order_publication import OrderPublicationJournal
        from zhuorui.api.order_snapshot import order_snapshots
        from zhuorui.api.session import binding
        self.current = [order(status="8", filled=10)]
        journal = OrderPublicationJournal(self.settings.order_snapshot_journal_file, binding(self.config))
        try:
            initial = journal.prepare(order_snapshots(
                self.config, {"code": "000000", "data": self.current}, now=NOW)[0])
            self.assertIsNone(initial["average_fill_price"])
            self.assertEqual(initial["sequence"], 1)
            journal.ack(initial)
        finally:
            journal.close()
        self.publisher.publish("periodic")
        event = self.events()[-1].args[1]
        self.assertEqual(event["sequence"], 2)
        self.assertEqual(event["average_fill_price"], 12.125)
        self.assertEqual(self.events()[-1].kwargs["key"], b'["synthetic-account","broker-order"]')

    def test_current_state_wins_history_overlap_and_duplicates_fail(self):
        calls = Mock()
        calls.attach_mock(self.client.query_orders_for_date, "history")
        calls.attach_mock(self.client.query, "query")
        self.history = [order(status="9")]
        self.publisher.publish("periodic")
        self.assertEqual([call[0] for call in calls.mock_calls],
                         ["query", "query", "query", "history", "query"])
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.events()[0].args[1]["status"], "NEW")
        self.current.append(deepcopy(self.current[0]))
        self.publisher.publish("periodic")
        self.assertEqual(len(self.events()), 1)
        self.assertIn("duplicate", self.state.values["last_orders_error"])
        self.assertEqual(self.publisher.published, 2)

    def test_failed_order_ack_retries_identical_sequence_after_restart(self):
        good, failed = Mock(), Mock()
        failed.get.side_effect = TimeoutError("private-kafka-value")
        self.producer.send.side_effect = lambda topic, *args, **kwargs: failed if topic == "order-status" else good
        self.publisher.publish("periodic")
        original = deepcopy(self.events()[0].args[1])
        self.assertEqual(self.publisher.published, 1)
        self.assertEqual(self.publisher.orders_published, 0)
        self.assertIsNone(self.state.values.get("last_holdings_error"))
        self.assertNotIn("private", self.state.values["last_orders_error"])
        self.publisher.close()
        self.producer.send.side_effect = None
        replacement = self.make_publisher()
        self.addCleanup(replacement.close)
        replacement.publish("periodic")
        self.assertEqual(canonical(self.events()[-1].args[1]), canonical(original))
        self.assertIsNone(self.state.values["last_orders_error"])
        self.assertIsNone(self.state.values["last_error"])

    def test_order_failure_does_not_prevent_holdings_and_next_refresh_recovers(self):
        self.client.query_orders_for_date.side_effect = ApiError("History unavailable")
        self.publisher.publish("periodic")
        self.assertEqual(self.publisher.published, 1)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.state.values["last_orders_error"], "History unavailable")
        self.client.query_orders_for_date.side_effect = lambda day: {"code": "000000", "data": []}
        self.publisher.publish("periodic")
        self.assertEqual(self.publisher.published, 2)
        self.assertEqual(len(self.events()), 1)
        self.assertIsNone(self.state.values["last_orders_error"])

    def test_failed_holdings_ack_still_queries_and_publishes_orders(self):
        good, failed = Mock(), Mock()
        failed.get.side_effect = TimeoutError()
        self.producer.send.side_effect = lambda topic, *args, **kwargs: failed if topic == "account-details" else good
        self.publisher.publish("periodic")
        self.assertEqual(self.publisher.published, 0)
        self.assertEqual(len(self.events()), 1)
        self.assertIsNotNone(self.state.values["last_holdings_error"])
        self.assertEqual(self.state.values["last_error"], self.state.values["last_holdings_error"])

    def test_failed_holdings_read_still_queries_orders_but_earlier_failures_do_not(self):
        def response(name):
            if name == "holdings":
                raise ApiError("Holdings unavailable")
            return {"code": "000000", "data": self.current if name == "orders" else {}}
        self.client.query.side_effect = response
        self.publisher.publish("periodic")
        self.assertEqual(self.publisher.published, 0)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.state.values["last_holdings_error"], "Holdings unavailable")
        self.client.query.side_effect = ApiError("Account unavailable")
        self.client.query_orders_for_date.reset_mock()
        self.publisher.publish("periodic")
        self.client.query_orders_for_date.assert_not_called()
        self.assertEqual(len(self.events()), 1)

    def test_whole_failed_batch_retries_after_restart_and_midnight(self):
        self.current = [order("first"), order("second")]
        failed = Mock()
        failed.get.side_effect = TimeoutError()
        self.producer.send.side_effect = lambda topic, *a, **kw: failed if topic == "order-status" else Mock()
        self.publisher.publish("periodic")
        self.assertEqual(len(self.publisher.order_journal.pending()), 2)
        first_attempt = deepcopy(self.events()[0].args[1])
        self.publisher.close()
        self.current, self.history = [], []
        self.producer.send.side_effect = None
        replacement = self.make_publisher()
        replacement.wall = lambda: (NOW + timedelta(days=1)).timestamp()
        self.addCleanup(replacement.close)
        replacement.publish("periodic")
        self.assertEqual(len(self.events()), 3)
        retried = {call.args[1]["order_id"]: call.args[1] for call in self.events()[1:]}
        self.assertEqual(set(retried), {"first", "second"})
        self.assertEqual(canonical(retried["first"]), canonical(first_attempt))
        self.assertEqual(replacement.order_journal.pending(), [])
        self.assertEqual(self.state.values["last_orders_count"], 0)

    def test_first_poll_after_midnight_recovers_only_acknowledged_prior_ticket(self):
        from zhuorui.api.journal import CommandJournal
        from zhuorui.api.market_data import NEW_YORK
        from zhuorui.api.session import binding
        before = datetime.fromisoformat("2026-12-09T04:59:59+00:00")
        after = before + timedelta(seconds=3)
        original = order("overnight", created=before, status="6")
        unrelated = order("another-ticket", created=before, status="6")
        today = order("today", created=after)
        self.current = [today]
        with patch("zhuorui.api.journal.time.time", return_value=before.timestamp()):
            journal = CommandJournal(self.settings.journal_file, binding(self.config))
            try:
                journal.claim("child", {"order_type":"limit", "symbol":"DEMO", "side":"buy", "quantity":10,
                                        "limit_price":12.25})
                journal.update("child", "submitted", reference="overnight")
            finally:
                journal.close()
        prior_day = before.astimezone(NEW_YORK).date()
        self.client.query_orders_for_date.side_effect = lambda day: {
            "code":"000000", "data":[unrelated, original] if day == prior_day else []}
        self.publisher.wall = lambda: after.timestamp()
        self.publisher.publish_orders("startup")
        reports = {event.args[1]["order_id"]:event.args[1] for event in self.events()}
        self.assertEqual(set(reports), {"overnight", "today"})
        final = reports["overnight"]
        self.assertEqual((final["command_id"], final["created_at"], final["status"], final["filled_quantity"]),
                         ("child", before.isoformat(), "CANCELED", 0))
        self.assertEqual(final["updated_at"], after.isoformat())
        self.publisher.close()
        self.producer.send.reset_mock()
        self.client.query_orders_for_date.reset_mock()
        restarted = self.make_publisher()
        self.addCleanup(restarted.close)
        restarted.wall = lambda: (after + timedelta(seconds=10)).timestamp()
        restarted.publish_orders("startup")
        self.assertEqual([event.args[1]["order_id"] for event in self.events()], ["today"])
        self.assertNotIn(prior_day, [c.args[0] for c in self.client.query_orders_for_date.call_args_list])

    def test_prior_pending_sequence_is_delivered_before_overnight_terminal_change(self):
        before = datetime.fromisoformat("2026-12-09T04:59:59+00:00")
        after = before + timedelta(seconds=3)
        original = order("carried", created=before)
        self.current = [original]
        self.publisher.wall = lambda: before.timestamp()
        self.producer.send.return_value.get.side_effect = TimeoutError()
        self.publisher.publish_orders("order_poll")
        first = deepcopy(self.events()[0].args[1])
        self.publisher.close()
        self.current = []
        self.history = [dict(original, entrustStatus="8", businessAmount=10)]
        self.producer.send.reset_mock()
        self.producer.send.return_value.get.side_effect = None
        restarted = self.make_publisher()
        self.addCleanup(restarted.close)
        restarted.wall = lambda: after.timestamp()
        restarted.publish_orders("startup")
        events = [call.args[1] for call in self.events()]
        self.assertEqual([(r["status"], r["sequence"]) for r in events], [("NEW", 1), ("FILLED", 2)])
        self.assertEqual(canonical(events[0]), canonical(first))
        self.assertEqual(events[1]["filled_quantity"], 10)
        self.assertEqual(events[1]["created_at"], before.isoformat())
        self.assertFalse(restarted.order_journal.pending())

    def test_old_ack_requires_matching_broker_evidence_and_fill_detail_after_restart(self):
        from zhuorui.api.journal import CommandJournal
        from zhuorui.api.market_data import NEW_YORK
        from zhuorui.api.session import binding
        before = datetime.fromisoformat("2026-11-01T03:59:59+00:00")
        after = before + timedelta(days=4)
        prior_day = before.astimezone(NEW_YORK).date()
        self.current = []
        prior = order("closed", status="8", created=before, filled=10)
        wrong = order("different-terms", created=before, status="6")
        wrong["entrustAmount"] = 20
        self.history = [prior, wrong]
        self.client.query_orders_for_date.side_effect = lambda day: {
            "code":"000000", "data":self.history if day == prior_day else []}
        intent = {"order_type":"limit", "symbol":"DEMO", "side":"buy", "quantity":10, "limit_price":12.25}
        journal = CommandJournal(self.settings.journal_file, binding(self.config))
        with patch("zhuorui.api.journal.time.time", return_value=before.timestamp()):
            for ref in ("closed", "different-terms", "legacy", "unconfirmed"):
                journal.claim("child-" + ref, intent)
                journal.update("child-" + ref, "unknown" if ref == "unconfirmed" else "submitted", reference=ref)
        with journal.db:
            journal.db.execute("UPDATE commands SET ticket_acknowledged_at=NULL WHERE reference='legacy'")
        journal.close()
        self.history += [order(ref, created=before, status="6") for ref in ("legacy", "unconfirmed")]
        self.publisher.wall = lambda: after.timestamp()
        detail = self.client.query_order_detail.side_effect
        self.client.query_order_detail.side_effect = ApiError("Detail unavailable")
        self.publisher.publish_orders("startup")
        self.assertEqual(self.events(), [])
        self.publisher.close()
        replacement = self.make_publisher()
        self.addCleanup(replacement.close)
        replacement.wall = lambda: after.timestamp()
        self.client.query_order_detail.side_effect = detail
        replacement.publish_orders("startup")
        self.assertEqual(len(self.events()), 1)
        result = self.events()[0].args[1]
        self.assertEqual((result["order_id"], result["command_id"], result["status"], result["filled_quantity"],
                          result["average_fill_price"]), ("closed", "child-closed", "FILLED", 10, 12.125))

    def test_mismatched_journal_ack_is_not_reported_as_refresh_success(self):
        journal = Mock()
        journal.prepare.side_effect = lambda snapshot: {**snapshot, "sequence": 1}
        journal.pending.return_value = []
        journal.ack.return_value = False
        with patch("zhuorui.api.order_publication.OrderPublicationJournal", return_value=journal):
            self.publisher.publish("periodic")
        self.assertEqual(self.publisher.orders_published, 1)
        self.assertIn("state changed", self.state.values["last_orders_error"])
        self.assertNotIn("last_orders_publish", self.state.values)

    def test_stale_client_order_success_cannot_clear_recovery_errors(self):
        state = Mock()
        provider = ClientProvider(self.root / "config.json", self.config,
                                  Mock(session_file=self.root / "session.dpapi"), self.settings, state)
        provider.cached = self.client
        self.assertFalse(provider.report_orders_success(object()))
        state.orders_recovered.assert_not_called()
        self.assertTrue(provider.report_orders_success(self.client, last_orders_count=1))
        state.orders_recovered.assert_called_once_with(last_orders_count=1, session_status="valid")
        provider.schedule.observe_logout(NOW.timestamp(), "session_expired")
        self.assertFalse(provider.report_orders_success(self.client))
        self.assertEqual(state.orders_recovered.call_count, 1)

    def test_order_session_expiry_uses_existing_recovery_handler(self):
        api = Mock(session_file=self.root / "session.dpapi")
        provider = ClientProvider(self.root / "config.json", self.config, api,
                                  self.settings, self.state, wall=lambda: NOW.timestamp())
        provider.cached = self.client
        provider.session = {"generation": "synthetic"}
        provider._load_client = Mock(return_value=self.client)
        publisher = self.make_publisher(provider)
        self.addCleanup(publisher.close)
        self.client.query_orders_for_date.side_effect = SessionExpired("Synthetic expiry")
        publisher.publish("periodic")
        self.assertTrue(provider.recovery_needed)
        self.assertEqual(self.state.values["session_status"], "invalid")
        self.assertEqual(publisher.published, 1)
        self.assertEqual(publisher.orders_published, 0)

    def test_midnight_crossing_retries_next_cycle_without_wrong_day_publication(self):
        before = datetime(2026, 9, 30, 3, 59, 59, tzinfo=timezone.utc)
        after = before + timedelta(seconds=2)
        self.publisher.wall = Mock(side_effect=[before.timestamp(), after.timestamp()])
        self.publisher.publish("periodic")
        self.assertEqual(self.events(), [])
        self.assertIn("Eastern date changed", self.state.values["last_orders_error"])

    def test_midnight_during_detail_read_does_not_publish_previous_day(self):
        before = datetime(2026, 9, 30, 3, 59, 59, tzinfo=timezone.utc)
        after = before + timedelta(seconds=2)
        self.current = [order(status="8", filled=10)]
        self.publisher.wall = Mock(side_effect=[before.timestamp(), before.timestamp(), after.timestamp()])
        self.publisher.publish("periodic")
        self.assertEqual(self.events(), [])
        self.assertFalse(self.settings.order_snapshot_journal_file.exists())
        self.assertEqual(self.publisher.published, 1)
        self.assertIn("today's requested order", self.state.values["last_orders_error"])

    def test_detail_mismatch_prevents_sending_any_order_in_batch(self):
        self.current = [order("unfilled"), order("filled", status="8", filled=10)]
        self.client.query_order_detail.side_effect = None
        self.client.query_order_detail.return_value = {"code": "000000", "data": {
            **self.current[1], "orderTxnReference": "different-order",
            "bargainList": [{"businessAmount": 10, "businessPrice": 12}]}}
        self.publisher.publish("periodic")
        self.assertEqual(self.events(), [])
        self.assertFalse(self.settings.order_snapshot_journal_file.exists())
        self.assertIn("identity does not match", self.state.values["last_orders_error"])
        self.assertEqual(self.publisher.published, 1)

    def test_journal_path_follows_custom_command_journal_and_supports_override(self):
        self.assertEqual(self.settings.order_snapshot_journal_file,
                         self.root / "commands.order-snapshots.sqlite3")
        self.config["api"]["order_snapshot_journal_file"] = "custom/orders.sqlite3"
        settings = load_listener_settings(self.root / "config.json", self.config)
        self.assertEqual(settings.order_snapshot_journal_file, self.root / "custom/orders.sqlite3")


if __name__ == "__main__":
    unittest.main()
