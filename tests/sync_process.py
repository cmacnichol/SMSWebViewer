"""Runs the real web app or worker in a process of its own, so that a test can kill it during a sync.

    python -m tests.sync_process web|worker [messages per batch]

Google is the stand-in at the address in GOOGLE, and nothing else can be reached except the database. Whatever
the app stores in /tmp goes to the temporary folder of the environment.
"""

import asyncio
import functools
import os
import sys
import tempfile
import types
import urllib.request
from pathlib import Path

import uvicorn
from apscheduler.triggers.date import DateTrigger
from sqlalchemy.engine import make_url

from app.core import sync_lock
from app.services import gdrive, pipeline
from tests.support import redirect_google

GOOGLE = types.SimpleNamespace(url=os.environ["GOOGLE"])
REACHABLE = {None, "127.0.0.1", make_url(os.environ["DATABASE_URL"]).host}
BLOCK_BYTES = 1000  # instead of 100 MB, so that the downloads of the small test backups have several blocks


def refuse_other_computers(event, args):
    """Python calls this before it looks up the address of a computer."""
    if event == "socket.getaddrinfo" and args[0] not in REACHABLE:
        raise RuntimeError(f"The tests must not use the network: {args[0]}")


def path_in_temporary_folder(path):
    return Path(tempfile.gettempdir()) / Path(path).relative_to("/tmp")


async def wait_while_saving(session, *args):
    """Before a batch is committed, ask the stand-in, which can let a test do something at that moment."""
    count = await save_mms(session, *args)
    await ask_stand_in("saving")
    return count


async def wait_when_saved(self, **stats):
    """The same between two batches."""
    await show_progress(self, **stats)
    if stats.get("processed"):
        await ask_stand_in("saved")


async def ask_stand_in(moment):
    await asyncio.to_thread(lambda: urllib.request.urlopen(f"{GOOGLE.url}/{moment}").read())


class Server(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets)
        print(self.servers[0].sockets[0].getsockname()[1], flush=True)


sys.addaudithook(refuse_other_computers)
redirect_google(GOOGLE)
gdrive.MediaIoBaseDownload = functools.partial(gdrive.MediaIoBaseDownload, chunksize=BLOCK_BYTES)
gdrive.Path = path_in_temporary_folder
sync_lock.SERVER_START_SECONDS = 0
save_mms = pipeline.bulk_insert_mms
pipeline.bulk_insert_mms = wait_while_saving
show_progress = pipeline.Progress.show
pipeline.Progress.show = wait_when_saved
if len(sys.argv) > 2:
    pipeline.BATCH_RECORDS = int(sys.argv[2])
    pipeline.SAVE_PROGRESS_SECONDS = 0

if sys.argv[1] == "web":
    from app.main import app

    Server(uvicorn.Config(app, host="127.0.0.1", port=0, ws="none", log_config=None)).run()
else:
    from app import worker

    worker.Path = path_in_temporary_folder
    # Every schedule is due once, as soon as the worker has started
    worker.CronTrigger = types.SimpleNamespace(from_crontab=lambda schedule: DateTrigger())
    asyncio.run(worker.main())
