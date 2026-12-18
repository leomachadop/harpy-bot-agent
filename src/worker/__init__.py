"""HarpyBot local agent worker.

Consumes ``v=1`` payloads from the ``harpy-bot-queue`` SQS queue, routes each
message to the matching Hermes Agent profile (``admin``, ``guest`` or ``casa``)
and replies directly to Telegram.
"""
