from contextlib import asynccontextmanager
from threading import Event, Thread

from guanwei.config import DB, get_worker_count
from guanwei.storage.database import initialize_all_tables
from guanwei.storage.task_store import recover_interrupted
from guanwei.tasks.worker import work


@asynccontextmanager
async def task_workers(path=DB):
    count = get_worker_count()
    initialize_all_tables(path)
    recover_interrupted(path)
    stop = Event()
    workers = [Thread(target=work, args=(f"worker-{i}", stop, path))
               for i in range(1, count + 1)]
    for worker in workers:
        worker.start()
    try:
        yield
    finally:
        stop.set()
        for worker in workers:
            worker.join()
