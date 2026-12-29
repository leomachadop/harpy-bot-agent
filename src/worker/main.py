"""Worker entrypoint: wires boto3, Telegram and Hermes clients and runs the loop."""

from __future__ import annotations

import sys

import boto3

from worker.channels import ChannelTools, ToolContextRegistry
from worker.config import PROFILE_NAMES, ConfigError, Settings
from worker.control import ActiveTurnRegistry, ControlListener, StopAllBarrier
from worker.hermes import HermesClient
from worker.logging_setup import configure_logging
from worker.mascot import MascotStateStore
from worker.mcp_server import ChannelToolsMcpServer
from worker.mission_delivery import MissionDeliveryClient
from worker.mission_engine import MissionEngine
from worker.mission_evaluator import MissionEvaluator
from worker.mission_scheduler import MissionScheduler
from worker.mission_callbacks import MissionCallbackHandler
from worker.mission_telegram_state import MissionTelegramStateStore
from worker.mission_tools import MissionTelegramNotifier, MissionTools
from worker.missions import MissionAuditLog, MissionStore, parse_quiet_hours_spec
from worker.processor import MessageProcessor
from worker.profiles import ProfileRouter, profile_base_url
from worker.reply_drafts import ReplyDraftsService, ReplyDraftsStore
from worker.sessions import SessionRegistry
from worker.telegram import TelegramClient
from worker.topics import TopicRegistry
from worker.worker import Worker


def build_worker(settings: Settings) -> Worker:
    sqs = boto3.client(
        "sqs",
        region_name=settings.aws_region,
        aws_access_key_id=settings.aws_access_key_id,
        aws_secret_access_key=settings.aws_secret_access_key,
    )
    telegram = TelegramClient(
        settings.telegram_bot_token,
        api_base=settings.telegram_api_base,
        timeout_seconds=settings.telegram_timeout_seconds,
        send_interval_seconds=settings.telegram_send_interval_seconds,
        max_retries=settings.telegram_max_retries,
        long_reply_threshold_chars=settings.telegram_long_reply_threshold_chars,
    )
    clients = {
        profile: HermesClient(
            base_url=profile_base_url(settings.hermes_base_url, profile),
            api_key=settings.hermes_api_keys[profile],
            model_alias=settings.hermes_model_alias,
            timeout_seconds=settings.hermes_timeout_seconds,
            connect_timeout_seconds=settings.hermes_connect_timeout_seconds,
            poll_interval_seconds=settings.hermes_run_poll_interval_seconds,
        )
        for profile in PROFILE_NAMES
    }
    router = ProfileRouter(clients)
    sessions = SessionRegistry(settings.session_state_path)
    topics = TopicRegistry(settings.workspaces_root)
    tool_contexts = ToolContextRegistry(ttl_seconds=settings.tool_context_ttl_seconds)
    active_turns = ActiveTurnRegistry()
    mascot = MascotStateStore(settings.mascot_state_path)
    stop_all_barrier = StopAllBarrier()
    channel_tools = ChannelTools(
        settings,
        router=router,
        telegram=telegram,
        sessions=sessions,
        topics=topics,
        tool_contexts=tool_contexts,
        active_turns=active_turns,
    )
    processor = MessageProcessor(
        settings,
        sqs,
        telegram,
        router,
        session_registry=sessions,
        topic_registry=topics,
        tool_contexts=tool_contexts,
        active_turns=active_turns,
        stop_all_barrier=stop_all_barrier,
        mascot=mascot,
    )
    mission_engine = None
    mission_tools = None
    mission_scheduler = None
    mission_telegram_state = None
    mission_callbacks = None
    reply_drafts = None
    outbound_delivery = None
    if settings.missions_webhook_secret or settings.contact_notices_webhook_secret:
        outbound_delivery = MissionDeliveryClient(
            outbound_url=settings.missions_outbound_url,
            auth_header=settings.missions_outbound_auth_header,
            auth_value=settings.missions_outbound_auth_value,
            timeout_seconds=settings.missions_outbound_timeout_seconds,
        )
    if settings.missions_webhook_secret:
        mission_store = MissionStore(settings.workspaces_root)
        mission_audit = MissionAuditLog(settings.workspaces_root)
        mission_telegram_state = MissionTelegramStateStore(settings.workspaces_root)
        mission_evaluator = MissionEvaluator(
            router, display_timezone=settings.missions_display_timezone
        )
        assert outbound_delivery is not None
        mission_delivery = outbound_delivery
        mission_notifier = MissionTelegramNotifier(
            telegram,
            topics=topics,
            telegram_state=mission_telegram_state,
            language=settings.missions_notification_language,
            display_timezone=settings.missions_display_timezone,
        )
        mission_engine = MissionEngine(
            store=mission_store,
            evaluator=mission_evaluator,
            delivery=mission_delivery,
            audit_log=mission_audit,
            debounce_seconds=settings.missions_debounce_seconds,
            default_profile=settings.missions_default_profile,
            on_notify=mission_notifier,
            telegram_state=mission_telegram_state,
            owner_takeover_on_from_me=settings.missions_owner_takeover_on_from_me,
            display_timezone=settings.missions_display_timezone,
        )
        default_quiet_hours = parse_quiet_hours_spec(
            settings.missions_default_quiet_hours,
            default_timezone=settings.missions_display_timezone,
        )
        mission_tools = MissionTools(
            mission_engine,
            tool_contexts=tool_contexts,
            default_followup_after_hours=settings.missions_followup_after_hours,
            default_max_followups=settings.missions_max_followups,
            default_quiet_hours=default_quiet_hours,
        )
        mission_callbacks = MissionCallbackHandler(
            engine=mission_engine,
            tools=mission_tools,
            telegram=telegram,
            telegram_state=mission_telegram_state,
            topics=topics,
        )
        mission_scheduler = MissionScheduler(
            mission_engine,
            interval_seconds=settings.missions_scheduler_interval_seconds,
            notification_language=settings.missions_notification_language,
            default_followup_template=settings.missions_default_followup_template,
        )
        processor._mission_store = mission_store
        processor._mission_telegram_state = mission_telegram_state
        processor._mission_callbacks = mission_callbacks
    if settings.contact_notices_webhook_secret:
        reply_drafts_store = ReplyDraftsStore(settings.workspaces_root)
        reply_drafts = ReplyDraftsService(
            store=reply_drafts_store,
            telegram=telegram,
            topics=topics,
            delivery=outbound_delivery,
            tool_contexts=tool_contexts,
            default_profile=settings.missions_default_profile,
            language=settings.missions_notification_language,
            ttl_seconds=settings.reply_drafts_ttl_seconds,
        )
        processor._reply_drafts = reply_drafts
    tools_server = None
    if settings.tools_server_port > 0:
        tools_server = ChannelToolsMcpServer(
            host=settings.tools_server_host,
            port=settings.tools_server_port,
            tools=channel_tools,
            profile_tokens=settings.hermes_api_keys,
            mission_engine=mission_engine,
            mission_webhook_secret=settings.missions_webhook_secret,
            mission_tools=mission_tools,
            reply_drafts=reply_drafts,
            contact_notices_webhook_secret=settings.contact_notices_webhook_secret,
        )
    control_listener = None
    if settings.sqs_control_queue_url:
        control_listener = ControlListener(
            sqs=sqs,
            queue_url=settings.sqs_control_queue_url,
            telegram=telegram,
            registry=active_turns,
            wait_time_seconds=settings.control_wait_time_seconds,
            max_messages=settings.control_max_messages,
            backoff_seconds=settings.control_poll_error_backoff_seconds,
            stop_max_age_seconds=settings.control_stop_max_age_seconds,
            power_dir=settings.harpy_power_dir,
            stop_all_barrier=stop_all_barrier,
            on_stop_all=processor.clear_pending_failures,
            on_power_event=lambda event: mascot.apply_event(event, profile="admin"),
        )
    return Worker(
        settings,
        sqs=sqs,
        telegram=telegram,
        router=router,
        processor=processor,
        tools_server=tools_server,
        control_listener=control_listener,
        stop_all_barrier=stop_all_barrier,
        mission_scheduler=mission_scheduler,
        mascot=mascot,
    )


def main() -> int:
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    configure_logging(settings.log_level)
    worker = build_worker(settings)
    try:
        worker.run()
    except KeyboardInterrupt:
        worker.stop()
    finally:
        worker.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
