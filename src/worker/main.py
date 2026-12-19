"""Worker entrypoint: wires boto3, Telegram and Hermes clients and runs the loop."""

from __future__ import annotations

import sys

import boto3

from worker.channels import ChannelTools, ToolContextRegistry
from worker.config import PROFILE_NAMES, ConfigError, Settings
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
    )
    clients = {
        profile: HermesClient(
            base_url=profile_base_url(settings.hermes_base_url, profile),
            api_key=settings.hermes_api_keys[profile],
            model_alias=settings.hermes_model_alias,
            timeout_seconds=settings.hermes_timeout_seconds,
            connect_timeout_seconds=settings.hermes_connect_timeout_seconds,
        )
        for profile in PROFILE_NAMES
    }
    router = ProfileRouter(clients)
    sessions = SessionRegistry(settings.session_state_path)
    topics = TopicRegistry(settings.workspaces_root)
    tool_contexts = ToolContextRegistry(ttl_seconds=settings.tool_context_ttl_seconds)
    channel_tools = ChannelTools(
        settings,
        router=router,
        telegram=telegram,
        sessions=sessions,
        topics=topics,
        tool_contexts=tool_contexts,
    )
    processor = MessageProcessor(
        settings,
        sqs,
        telegram,
        router,
        session_registry=sessions,
        topic_registry=topics,
        tool_contexts=tool_contexts,
    )
    tools_server = None
    if settings.tools_server_port > 0:
        tools_server = ChannelToolsMcpServer(
            host=settings.tools_server_host,
            port=settings.tools_server_port,
            tools=channel_tools,
            profile_tokens=settings.hermes_api_keys,
        )
    return Worker(
        settings,
        sqs=sqs,
        telegram=telegram,
        router=router,
        processor=processor,
        tools_server=tools_server,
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
