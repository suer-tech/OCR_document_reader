from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Callable

import pika

from ocr_platform.observability import timeline
from ocr_platform.config.settings import get_settings
from ocr_platform.observability.logging import get_logger
from ocr_platform.storage.pipeline_lock import PipelineRunBusy

logger = get_logger(__name__)


@dataclass
class IngestJob:
    pipeline_run_id: str
    attempt: int = 0


def _open_channel() -> tuple[pika.BlockingConnection, pika.adapters.blocking_connection.BlockingChannel]:
    settings = get_settings()
    url = settings.rabbitmq_url
    separator = "&" if "?" in url else "?"
    url = f"{url}{separator}heartbeat=0"
    connection = pika.BlockingConnection(pika.URLParameters(url))
    channel = connection.channel()
    channel.queue_declare(queue=settings.rabbitmq_ingest_queue, durable=True)
    return connection, channel


def _safe_ack(
    ch: pika.adapters.blocking_connection.BlockingChannel,
    delivery_tag: int,
    max_retries: int = 3,
) -> None:
    for attempt in range(max_retries):
        try:
            ch.basic_ack(delivery_tag=delivery_tag)
            return
        except (
            pika.exceptions.StreamLostError,
            pika.exceptions.ConnectionWrongStateError,
        ) as exc:
            if attempt == max_retries - 1:
                logger.error(
                    "failed_to_ack_message",
                    delivery_tag=delivery_tag,
                    error=str(exc),
                )
                raise
            logger.warning(
                "ack_retrying",
                delivery_tag=delivery_tag,
                attempt=attempt + 1,
                max_retries=max_retries,
            )
            time.sleep(1.0)


def publish_ingest_job(job: IngestJob) -> None:
    with timeline.scope(job.pipeline_run_id, job.attempt, inherit=job.attempt == 0):
        _publish(job)


def _publish(job: IngestJob) -> None:
    settings = get_settings()
    try:
        connection, channel = _open_channel()
        try:
            body = json.dumps({"pipeline_run_id": job.pipeline_run_id, "attempt": job.attempt})
            channel.basic_publish(
                exchange="",
                routing_key=settings.rabbitmq_ingest_queue,
                body=body,
                properties=pika.BasicProperties(delivery_mode=2, content_type="application/json"),
            )
            timeline.event("published")
        finally:
            connection.close()
    except Exception as e:
        timeline.event("inline_fallback", "fallback", private={"error": type(e).__name__})
        logger.info("ingest_inline_fallback", pipeline_run_id=job.pipeline_run_id, error_type=type(e).__name__)
        import asyncio
        from ocr_platform.orchestration.run_processor import process_pipeline_run

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(process_pipeline_run(job.pipeline_run_id))
        except RuntimeError:
            # Fallback if no loop is running
            asyncio.run(process_pipeline_run(job.pipeline_run_id))


def consume_ingest_jobs(handler: Callable[[IngestJob], None]) -> None:
    settings = get_settings()

    while True:
        connection = None
        try:
            connection, channel = _open_channel()
            channel.basic_qos(prefetch_count=1)

            def _on_message(
                ch: pika.adapters.blocking_connection.BlockingChannel,
                method: pika.spec.Basic.Deliver,
                properties: pika.spec.BasicProperties,
                body: bytes,
            ) -> None:
                del properties
                try:
                    payload = json.loads(body.decode("utf-8"))
                    run_id = str(payload["pipeline_run_id"])
                    if not run_id.isprintable() or not run_id or len(run_id) > 128:
                        raise ValueError("Invalid run ID")
                    job = IngestJob(
                        pipeline_run_id=run_id,
                        attempt=int(payload.get("attempt", 0)),
                    )
                except Exception:
                    logger.warning("ingest_message_invalid")
                    try:
                        _safe_ack(ch, method.delivery_tag)
                    except Exception:
                        logger.exception("failed_to_ack_after_handler_error")
                    return
                with timeline.scope(job.pipeline_run_id, job.attempt):
                    timeline.event("delivered", retry=job.attempt)
                    try:
                        handler(job)
                        with timeline.stage("ack"):
                            _safe_ack(ch, method.delivery_tag)
                    except PipelineRunBusy:
                        logger.info("ingest_run_busy_requeued", pipeline_run_id=job.pipeline_run_id)
                        with timeline.stage("nack_requeue"):
                            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=True)
                        connection.sleep(5.0)
                    except Exception:
                        timeline.event("handler_or_ack", "error")
                        logger.exception("ingest_job_handler_failed")
                        try:
                            with timeline.stage("error_ack"):
                                _safe_ack(ch, method.delivery_tag)
                        except Exception:
                            logger.exception("failed_to_ack_after_handler_error")

            channel.basic_consume(
                queue=settings.rabbitmq_ingest_queue,
                on_message_callback=_on_message,
            )
            logger.info("rabbitmq_consumer_started", queue=settings.rabbitmq_ingest_queue)
            channel.start_consuming()
        except (
            pika.exceptions.StreamLostError,
            pika.exceptions.ConnectionWrongStateError,
            pika.exceptions.ConnectionClosedByBroker,
        ) as exc:
            logger.warning("rabbitmq_connection_lost_reconnecting", error=str(exc))
            time.sleep(2.0)
        except Exception as exc:
            logger.exception("rabbitmq_unexpected_error_reconnecting", error=str(exc))
            time.sleep(5.0)
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
