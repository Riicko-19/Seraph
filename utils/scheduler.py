"""
Scheduled runs of the pipeline.

Every job body used to be `print("[PLACEHOLDER] Would fetch from ...")`. The
scheduler ran, reported jobs, logged activity, and fetched nothing. It now
calls `run_pipeline`.

Three APScheduler settings carry the weight, and none of them is a default:

  * ``max_instances=1`` -- one run of a job at a time. The pipeline resumes on
    ``run_id`` and leases its work items, so a second concurrent instance is
    survivable, but two runs racing over the same eighteen sources doubles the
    request rate at exactly the regulators that ban IPs for it.
  * ``coalesce=True`` -- a backlog of missed runs collapses into ONE. Without
    it, six hours of downtime produces a queue of missed 6-hourly runs that all
    fire the moment the process comes back, which is a self-inflicted outage on
    top of the one you just recovered from.
  * ``misfire_grace_time`` -- a run that comes due while the process is down is
    executed if it is still worth executing, and dropped if it is not. The
    default is 1 second, which silently drops almost every missed run.

Sources are grouped by ``priority`` from the DATABASE, not by re-parsing
config/sources.yaml. The YAML has entries carrying a ``frequency`` key that no
longer exists in `SourceSpec` and entries missing required fields entirely; the
store is the validated view of it, and it names its rejections.

    python -m utils.scheduler list    # show the jobs and their next run times
    python -m utils.scheduler         # run
"""

from __future__ import annotations

from apscheduler.schedulers.base import BaseScheduler
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from seraphs.db import Store
from seraphs.models import now_utc
from seraphs.pipeline import run_pipeline
from seraphs.resilience import RUN_DEADLINE_SECONDS
from utils.logger import configure_logging, get_logger

logger = get_logger(__name__)

# A run that came due while the process was down is worth executing for about
# half its own interval; past that the next scheduled run is closer than the
# missed one, so running it is pure duplicated load.
GRACE_SECONDS = 3 * 3600

# How long an operator's replay waits before something acts on it.
REPLAY_MINUTES = 5

JOB_DEFAULTS = {
    "max_instances": 1,
    "coalesce": True,
    "misfire_grace_time": GRACE_SECONDS,
}


class ComplianceScheduler:
    """Automated scheduler for regulatory fetching.

    * critical sources: every 6 hours
    * high priority:    daily at 09:00
    * everything else:  Mondays at 09:00
    * replays:          every 5 minutes, if any are waiting
    * backup:           nightly at 23:00
    """

    def __init__(self, db_path: str | None = None, scheduler: BaseScheduler | None = None):
        self.db_path = db_path
        self.scheduler = scheduler or BlockingScheduler(job_defaults=JOB_DEFAULTS)

    # -- sources -----------------------------------------------------------

    def _store(self) -> Store:
        """A fresh store per job. APScheduler runs jobs on pool threads and
        SQLite connections are not worth sharing across them."""
        return Store(self.db_path) if self.db_path else Store()

    def source_ids(self, priorities: set[str]) -> list[str]:
        store = self._store()
        try:
            report = store.seed_sources_from_yaml()
            for ident, why in report.rejected:
                logger.warning("source_rejected", source=ident, reason=why)
            return [s.id for s in store.sources() if s.priority in priorities]
        finally:
            store.close()

    # -- jobs --------------------------------------------------------------

    def run_group(self, label: str, priorities: set[str]) -> None:
        """One pipeline run over one priority group."""
        source_ids = self.source_ids(priorities)
        if not source_ids:
            logger.warning("scheduled_run_empty", group=label)
            return
        self._run(label, source_ids)

    def run_replays(self) -> None:
        """Run the sources whose dead letters an operator asked to replay."""
        store = self._store()
        try:
            source_ids = store.pending_replays()
        finally:
            store.close()
        if source_ids:
            self._run("replay", source_ids)

    def _run(self, label: str, source_ids: list[str]) -> None:
        run_id = f"run-{label}-{now_utc().strftime('%Y%m%d-%H%M%S')}"
        logger.info("scheduled_run_started", group=label, run_id=run_id,
                    sources=len(source_ids))

        store = self._store()
        try:
            result = run_pipeline(source_ids, run_id=run_id, store=store)
            logger.info("scheduled_run_finished", group=label, run_id=run_id,
                        obligations=result.kept, failed=len(result.failed),
                        skipped=len(result.skipped), degraded=len(result.degraded))
        except Exception as exc:
            # A job that raises is a job APScheduler will not schedule again in
            # some configurations. One source failing never reaches here --
            # run_pipeline handles that -- so anything that does is a bug worth
            # a loud line, not a dead scheduler.
            logger.error("scheduled_run_crashed", group=label, run_id=run_id, error=str(exc))
        finally:
            store.close()

    def nightly_backup(self) -> None:
        """`VACUUM INTO` a timestamped file. That is the whole backup strategy,
        and for a 72-events-a-day SQLite file it is sufficient."""
        store = self._store()
        try:
            path = store.vacuum_into()
            logger.info("backup_written", path=str(path), bytes=path.stat().st_size)
        except Exception as exc:
            logger.error("backup_failed", error=str(exc))
        finally:
            store.close()

    def setup_jobs(self) -> None:
        self.scheduler.add_job(
            self.run_group, CronTrigger(hour="0,6,12,18", minute=0),
            args=["critical", {"critical"}],
            id="fetch_critical", name="Critical sources (every 6h)", replace_existing=True,
        )
        self.scheduler.add_job(
            self.run_group, CronTrigger(hour=9, minute=0),
            args=["daily", {"high"}],
            id="fetch_daily", name="High-priority sources (daily 09:00)", replace_existing=True,
        )
        self.scheduler.add_job(
            self.run_group, CronTrigger(day_of_week="mon", hour=9, minute=0),
            args=["weekly", {"medium", "low"}],
            id="fetch_weekly", name="Remaining sources (Mondays 09:00)", replace_existing=True,
        )
        self.scheduler.add_job(
            self.run_replays, IntervalTrigger(minutes=REPLAY_MINUTES),
            id="replays", name=f"Operator replays (every {REPLAY_MINUTES}m)", replace_existing=True,
        )
        self.scheduler.add_job(
            self.nightly_backup, CronTrigger(hour=23, minute=0),
            id="nightly_backup", name="VACUUM INTO backup (nightly 23:00)",
            replace_existing=True,
        )
        logger.info("jobs_scheduled", count=len(self.scheduler.get_jobs()),
                    max_instances=1, coalesce=True, misfire_grace_time=GRACE_SECONDS,
                    run_deadline_seconds=RUN_DEADLINE_SECONDS)

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self.setup_jobs()
        self.scheduler.start()  # blocks, unless given a BackgroundScheduler

    def stop(self, wait: bool = True) -> None:
        self.scheduler.shutdown(wait=wait)

    def list_jobs(self) -> None:
        self.setup_jobs()
        for job in self.scheduler.get_jobs():
            print(f"  {job.name}\n    id={job.id}  trigger={job.trigger}")


def main() -> None:
    import sys

    from dotenv import load_dotenv

    load_dotenv()
    configure_logging()
    scheduler = ComplianceScheduler()

    if len(sys.argv) > 1 and sys.argv[1] == "list":
        scheduler.list_jobs()
        return

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        scheduler.stop()


if __name__ == "__main__":
    main()
