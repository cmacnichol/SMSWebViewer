import asyncio
import logging
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from app.core.config import get_settings, secret_key_problem
from app.core.database import async_session_maker, init_db
from app.models.config import AppConfig
from app.services.pipeline import run_ingestion_pipeline

logger = logging.getLogger("app.worker")

scheduler = AsyncIOScheduler()
_current_schedules = {}

async def sync_schedules_from_db():
    """Poll the database for schedule changes and update APScheduler."""
    async with async_session_maker() as session:
        stmt = select(AppConfig).where(AppConfig.sync_schedule.isnot(None))
        configs = (await session.execute(stmt)).scalars().all()
        
    active_users = set()
    
    for config in configs:
        # Without a Google login the schedule is paused: its job is removed below, and added again after
        # the user reconnects. A new job starts at the next scheduled time, so nothing is caught up on.
        if not config.user_id or not config.gdrive_refresh_token:
            continue
            
        active_users.add(config.user_id)
        job_id = f"ingestion_pipeline_{config.user_id}"
        schedule = config.sync_schedule
        
        if _current_schedules.get(config.user_id) != schedule:
            _current_schedules[config.user_id] = schedule
            
            if schedule == "manual":
                if scheduler.get_job(job_id):
                    scheduler.remove_job(job_id)
                logger.info(f"Sync schedule set to manual for {config.user_id}.")
                continue
                
            try:
                trigger = CronTrigger.from_crontab(schedule)
                scheduler.add_job(
                    run_ingestion_pipeline,
                    trigger=trigger,
                    args=[config.user_id],
                    kwargs={"scheduled": True},
                    id=job_id,
                    replace_existing=True,
                    misfire_grace_time=3600,
                )
                logger.info(f"Scheduler active for {config.user_id} with schedule: {schedule}")
            except Exception as e:
                logger.error(f"Failed to setup scheduler for {config.user_id}: {e}")
                
    # Remove jobs for users that no longer have configs, or a Google login
    for user_id in list(_current_schedules.keys()):
        if user_id not in active_users:
            job_id = f"ingestion_pipeline_{user_id}"
            if scheduler.get_job(job_id):
                scheduler.remove_job(job_id)
            del _current_schedules[user_id]

from pathlib import Path

async def main():
    logger.info("Initializing database from worker...")
    await init_db()
    if problem := secret_key_problem(get_settings()):
        logger.warning(
            f"Scheduled syncs with Google Drive don't work, because SECRET_KEY {problem}. "
            "Give the worker the same SECRET_KEY as the web app."
        )
    
    logger.info("Starting background worker scheduler...")
    scheduler._eventloop = asyncio.get_running_loop()
    scheduler.start()
    
    heartbeat_file = Path("/tmp/worker_heartbeat")
    
    while True:
        try:
            await sync_schedules_from_db()
        except Exception as e:
            logger.error(f"Error syncing schedules from DB: {e}")
            
        # Update heartbeat file for Docker healthcheck
        heartbeat_file.touch(exist_ok=True)
        
        await asyncio.sleep(60)

if __name__ == "__main__":
    asyncio.run(main())
