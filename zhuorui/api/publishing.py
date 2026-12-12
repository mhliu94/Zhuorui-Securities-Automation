"""Independent holdings and order publisher; reads never delay FOK cancel."""
from zhuorui.api import latency
import json
import hashlib
import heapq
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import queue
import threading
import tempfile
import time

from .signing import canonical
from .errors import ApiError
from zhuorui.common.runtime_logging import log_event


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class ListenerState:
    def __init__(self, path, **initial):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.values = initial
        self._write_failed = False

    @staticmethod
    def _notice(message):
        log_event("api.state", message, level="WARNING" if message.startswith("WARNING:") else "INFO")

    def update(self, **values):
        """Update memory and attempt an atomic diagnostic snapshot.

        Windows readers can temporarily prevent replacement of an open file.
        Keep the previous complete snapshot on any filesystem failure and retry
        the newest values on the next update/heartbeat. Do not sleep while holding
        this lock: order and session processing share this state.
        """
        with self.lock:
            self.values.update(values, updated_at=utc_now())
            payload = canonical(self.values)
            temporary = None
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(mode="wb", dir=self.path.parent,
                                                 prefix=self.path.name + ".", suffix=".tmp",
                                                 delete=False) as handle:
                    temporary = Path(handle.name)
                    handle.write(payload)
                temporary.replace(self.path)
            except OSError:
                if not self._write_failed:
                    self._notice("WARNING: Could not save listener status; keeping the previous snapshot and retrying on the next update.")
                self._write_failed = True
                return False
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass  # Only clean up our own temporary file.
            if self._write_failed:
                self._notice("Listener status file writes recovered.")
            self._write_failed = False
            return True

    def holdings_recovered(self, **values):
        with self.lock:
            if self.values.get("last_error") == self.values.get("last_holdings_error"):
                values["last_error"] = None
            return self.update(**values, last_holdings_error=None)

    def orders_recovered(self, **values):
        with self.lock:
            if self.values.get("last_error") == self.values.get("last_orders_error"):
                values["last_error"] = None
            return self.update(**values, last_orders_error=None)


class HoldingsPublisher:
    def __init__(self, config, settings, producer, client_provider, state, *, now=time.monotonic,
                 wall=time.time):
        self.config, self.settings, self.producer = config, settings, producer
        self.client_provider, self.state, self.now = client_provider, state, now
        self.wall = wall
        self.requests = queue.Queue()
        self.thread = threading.Thread(target=self.run, name="api-holdings-publisher", daemon=False)
        self.published = 0
        self.failures = 0
        self.orders_published = 0
        self.order_failures = 0
        self.order_journal = None
        self.history_cursor = None
        self.prior_history_day = None
        self.next_prior_history_check = 0
        from .account_delta import AccountDeltaPublisher
        self._account_deltas = AccountDeltaPublisher()
        from .holdings_timer import HoldingsTimer, PositionProjection
        self.positions = PositionProjection(self._send_position)
        self._delivery = threading.local()
        self.timer = HoldingsTimer(lambda: self.publish("periodic"), getattr(settings, "holdings_interval_seconds", 30),
                                   self._timer_failed)
        self._orders_in_scheduler = False
        self._replay = None
        self._active_lock = threading.Lock()
        self._active_writes = set()

    @contextmanager
    def active_write(self, command, phase):
        # Ephemeral ownership only. A crash must leave the durable dispatch
        # marker unresolved until exact evidence arrives.
        identity = (command, phase)
        with self._active_lock:
            self._active_writes.add(identity)
        try:
            yield
        finally:
            with self._active_lock:
                self._active_writes.discard(identity)

    def accept_replay(self, payload):
        from .session import binding
        from .status_replay import StatusReplay
        if self._replay is None:
            self._replay = StatusReplay(binding(self.config)["account_id"], self._lookup, self._resend)
        self._replay.accept(payload)

    def _resend(self, event):
        key = canonical([event["account_id"], event["order_id"]])
        self.producer.send(self.settings.order_status_topic, event, key=key).get(timeout=3)

    def _lookup(self, command_id, ticket):
        from .session import binding
        # Refusals without a broker ticket live in the original command DB.
        # Only the exact acknowledged payload is eligible for replay.
        path = getattr(self.settings, "journal_file", None)
        if path and Path(path).is_file():
            with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                owner = db.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()
                if not owner or json.loads(owner[0]) != binding(self.config):
                    raise ApiError("Command journal belongs to another account.")
                row = db.execute("""SELECT r.payload FROM reported_refusals r JOIN commands c USING(id)
                    WHERE r.id=? AND c.refusal_reported=1 AND c.reference IS NULL
                    AND c.state IN ('rejected','disabled','blocked')""", (command_id,)).fetchone()
                if row:
                    return json.loads(row[0], parse_float=Decimal)
        if self.order_journal is not None:
            return self.order_journal.replay_snapshot(command_id, ticket)

    def _timer_failed(self, error):
        log_event("api.publisher", "Publisher worker exited unexpectedly.", level="ERROR", error=error)
        self.timer.stop.set()
        self.requests.put(None)

    def _send_position(self, snapshot, full):
        def deliver(event):
            self._delivery.stage = "kafka_send"
            future = self.producer.send(self.settings.holdings_topic, event, key=event["account_id"].encode("utf8"))
            self._delivery.stage = "kafka_ack"
            return future.get(timeout=10)
        return self._account_deltas.publish(snapshot, deliver, force=full, automatic_checkpoint=False)

    def start(self):
        self._orders_in_scheduler = True
        self.thread.start()
        self.timer.start()

    def request(self, reason="order_update", *, delay_seconds=0):
        # Wake order discovery. Holdings are exclusively timer-driven.
        self.requests.put(reason)

    def _effective_enabled(self):
        if not self.settings.live_orders_enabled:
            return False
        from .journal import CommandJournal
        path = getattr(self.settings, "journal_file", None)
        if path is None:
            return True
        if not Path(path).is_file():
            return False
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
            rows = db.execute("SELECT id,state,cancel_state FROM commands WHERE " + CommandJournal.UNRESOLVED)
            for command, state, cancel in rows:
                if state == "unknown" or cancel == "unknown":
                    return False
                with self._active_lock:
                    if state == "dispatching" and (command, "command") not in self._active_writes:
                        return False
                    if cancel == "dispatching" and (command, "cancel") not in self._active_writes:
                        return False
            return True

    def publish(self, reason):
        from .snapshot import account_snapshot
        token = self.positions.begin()
        start = self.now()
        client = None
        holdings_attempted = False
        stage = "session"
        log_event("api.publisher", "Account publication started.", reason=reason)
        try:
            client = self.client_provider()
            stage = "account_query"
            account = client.query("account")
            stage = "cash_query"
            cash = client.query("cash")
            stage = "holdings_query"
            holdings_attempted = True
            holdings = client.query("holdings")
            stage = "snapshot"
            snapshot = account_snapshot(self.config, holdings, cash, account)
            snapshot["trading_enabled"] = self._effective_enabled()
            elapsed = self.now() - start
            log_event("api.publisher", f"Holdings query completed in {elapsed:.3f} seconds.")
            stage = "kafka_send"
            self.positions.checkpoint(token, snapshot)
            self.published += 1
            stage = "record_success"
            values = dict(last_holdings_publish=utc_now(), holdings_publish_count=self.published,
                          last_holdings_reason=reason)
            if hasattr(self.client_provider, "report_success"):
                self.client_provider.report_success(client, **values)
            else:
                self.state.holdings_recovered(**values, session_status="valid")
            log_event("api.publisher", "Published account details message.", reason=reason,
                      published=self.published, recovered_after_failures=self.failures,
                      total_seconds=round(self.now() - start, 3))
            self.failures = 0
        except Exception as exc:
            self.failures += 1
            log_event("api.publisher", "Account publication failed.", level="ERROR", error=exc,
                      stage=getattr(self._delivery, "stage", stage) if stage=="kafka_send" else stage,
                      reason=reason, consecutive_failures=self.failures,
                      elapsed_seconds=round(self.now() - start, 3))
            message = str(exc) if isinstance(exc, ApiError) else "Holdings query/publication failed; check the broker session and Kafka connection."
            if hasattr(self.client_provider, "report_error"):
                if self.client_provider.report_error(exc, client=client) is False:
                    return  # Late failure from the token replaced by login.
                if hasattr(self.client_provider, "recovery_message"):
                    message = self.client_provider.recovery_message() or message
            self.state.update(last_holdings_error=message, last_error=message, last_holdings_attempt=utc_now())
        finally:
            if holdings_attempted and not self._orders_in_scheduler:
                self.publish_orders(reason)

    def _publish_refusals(self):
        """Each immutable command refusal is its own durable outbox record."""
        from .session import binding
        path = getattr(self.settings, "journal_file", None)
        if path is None or not Path(path).is_file():
            return
        route = binding(self.config)
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=10)) as db:
            bound = db.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()
            if not bound or json.loads(bound[0]) != route:
                raise ApiError("Command journal belongs to another account.")
            rows = db.execute("""SELECT id,payload,created,updated,message FROM commands WHERE
                refusal_reported=0 AND reference IS NULL AND state IN ('rejected','disabled','blocked')
                AND json_extract(payload,'$.order_type') IN ('market','limit','fok')
                ORDER BY created LIMIT 50""").fetchall()
            for cid, raw, created, updated, message in rows:
                order = json.loads(raw, parse_float=Decimal)
                oid = 'local-rejection:' + hashlib.sha256((route['account_id'] + '\0' + cid).encode()).hexdigest()
                event = dict(schema_version=1, sequence=1, account_id=route['account_id'],
                    account_num_id=route['account_num_id'], order_id=oid, command_id=cid,
                    created_at=datetime.fromtimestamp(created, timezone.utc).isoformat(),
                    updated_at=datetime.fromtimestamp(max(created, updated), timezone.utc).isoformat(),
                    symbol=order['symbol'], side=order['side'].upper(), status='REJECTED',
                    order_type='MARKET' if order['order_type']=='market' else 'LIMIT',
                    quantity=order['quantity'], filled_quantity=0, average_fill_price=None,
                    message=(message or 'Order was refused without a broker ticket')[:2000])
                if event['order_type']=='LIMIT':
                    event['limit_price'] = order['limit_price']
                if event['quantity'] is None:
                    event['notional'] = order['notional_usd']
                self.producer.send(self.settings.order_status_topic, event,
                                   key=canonical([route['account_id'], oid])).get(timeout=10)
                with db:
                    db.execute("INSERT OR IGNORE INTO reported_refusals(id,payload) VALUES (?,?)",
                               (cid, canonical(event).decode()))
                    db.execute("UPDATE commands SET refusal_reported=1 WHERE id=?", (cid,))
                self.orders_published += 1

    def _first_overnight_observations(self, client, observed, visible):
        """Find a broker-confirmed placement that crossed midnight before its first poll."""
        from .execution import order_rows
        from .errors import SessionExpired
        from .market_data import NEW_YORK
        from .order_snapshot import order_snapshots, order_detail_snapshot
        from .session import binding

        day = observed.astimezone(NEW_YORK).date()
        now = self.now()
        if self.prior_history_day == day and now < self.next_prior_history_check:
            return []
        self.prior_history_day = day
        self.next_prior_history_check = now + self.timer.interval
        path = getattr(self.settings, "journal_file", None)
        if path is None or not Path(path).is_file():
            return []
        midnight = datetime.combine(day, datetime.min.time(), tzinfo=NEW_YORK)
        previous_midnight = midnight - timedelta(days=1)
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            bound = db.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()
            if not bound or json.loads(bound[0]) != binding(self.config):
                raise ApiError("Command journal belongs to another account.")
            # Pre-upgrade journals only supply the placement time. Limit their
            # initial recovery to the preceding Eastern day. New, explicitly
            # acknowledged tickets survive longer periods of downtime.
            placements = db.execute("""SELECT reference,payload,created,ticket_acknowledged_at FROM commands
                WHERE reference IS NOT NULL AND state IN ('submitted','reconciled') AND created < ?
                AND (ticket_acknowledged_at IS NOT NULL OR created >= ?)
                AND json_extract(payload,'$.order_type') IN ('market','limit','fok')""",
                (midnight.timestamp(), previous_midnight.timestamp())).fetchall()
        by_day = {}
        for reference, payload, created, acknowledged in placements:
            if reference in visible or self.order_journal and self.order_journal.has_observation(reference):
                continue
            order = json.loads(payload, parse_float=Decimal)
            # The worker can send before midnight and receive the reply after.
            dates = {datetime.fromtimestamp(stamp, NEW_YORK).date() for stamp in (created, acknowledged or created)}
            for placement_day in dates:
                if placement_day < day:
                    by_day.setdefault(placement_day, {}).setdefault(reference, []).append(order)
        snapshots = []
        for placement_day, waiting in sorted(by_day.items()):
            try:
                rows = order_rows(client.query_orders_for_date(placement_day))
                matched = [row for row in rows if row.get("orderTxnReference") in waiting]
                listed = order_snapshots(self.config, {"code": "000000", "data": matched},
                                         now=observed, creation_day=placement_day)
            except SessionExpired:
                raise
            except Exception as exc:
                log_event("api.publisher", "Prior-day order history unavailable; will retry.",
                          level="WARNING", stage="order_history_query", error=exc)
                continue
            for snapshot in listed:
                reference = snapshot["order_id"]
                intents = waiting[reference]
                if (len(intents) != 1 or reference in visible or snapshot["symbol"] != intents[0]["symbol"].upper()
                        or snapshot["side"] != intents[0]["side"].upper()
                        or intents[0].get("quantity") not in (None, snapshot["quantity"])):
                    continue
                if snapshot["filled_quantity"] and snapshot["average_fill_price"] is None:
                    created = datetime.fromisoformat(snapshot["created_at"])
                    try:
                        detail = client.query_order_detail(reference, round(created.timestamp() * 1000))
                        snapshot = order_detail_snapshot(self.config, detail, snapshot, now=observed, tracked=True)
                    except SessionExpired:
                        raise
                    except Exception as exc:
                        log_event("api.publisher", "Prior-day order detail unavailable; will retry.",
                                  level="WARNING", stage="order_detail_query", error=exc)
                        continue
                snapshots.append(snapshot)
                visible.add(reference)
        return snapshots

    def _deliver_order(self, event):
        if len(canonical(event)) > 65536:
            raise ApiError("Order snapshot exceeds the KTrader 64 KiB limit.")
        key = canonical([event["account_id"], event["order_id"]])
        with latency.span("report_delivery", "order_status", event):
            self.producer.send(self.settings.order_status_topic, event, key=key).get(timeout=10)
        self.orders_published += 1
        if not self.order_journal.ack(event):
            raise ApiError("Order snapshot state changed before its acknowledgment was recorded.")

    def _retry_overnight_deliveries(self, day):
        from .market_data import NEW_YORK
        retried, blocked = {}, set()
        for event in self.order_journal.pending():
            created = datetime.fromisoformat(event["created_at"].replace("Z", "+00:00"))
            if created.astimezone(NEW_YORK).date() >= day:
                continue
            reference = event["order_id"]
            try:
                self._deliver_order(event)
                retried[reference] = event["sequence"]
            except Exception as exc:
                blocked.add(reference)
                log_event("api.publisher", "Prior order delivery deferred; saved sequence retained.",
                          level="WARNING", stage="order_delivery", error=exc)
        return retried, blocked

    def publish_orders(self, reason):
        """Publish all orders created today in Eastern time, including terminal ones.

        Keep failures separate from account publication. The explicit history
        window supplements the broker's own today query across date boundaries.
        All requests and Kafka acknowledgements stay on this background worker.
        """
        from .execution import order_rows
        from .market_data import NEW_YORK
        from .order_snapshot import order_snapshots, order_detail_snapshot
        from .order_publication import OrderPublicationJournal
        from .session import binding

        start, client, stage = self.now(), None, "session"
        try:
            self._publish_refusals()
        except Exception as exc:
            log_event("api.publisher", "Command refusal delivery deferred; durable record retained.",
                      level="ERROR", error=exc)
        try:
            sweep_ms = int(self.wall() * 1000)
            day = datetime.fromtimestamp(sweep_ms / 1000, NEW_YORK).date()
            path = getattr(self.settings, "order_snapshot_journal_file", None)
            if self.order_journal is None and path is not None and Path(path).exists():
                self.order_journal = OrderPublicationJournal(path, binding(self.config))
            retried, blocked = self._retry_overnight_deliveries(day) if self.order_journal else ({}, set())
            client = self.client_provider()
            stage = "order_history_query"
            if self.history_cursor is None or self.history_cursor[0] != day or sweep_ms < self.history_cursor[1]:
                history = order_rows(client.query_orders_for_date(day))
            elif sweep_ms > self.history_cursor[1]:
                history = order_rows(client.query_orders_in_window(self.history_cursor[1], sweep_ms))
            else:
                history = []
            stage = "today_orders_query"
            current = order_rows(client.query("orders"))
            # Each endpoint must have unique stable references. Current order
            # state takes precedence when history contains the same order.
            merged = {}
            for rows in (history, current):
                references = set()
                for row in rows:
                    reference = row.get("orderTxnReference")
                    if not isinstance(reference, str) or not reference or reference in references:
                        raise ApiError("Order query contains missing or duplicate transaction references.")
                    references.add(reference)
                    merged[reference] = row
            observed_at = datetime.fromtimestamp(self.wall(), timezone.utc)
            if observed_at.astimezone(NEW_YORK).date() != day:
                raise ApiError("Eastern date changed during order reads; the next refresh will retry.")
            stage = "order_snapshot"
            snapshots = order_snapshots(self.config, {"code": "000000", "data": list(merged.values())},
                                        now=observed_at)
            visible = {snapshot["order_id"] for snapshot in snapshots}
            snapshots.extend(self._first_overnight_observations(client, observed_at, visible))
            if self.order_journal is not None:
                for saved in self.order_journal.tracked():
                    if saved["order_id"] in visible:
                        continue
                    created = datetime.fromisoformat(saved["created_at"].replace("Z", "+00:00"))
                    stamp = round(created.timestamp() * 1000)
                    try:
                        detail = client.query_order_detail(saved["order_id"], stamp)
                        snapshots.append(order_detail_snapshot(self.config, detail, saved, now=observed_at, tracked=True))
                    except Exception as exc:
                        from .errors import SessionExpired
                        if isinstance(exc, SessionExpired):
                            raise
                        log_event("api.publisher", "Tracked ticket detail unavailable; retaining previous state.",
                                  level="WARNING", stage="order_detail_query", error=exc)
            for index, snapshot in enumerate(snapshots):
                if snapshot["filled_quantity"] > 0 and snapshot["average_fill_price"] is None:
                    if self.order_journal is not None:
                        price = self.order_journal.confirmed_terminal_price(snapshot)
                        if price is not None:
                            snapshot["average_fill_price"] = price
                            continue
                    stage = "order_detail_query"
                    row = merged[snapshot["order_id"]]
                    detail = client.query_order_detail(snapshot["order_id"], int(Decimal(str(row["entrustTime"]))))
                    stage = "order_detail_snapshot"
                    snapshots[index] = order_detail_snapshot(
                        self.config, detail, snapshot,
                        now=datetime.fromtimestamp(self.wall(), timezone.utc))
            observed_at = datetime.fromtimestamp(self.wall(), timezone.utc)
            if observed_at.astimezone(NEW_YORK).date() != day:
                raise ApiError("Eastern date changed during order reads; the next refresh will retry.")
            for snapshot in snapshots:
                snapshot["updated_at"] = observed_at.isoformat()
            # Join acknowledgements by the exact reference saved when this command
            # was submitted. A cancel can share its target's reference.
            journal = getattr(self.settings, "journal_file", None)
            if snapshots and journal and Path(journal).is_file():
                import sqlite3
                from contextlib import closing
                with closing(sqlite3.connect(Path(journal).resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
                    expected = db.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()
                    if not expected or json.loads(expected[0]) != binding(self.config):
                        raise ApiError("Command journal belongs to another account.")
                    for snapshot in snapshots:
                        matches = db.execute("SELECT id,payload,cancel_state FROM commands WHERE reference=? "
                            "AND json_extract(payload,'$.order_type') IN ('market','limit','fok') "
                            "AND upper(json_extract(payload,'$.symbol'))=? "
                            "AND upper(json_extract(payload,'$.side'))=?", (snapshot["order_id"], snapshot["symbol"], snapshot["side"])).fetchall()
                        if len(matches) == 1:
                            snapshot["command_id"] = matches[0][0]
                            if (matches[0][2] in {"dispatching", "unknown"}
                                    and snapshot["status"] in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}):
                                from .orders import plan_order
                                original = json.loads(matches[0][1], parse_float=Decimal)
                                if (snapshot.get("order_type") != "LIMIT" or snapshot.get("limit_price") is None
                                        or original.get("quantity") != snapshot["quantity"] or original.get("limit_price") is None):
                                    continue
                                expected = plan_order(original["symbol"], original["side"], original["quantity"],
                                                      "limit", price=original["limit_price"], allow_pre_post=False)
                                if expected["unsigned_body"]["entrustPrice"] != Decimal(str(snapshot.get("limit_price"))):
                                    continue
                                db.execute("""UPDATE commands SET state='reconciled',cancel_state='reconciled'
                                    WHERE id=? AND reference=? AND cancel_state IN ('dispatching','unknown')
                                    """, (matches[0][0], snapshot["order_id"]))
            try:
                self.positions.observe(snapshots)
            except Exception as exc:
                log_event("api.publisher", "Position delta delivery deferred.", level="ERROR", error=exc)
            stage = "order_journal"
            if self.order_journal is None and snapshots:
                self.order_journal = OrderPublicationJournal(path, binding(self.config))
            events = {}
            # Persist the complete batch before any network send. A failed
            # send near midnight must not drop the remaining orders or retries.
            for snapshot in snapshots:
                if snapshot["order_id"] in blocked:
                    continue
                event = self.order_journal.prepare(snapshot)
                events[(event["account_id"], event["order_id"])] = event
            if self.order_journal is not None:
                for event in self.order_journal.pending():
                    events.setdefault((event["account_id"], event["order_id"]), event)
            for event in events.values():
                if event["order_id"] in blocked or retried.get(event["order_id"]) == event["sequence"]:
                    continue
                stage = "order_delivery"
                self._deliver_order(event)
            if blocked:
                raise ApiError("Prior-day order delivery failed; pending snapshots retained for retry.")
            values = dict(last_orders_query=observed_at.isoformat(),
                          orders_publish_count=self.orders_published, last_orders_count=len(snapshots),
                          last_orders_date=day.isoformat(), last_orders_reason=reason)
            if events or retried:
                values["last_orders_publish"] = utc_now()
            if hasattr(self.client_provider, "report_orders_success"):
                self.client_provider.report_orders_success(client, **values)
            else:
                self.state.orders_recovered(**values)
            log_event("api.publisher", "Today's order refresh completed.", reason=reason,
                      orders=len(snapshots), published=self.orders_published,
                      retried_prior_orders=len(retried) + len(events) - len(snapshots),
                      recovered_after_failures=self.order_failures, total_seconds=round(self.now() - start, 3))
            self.order_failures = 0
            self.history_cursor = (day, sweep_ms)
        except Exception as exc:
            self.order_failures += 1
            log_event("api.publisher", "Order query/publication failed.", level="ERROR", error=exc,
                      stage=stage, reason=reason, consecutive_failures=self.order_failures,
                      elapsed_seconds=round(self.now() - start, 3))
            message = str(exc) if isinstance(exc, ApiError) else "Order query/publication failed; check the broker session, order journal and Kafka connection."
            if hasattr(self.client_provider, "report_error"):
                if self.client_provider.report_error(exc, client=client) is False:
                    return
                if hasattr(self.client_provider, "recovery_message"):
                    message = self.client_provider.recovery_message() or message
            self.state.update(last_orders_error=message, last_error=message,
                              last_orders_attempt=utc_now(), orders_publish_count=self.orders_published)

    def run(self):
        try:
            self._run()
        except Exception as exc:
            # The consumer detects the dead worker and stops command processing.
            # Avoid threading's default traceback, which includes raw messages.
            log_event("api.publisher", "Publisher worker exited unexpectedly.", level="ERROR", error=exc)

    def _run(self):
        self._orders_in_scheduler = True
        while True:
            tick = self.now()
            self.publish_orders("order_poll")
            try:
                wake = self.requests.get(timeout=max(0.01, tick + 1 - self.now()))
            except queue.Empty:
                continue
            if wake is None:
                return

    def close(self):
        if self._replay is not None:
            self._replay.close()
        self.timer.close()
        if self.thread.ident is not None:
            self.requests.put(None)
            self.thread.join(timeout=45)
            if self.thread.is_alive():
                raise ApiError("Waiting for the in-flight account/order publication to finish; do not force-stop the process.")
        if self.order_journal is not None:
            self.order_journal.close()
            self.order_journal = None
