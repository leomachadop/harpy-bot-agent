"""Worker entrypoint: wires boto3, Telegram and Hermes clients and runs the loop."""

from __future__ import annotations

import sys

import boto3

from worker.channels import ChannelTools, ToolContextRegistry
from worker.config import PROFILE_NAMES, ConfigError, Settings
from worker.control import ActiveTurnRegistry, ControlListener, StopAllBarrier
from worker.hermes import HermesClient
from worker.logging_setup import configure_logging
from worker.mcp_server import ChannelToolsMcpServer
from worker.processor import MessageProcessor
from worker.profiles import ProfileRouter, profile_base_url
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
    )
    tools_server = None
    if settings.tools_server_port > 0:
        tools_server = ChannelToolsMcpServer(
            host=settings.tools_server_host,
            port=settings.tools_server_port,
            tools=channel_tools,
            profile_tokens=settings.hermes_api_keys,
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
