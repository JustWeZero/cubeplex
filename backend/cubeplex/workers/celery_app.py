"""Celery is a transport only. Business results and lease state live in Postgres."""

from celery import Celery

from cubeplex.config import config, worker_timeout_seconds

broker = config.get("multi_agent.broker_url")
if not isinstance(broker, str) or not broker.startswith(("redis://", "rediss://")):
    raise RuntimeError("A Redis multi_agent.broker_url is required")
if broker == config.get("redis.url"):
    raise RuntimeError("Use a separate Redis broker for worker commands")

# Allow time to stop the model and settle the lease before prefork kills the process.
hard_limit = worker_timeout_seconds("attempt") + 60
app = Celery("cubeplex", broker=broker, include=["cubeplex.workers.agent"])
app.conf.update(
    task_acks_late=True,
    task_ignore_result=True,
    task_reject_on_worker_lost=False,
    worker_prefetch_multiplier=1,
    task_serializer="json",
    accept_content=["json"],
    task_publish_retry=False,
    task_time_limit=hard_limit,
    broker_transport_options={
        "visibility_timeout": 2 * hard_limit,
        "global_keyprefix": f"{config.get('redis.key_prefix', 'cubeplex')}:broker:",
        "socket_timeout": 3,
        "socket_connect_timeout": 3,
        "max_retries": 0,
    },
)
