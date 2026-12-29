"""Deterministic background scheduler for mission deadlines, quiet hours, and follow-ups.

Runs inside the worker process on a configurable interval:
- Auto-closes any non-closed mission whose ``deadline_at`` has passed (0 LLM calls).
- Flushes auto-mode replies that were deferred during ``quiet_hours`` once quiet
  hours end (re-checking DLP, deadline, and outbound cap).
- Sends or stages deterministic follow-up nudges when an active mission has been
  silent longer than ``followup_after_hours`` (capped by ``max_followups`` and
  ``max_outbound_messages``, respecting ``quiet_hours``).
- Activates ``scheduled`` missions whose persisted ``start_at`` is due, exactly
  once. The loop ticks immediately on startup, so a start that passed while the
  host was powered off is caught up as soon as the worker comes back. If the
  deadline also passed, the mission is closed for deadline without sending.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from worker.config import PROFILE_NAMES
from worker.mission_delivery import MissionDeliveryError
from worker.mission_dlp import inspect_commitment_guard, inspect_reply
from worker.mission_engine import MissionEngine, MissionNotification, detect_reply_loop
from worker.missions import (
    Mission,
    MissionStoreError,
    is_within_quiet_hours,
    parse_iso_utc,
    utc_now_iso,
)

logger = logging.getLogger("worker.mission_scheduler")

DEFAULT_SCHEDULER_INTERVAL_SECONDS = 60.0
DEFAULT_FOLLOWUP_TEMPLATE = "Hi, just following up on my previous message. Any update?"
DEFAULT_FOLLOWUP_TEMPLATE_PT_BR = (
    "Oi, só retomando minha mensagem anterior. Alguma novidade?"
)


def resolve_default_followup_template(
    language: str | None = None, override: str | None = None
) -> str:
    """Return the default follow-up message text for the configured language."""
    if isinstance(override, str) and override.strip():
        return override.strip()
    if (language or "").strip().lower().startswith("pt"):
        return DEFAULT_FOLLOWUP_TEMPLATE_PT_BR
    return DEFAULT_FOLLOWUP_TEMPLATE


class MissionScheduler:
    """Deterministic daemon loop for mission deadlines and follow-ups."""

    def __init__(
        self,
        engine: MissionEngine,
        *,
        interval_seconds: float = DEFAULT_SCHEDULER_INTERVAL_SECONDS,
        now_fn: Callable[[], datetime] | None = None,
        notification_language: str = "en",
        default_followup_template: str = "",
    ) -> None:
        self._engine = engine
        self._store = engine.store
        self._interval = max(1.0, float(interval_seconds))
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._default_followup_template = resolve_default_followup_template(
            notification_language, default_followup_template
        )
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="harpy-mission-scheduler",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5.0)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001 - keep scheduler alive
                logger.warning(
                    "mission_scheduler_tick_failed error_type=%s",
                    type(exc).__name__,
                )
            self._stop_event.wait(self._interval)

    def run_once(self) -> dict[str, int]:
        """Execute one deterministic sweep across all profiles."""
        stats = {
            "closed_deadline": 0,
            "deferred_sent": 0,
            "followups_sent": 0,
            "followups_staged": 0,
            "scheduled_activated": 0,
            "activations_recovered": 0,
        }
        now = self._now_fn()
        for profile in PROFILE_NAMES:
            try:
                missions = self._store.list_missions(profile, include_closed=False)
            except MissionStoreError as exc:
                logger.warning(
                    "mission_scheduler_store_error profile=%s reason=%s",
                    profile,
                    exc.reason,
                )
                continue
            for mission in missions:
                self._process_mission(mission, now, stats)
        return stats

    def _process_mission(
        self, mission: Mission, now: datetime, stats: dict[str, int]
    ) -> None:
        # 1. Deterministic deadline auto-close (0 LLM calls).
        if mission.deadline_at is not None:
            try:
                deadline = parse_iso_utc(mission.deadline_at)
            except ValueError:
                deadline = None
            if deadline is not None and now >= deadline:
                self._engine.close_for_limit(mission, "deadline_reached")
                stats["closed_deadline"] += 1
                return

        # Scheduled start: activate once start_at is due. Missions whose start
        # passed while the worker/host was off are caught up on the first tick
        # after startup (the loop runs a tick immediately when started). A
        # deadline that also passed was already handled above, without sending.
        if mission.activation_dispatch_claimed:
            if self._engine.recover_interrupted_activation(mission) is not None:
                stats["activations_recovered"] += 1
            return

        if mission.status == "scheduled":
            if mission.start_at is not None:
                try:
                    start = parse_iso_utc(mission.start_at)
                except ValueError:
                    start = None
                if start is not None and now < start:
                    return
            if (
                self._engine.activate_scheduled_mission(
                    mission.profile, mission.mission_id, trigger="scheduler"
                )
                is not None
            ):
                stats["scheduled_activated"] += 1
            return

        if mission.status != "active":
            return

        # Respect quiet hours for all outbound actions.
        if is_within_quiet_hours(mission.quiet_hours, now):
            return

        if mission.outbound_count >= mission.max_outbound_messages:
            self._engine.close_for_limit(mission, "max_outbound_reached")
            return

        # 2. Flush deferred quiet-hours reply if queued (auto, hybrid low-risk, or pre-approved opening).
        if (
            mission.pending_reply
            and self._engine.delivery is not None
            and self._engine.delivery.is_configured
        ):
            dlp = inspect_reply(mission.pending_reply, mission.allowed_facts)
            if not dlp.ok:
                staged = self._store.update_mission(
                    mission.profile,
                    mission.mission_id,
                    lambda m: replace(m, status="pending_approval"),
                )
                self._engine.audit(
                    staged.profile,
                    mission_id=staged.mission_id,
                    event="dlp_blocked",
                    decision="pending_approval",
                    reason="deferred_reply_dlp_violation",
                    details={"violations": list(dlp.violations)},
                )
                self._engine.emit_notification(
                    MissionNotification(
                        event="dlp_blocked", mission=staged, violations=dlp.violations
                    )
                )
                return
            loop_reason = detect_reply_loop(mission, now) if mission.mode in ("auto", "hybrid") else None
            if loop_reason is not None:
                staged = self._store.update_mission(
                    mission.profile,
                    mission.mission_id,
                    lambda m: replace(m, status="pending_approval"),
                )
                self._engine.audit(
                    staged.profile,
                    mission_id=staged.mission_id,
                    event="evaluation",
                    decision="pending_approval",
                    reason=loop_reason,
                )
                self._engine.emit_notification(
                    MissionNotification(
                        event="pending_approval",
                        mission=staged,
                        guard_reasons=(loop_reason,),
                    )
                )
                return
            if mission.mode == "hybrid":
                guard = inspect_commitment_guard(mission.pending_reply)
                if guard.triggered:
                    staged = self._store.update_mission(
                        mission.profile,
                        mission.mission_id,
                        lambda m: replace(m, status="pending_approval"),
                    )
                    self._engine.audit(
                        staged.profile,
                        mission_id=staged.mission_id,
                        event="evaluation",
                        decision="pending_approval",
                        reason="deferred_hybrid_commitment_guard",
                        details={"guard_reasons": list(guard.reasons)},
                    )
                    self._engine.emit_notification(
                        MissionNotification(
                            event="pending_approval",
                            mission=staged,
                            guard_reasons=guard.reasons,
                        )
                    )
                    return
            try:
                was_closing = bool(mission.pending_close_reason)
                updated = self._engine.deliver_outbound_reply(
                    mission, mission.pending_reply, source="auto_deferred"
                )
                stats["deferred_sent"] += 1
                if mission.mode == "hybrid" and not was_closing:
                    self._engine.emit_notification(
                        MissionNotification(event="hybrid_auto_sent", mission=updated)
                    )
            except MissionDeliveryError:
                staged = self._store.update_mission(
                    mission.profile,
                    mission.mission_id,
                    lambda m: replace(m, status="pending_approval"),
                )
                self._engine.emit_notification(
                    MissionNotification(event="pending_approval", mission=staged)
                )
            return

        # 3. Deterministic silence-based follow-up nudge.
        if (
            mission.followup_after_hours is None
            or mission.max_followups <= 0
            or mission.followup_count >= mission.max_followups
        ):
            return

        ref_dt = _latest_activity_timestamp(mission)
        if ref_dt is None:
            return
        if now - ref_dt < timedelta(hours=mission.followup_after_hours):
            return

        nudge_text = (mission.followup_template or self._default_followup_template).strip()
        dlp = inspect_reply(nudge_text, mission.allowed_facts)
        followup_guard_reasons: tuple[str, ...] = ()
        hybrid_followup_ok = False
        if mission.mode == "hybrid" and dlp.ok:
            guard = inspect_commitment_guard(nudge_text)
            if guard.triggered:
                followup_guard_reasons = guard.reasons
            else:
                hybrid_followup_ok = True
        loop_reason = (
            detect_reply_loop(mission, now)
            if mission.mode in ("auto", "hybrid") and dlp.ok
            else None
        )
        if loop_reason is not None:
            followup_guard_reasons = (loop_reason,)
        if (
            (mission.mode == "auto" or hybrid_followup_ok)
            and loop_reason is None
            and dlp.ok
            and self._engine.delivery is not None
            and self._engine.delivery.is_configured
        ):
            try:
                sent = self._engine.deliver_outbound_reply(
                    mission,
                    nudge_text,
                    source="followup_hybrid" if mission.mode == "hybrid" else "followup_auto",
                    mark_followup=True,
                )
                stats["followups_sent"] += 1
                if mission.mode == "hybrid":
                    self._engine.emit_notification(
                        MissionNotification(event="hybrid_auto_sent", mission=sent)
                    )
                return
            except MissionDeliveryError:
                pass

        now_iso = utc_now_iso(now)
        staged = self._store.update_mission(
            mission.profile,
            mission.mission_id,
            lambda m: replace(
                m,
                status="pending_approval",
                pending_reply=nudge_text,
                followup_count=m.followup_count + 1,
                last_followup_at=now_iso,
            ),
        )
        event = "pending_approval" if dlp.ok else "dlp_blocked"
        self._engine.audit(
            staged.profile,
            mission_id=staged.mission_id,
            event="followup_staged",
            decision=event,
            reason="followup_silence_threshold",
            details={"followup_count": staged.followup_count},
        )
        self._engine.emit_notification(
            MissionNotification(
                event=event,
                mission=staged,
                violations=dlp.violations,
                guard_reasons=followup_guard_reasons,
            )
        )
        stats["followups_staged"] += 1


def _latest_activity_timestamp(mission: Mission) -> datetime | None:
    candidates: list[datetime] = []
    for raw in (
        mission.last_contact_at,
        mission.last_outbound_at,
        mission.last_followup_at,
        mission.created_at,
    ):
        if not raw:
            continue
        try:
            candidates.append(parse_iso_utc(raw))
        except ValueError:
            continue
    return max(candidates) if candidates else None
