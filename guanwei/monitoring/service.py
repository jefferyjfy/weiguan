"""Run independent periodic probes and dispatch durable notifications."""
import asyncio
import logging
from contextlib import asynccontextmanager
from hashlib import sha256
from time import time

from guanwei.monitoring import alerts, probes, store
from guanwei.monitoring.config import load_config

logger = logging.getLogger("uvicorn.error.monitoring")


async def _pause(stop, seconds):
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


async def _watch(path, config, target, stop):
    while not stop.is_set():
        try:
            healthy, evidence = await probes.probe_async(target)
            await asyncio.to_thread(store.record, path, target.name, healthy, evidence,
                                    failures=config.failure_threshold, recoveries=config.recovery_threshold,
                                    now=time(), live_diagnosis=config.live_diagnosis,
                                    notification_channel=config.notification_channel)
        except Exception as exc:
            logger.error("无法完成目标 %s 的巡检（%s），将在下一轮重试。", target.name, type(exc).__name__)
        await _pause(stop, config.interval_seconds)


async def _dispatch(path, config, webhook, stop):
    destination_tag = sha256(webhook.encode()).hexdigest()[:12] if webhook else None
    while not stop.is_set():
        try:
            await asyncio.to_thread(store.enqueue_reminders, path, time(), config.reminder_after_seconds)
            ready = await asyncio.to_thread(store.pending, path, time(), feishu_available=webhook is not None)
            for event in ready:
                if stop.is_set():
                    break
                if event["kind"] == "reminder" and not await asyncio.to_thread(
                    store.reminder_pending, path, event["id"]
                ):
                    continue
                try:
                    destination = webhook if event["notification_channel"] == "feishu" else None
                    await asyncio.to_thread(alerts.deliver, event, destination, config.monitor_url)
                except alerts.DeliveryError as exc:
                    logger.warning("通知 #%d 投递失败（%s），已安排重试。", event["id"], exc)
                    await asyncio.to_thread(store.retry, path, event["id"], time())
                else:
                    await asyncio.to_thread(store.delivered, path, event["id"], time(),
                                            destination_tag=destination_tag if destination else None)
        except Exception as exc:
            logger.error("通知处理暂时失败（%s），稍后重试。", type(exc).__name__)
        await _pause(stop, 1)


@asynccontextmanager
async def monitoring(app, path):
    config, webhook = load_config()
    store.initialize(path)
    stop = asyncio.Event()
    tasks = []
    if config:
        tasks = [asyncio.create_task(_watch(path, config, target, stop)) for target in config.targets]
        tasks.append(asyncio.create_task(_dispatch(path, config, webhook, stop)))
    app.state.monitor_config = config
    app.state.monitor_tasks = tasks
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(*tasks)
