"""Command execution and per-ticket cancellation, independent of Kafka/Android."""
from dataclasses import asdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import copy
from contextvars import copy_context
from contextlib import nullcontext
from datetime import datetime
import json
from decimal import Decimal, ROUND_FLOOR
import time

from .commands import CancelCommand, command_fingerprint
from .errors import ApiError, BrokerRejected, SessionError, OrderOutcomeUnknown
from .orders import plan_order, plan_cancel
from .trade_auth import TradeAuthorizer
from zhuorui.common.runtime_logging import log_event

ORDER_SUBMISSION_DELAY_SECONDS = 0.0
POST_ORDER_HOLDINGS_DELAY_SECONDS = 0

TERMINAL_STATES = {"8", "6", "F", "5", "G", "9", "J", "FILLED", "CANCELED", "REJECTED", "DONE_FOR_DAY"}
PENDING_CANCEL_STATES = {"3", "4", "PENDING_CANCEL"}
CANCELLABLE_STATES = {"0", "1", "2", "A", "H", "7", "E", "ACK", "PENDING_NEW", "NEW", "PENDING_REPLACE", "REPLACED", "PARTIALLY_FILLED"}


def order_rows(response):
    if not isinstance(response, dict) or response.get("code") != "000000":
        raise ApiError("Today's orders returned an unsupported response shape.")
    rows = response.get("data")
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ApiError("Today's orders returned an unsupported response shape.")
    if not all(isinstance(row, dict) for row in rows):
        raise ApiError("Today's orders returned an invalid record.")
    return rows


def cancel_references(response, command):
    rows = [row for row in order_rows(response) if row.get("ts") == "US"]
    if not command.cancel_all:
        rows = [row for row in rows if row.get("orderTxnReference") == command.order_reference]
        if len(rows) != 1:
            raise ApiError("Cancellation reference is not uniquely present in this account's US orders today.")
    references = []
    for row in rows:
        state = row.get("entrustStatus")
        if state in TERMINAL_STATES | PENDING_CANCEL_STATES:
            continue
        if state not in CANCELLABLE_STATES:
            raise ApiError("An order has an unrecognized cancellation state; no broad cancellation was attempted.")
        reference = row.get("orderTxnReference")
        plan_cancel(reference)
        if reference in references:
            raise ApiError("Today's orders contain duplicate transaction references.")
        references.append(reference)
    return references


class CommandExecutor:
    MAX_PENDING_IOCS = 10

    def __init__(self, settings, api_settings, journal, client_provider, holdings, emit, *, config=None, now=time.monotonic, wall=time.time, sleep=time.sleep):
        self.settings, self.api_settings, self.journal = settings, api_settings, journal
        self.client_provider, self.holdings, self.emit = client_provider, holdings, emit
        self.now, self.wall, self.sleep = now, wall, sleep
        self.trade_authorizer = TradeAuthorizer(config or {})

        self._timers = None
        self._jobs = {}

    def drain_iocs(self):
        if self._timers is not None:
            self._timers.shutdown(wait=True)
            self._timers = None
        self._collect()

    def _collect(self):
        for key, job in list(self._jobs.items()):
            if job.done():
                del self._jobs[key]
                job.result()

    def _needs_reconciliation(self):
        for row in self.journal.unresolved():
            # An active timer owns this withdrawal. Interrupted sends and
            # uncertain outcomes still block the account across restarts.
            job = self._jobs.get(row["id"])
            if (row["state"] == "submitted" and row["cancel_state"] == "dispatching"
                    and job is not None and not job.done()):
                continue
            return True
        return False

    def _run_timer(self, client, command, reference, deadline):
        # SQLite connections belong to the thread which created them. Each
        # callback claims the same durable reference as startup recovery.
        worker = copy(self)
        worker.journal = type(self.journal)(self.journal.path, self.journal.binding)
        try:
            worker._cancel_on_deadline(client, command, reference, deadline)
        finally:
            worker.journal.close()

    def preflight(self, client):
        # Both observations must belong to this same immutable session client.
        # Unlocks and order writes remain on the command thread after both reads.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="zhuorui-preflight") as reads:
            auth_read = reads.submit(copy_context().run, client.query, "trade-auth")
            account = client.query("account")
            auth = auth_read.result()
        self.trade_authorizer.ensure(client, account, auth)

    def _report_session_error(self, error, client):
        reporter = getattr(self.client_provider, "report_error", None)
        if isinstance(error, SessionError) and callable(reporter):
            # Reporting schedules recovery; it must never perform a login or
            # replay a write from inside the active command.
            reporter(error, client=client)

    def _active_write(self, command_id, phase):
        track = getattr(type(self.holdings), "active_write", None)
        return track(self.holdings, command_id, phase) if track else nullcontext()

    def execute(self, command, *, background_ioc=False):
        if self._jobs:
            if not background_ioc:
                wait(self._jobs.values())
            elif len(self._jobs) >= self.MAX_PENDING_IOCS:
                wait(self._jobs.values(), return_when=FIRST_COMPLETED)
            self._collect()
        if not self.journal.claim(command.command_id, asdict(command), semantic_digest=command_fingerprint(command)):
            previous = self.journal.get(command.command_id)
            self.emit(command, "duplicate", "Command was already recorded; it was not resent.", previous_state=previous["state"])
            return
        if not self.settings.live_orders_enabled:
            self.journal.update(command.command_id, "disabled", message="Live order execution is disabled.")
            self.emit(command, "disabled", "Live order execution is disabled; command received without submitting a trade.")
            return
        if self._needs_reconciliation():
            self.journal.update(command.command_id, "blocked", message="Earlier submission has an unknown outcome.")
            self.emit(command, "blocked", "An earlier submission needs reconciliation in the app; no new order was sent.")
            return
        client = None
        try:
            client = self.client_provider()
            self.preflight(client)
            with self._active_write(command.command_id, "command"):
                if isinstance(command, CancelCommand):
                    self.cancel_command(client, command)
                else:
                    self.submit(client, command, background_ioc=background_ioc)
        except Exception as exc:
            self._report_session_error(exc, client)
            record = self.journal.get(command.command_id)
            if record["state"] in {"dispatching", "submitted", "unknown"}:
                # Every dispatched operation handles its own outcome. A journal
                # failure or unexpected exception after dispatch is uncertain.
                self.journal.update(command.command_id, "unknown", message="Execution interrupted after dispatch.")
                self.emit(command, "unknown", "Execution was interrupted after dispatch; reconcile the account before another order.")
            else:
                message = str(exc) if isinstance(exc, ApiError) else "Command could not be prepared; no broker order was sent."
                self.journal.update(command.command_id, "rejected", message=message)
                self.emit(command, "rejected", message)

    def reject_before_execution(self, command, reason, issued_at=None):
        if not isinstance(command, CancelCommand):
            self.journal.claim(command.command_id, asdict(command), semantic_digest=command_fingerprint(command),
                               refusal=reason, issued_at=issued_at)

    def submit(self, client, command, *, background_ioc=False):
        quantity, price = command.quantity, command.limit_price
        delay = command.ioc_cancel_after_ms
        interval = self.api_settings.cancel_after_seconds if delay is None else delay / 1000
        kind = "timed-cancel" if command.order_type == "fok" else command.order_type
        allow_pre_post, details = command.allow_pre_post, {}
        if kind == "market":
            if price is not None:
                raise ApiError("Market commands cannot include a limit price; session-aware pricing is automatic.")
            kind, quantity, price, allow_pre_post, details = client.prepare_market_order(
                command.symbol, command.side, quantity, command.notional_usd)
        plan_order(command.symbol, command.side, quantity, kind, price=price,
                   allow_pre_post=allow_pre_post, cancel_after=interval)
        self.journal.update(command.command_id, "dispatching", execution=details)
        if details:
            log_event("api.commands", "Market order prepared.", command_id=command.command_id, **details)
        deadline = None
        outcome = None
        try:
            response = client.submit_order(command.symbol, command.side, quantity, kind,
                                           price=price, allow_pre_post=allow_pre_post)
            data = response.get("data")
            reference = data.get("orderTxnReference") if isinstance(data, dict) else None
            try:
                plan_cancel(reference)
            except ApiError:
                raise OrderOutcomeUnknown("Broker acknowledged submission without a usable order reference; reconcile before another order.") from None
            if kind == "timed-cancel":
                known_mono, known_at = self.now(), self.wall()
                due = self.journal.bind_ioc_ticket(command.command_id, reference, known_at, interval)
                deadline = known_mono + max(0, due - known_at)
            else:
                self.journal.update(command.command_id, "submitted", reference=reference)
        except (BrokerRejected, SessionError) as exc:
            self.journal.update(command.command_id, "rejected", message=str(exc))
            self._report_session_error(exc, client)
            outcome = ("rejected", str(exc))
        except Exception:
            self.journal.update(command.command_id, "unknown", message="Submission response is unavailable or incomplete.")
            outcome = ("unknown", "Submission outcome is unknown. The command will not be resubmitted; reconcile today's orders in the app.")
        finally:
            self.holdings.request("order_submission")
        if outcome:
            self.emit(command, *outcome, execution=details)
            return
        if deadline is not None:
            if background_ioc:
                if self._timers is None:
                    self._timers = ThreadPoolExecutor(
                        max_workers=self.MAX_PENDING_IOCS, thread_name_prefix="zhuorui-ioc")
                job = self._timers.submit(copy_context().run, self._run_timer,
                                          client, command, reference, deadline)
                self._jobs[command.command_id] = job
            else:
                self._cancel_on_deadline(client, command, reference, deadline)
        else:
            self.emit(command, "submitted", "Broker acknowledged the order; acknowledgement does not establish a fill.", order_reference=reference, quantity=quantity, execution=details)

    def _cancel_on_deadline(self, client, command, reference, deadline):
        remaining = deadline - self.now()
        if remaining > 0:
            self.sleep(remaining)
        self.timed_cancel(client, command.command_id, reference, command=command,
                          deadline_missed=self.now() > deadline + 0.05)

    def timed_cancel(self, client, command_id, reference, *, command=None, deadline_missed=False):
        with self._active_write(command_id, "cancel"):
            self._send_timed_cancel(client, command_id, reference, command=command, deadline_missed=deadline_missed)

    def _send_timed_cancel(self, client, command_id, reference, *, command, deadline_missed):
        if not self.journal.claim_ioc_cancel(command_id, reference):
            return
        try:
            client.cancel_order(reference)
            self.journal.update(command_id, "submitted", cancel_state="requested")
            status, message = "cancel_requested", "Timed Limit order acknowledged and cancellation requested; fills remain possible."
        except (BrokerRejected, SessionError) as exc:
            self.journal.update(command_id, "submitted", cancel_state="rejected", message=str(exc))
            self._report_session_error(exc, client)
            status, message = "cancel_rejected", "Timed cancellation was rejected; inspect the order's actual state."
        except Exception:
            self.journal.update(command_id, "submitted", cancel_state="unknown", message="Cancellation outcome unknown.")
            status, message = "cancel_unknown", "Cancellation outcome is unknown; it will not be blindly repeated."
        finally:
            self.holdings.request("order_cancellation")
        self.emit(command, status, message, command_id=command_id, order_reference=reference,
                  cancellation_deadline_missed=deadline_missed, native_fok=False)

    def reconcile_ioc(self, command_id, reference):
        """Bind an operator-identified exact ticket and resume only that IOC."""
        plan_cancel(reference)
        original = self.journal.get(command_id)
        if not original or not self.settings.live_orders_enabled:
            raise ApiError("A live account and an existing IOC intent are required")
        intent = json.loads(original["payload"])
        if intent.get("order_type") != "fok":
            raise ApiError("The referenced command is not a timed limit order")
        client = self.client_provider()
        self.preflight(client)
        matches = [r for r in order_rows(client.query("orders")) if r.get("orderTxnReference") == reference]
        if len(matches) != 1:
            raise ApiError("The supplied exact ticket is not unique in this account")
        row = matches[0]
        if (row.get("ts") != "US" or row.get("code") != intent["symbol"] or row.get("entrustProp") != "LO"
                or row.get("entrustBs") != {"buy":"1","sell":"2"}.get(intent["side"])
                or str(row.get("entrustStatus")) not in TERMINAL_STATES | PENDING_CANCEL_STATES | CANCELLABLE_STATES):
            raise ApiError("Broker ticket does not match the submitted IOC")
        try:
            amounts_match = (Decimal(str(row.get("entrustAmount"))) == Decimal(str(intent["quantity"]))
                             and Decimal(str(row.get("entrustPrice"))) == Decimal(str(intent["limit_price"])))
        except ArithmeticError:
            amounts_match = False
        if not amounts_match:
            raise ApiError("Broker ticket quantity or limit differs from the IOC")
        known = self.wall()
        delay = intent.get("ioc_cancel_after_ms")
        interval = self.api_settings.cancel_after_seconds if delay is None else delay / 1000
        due = self.journal.bind_ioc_ticket(command_id, reference, known, interval)
        status = str(row["entrustStatus"])
        if status in TERMINAL_STATES | PENDING_CANCEL_STATES:
            self.journal.update(command_id, "submitted", cancel_state="terminal" if status in TERMINAL_STATES else "requested")
        else:
            remaining = due - self.wall()
            if remaining > 0:
                self.sleep(remaining)
            self.timed_cancel(client, command_id, reference, deadline_missed=self.wall() > due + .05)
        return {"order_reference":reference, "cancel_due":due, "cancel_state":self.journal.get(command_id)["cancel_state"]}

    def cancel_command(self, client, command):
        if not command.cancel_all and command.order_created_at:
            created = datetime.fromisoformat(command.order_created_at.replace("Z", "+00:00"))
            stamp = round(created.timestamp() * 1000)
            detail = client.query_order_detail(command.order_reference, stamp)
            row = detail.get("data") if isinstance(detail, dict) and detail.get("code") == "000000" else None
            if (not isinstance(row, dict) or row.get("orderTxnReference") != command.order_reference
                    or str(row.get("entrustTime")) != str(stamp)):
                raise ApiError("Cancel detail does not match the requested ticket and creation time.")
            response = {"code": "000000", "data": [row]}
        else:
            response = client.query("orders")
        references = cancel_references(response, command)
        if not references:
            self.journal.update(command.command_id, "no_action", message="No cancellable orders matched.")
            self.emit(command, "no_action", "No cancellable US orders matched the command.")
            return
        self.journal.update(command.command_id, "dispatching")
        requested = 0
        for reference in references:
            try:
                client.cancel_order(reference)
                requested += 1
            except (BrokerRejected, SessionError) as exc:
                self.journal.update(command.command_id, "rejected", message=str(exc))
                self._report_session_error(exc, client)
                self.emit(command, "cancel_rejected", str(exc), cancellations_requested=requested)
                return
            except Exception:
                self.journal.update(command.command_id, "unknown", message="Cancellation outcome unknown.")
                self.emit(command, "cancel_unknown", "Cancellation outcome is unknown; no additional cancellations were sent.", cancellations_requested=requested)
                return
            finally:
                self.holdings.request("order_cancellation")
        self.journal.update(command.command_id, "cancel_requested")
        self.emit(command, "cancel_requested", "Cancellation requests acknowledged; query order records to establish the final state.", cancellations_requested=requested)

    def recover_pending_cancellations(self):
        if not self.settings.live_orders_enabled:
            return
        for row in self.journal.pending_cancellations():
            if row["cancel_state"] != "pending":
                self.emit(None, "cancel_unknown", "An interrupted cancellation needs reconciliation; it was not resent.", command_id=row["id"])
                continue
            client = None
            try:
                client = self.client_provider()
                self.preflight(client)
                if row["cancel_due"] > self.wall():
                    self.sleep(row["cancel_due"] - self.wall())
                self.timed_cancel(client, row["id"], row["reference"], deadline_missed=self.wall() > row["cancel_due"] + 0.05)
            except ApiError as exc:
                self._report_session_error(exc, client)
                self.emit(None, "blocked", "A pending timed cancellation could not be recovered; inspect the order in the app.", command_id=row["id"])
