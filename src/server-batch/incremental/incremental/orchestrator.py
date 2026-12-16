"""
Orchestrator module - Main orchestration for pipeline execution.

This module ties together script running, resource management, and state tracking
to execute pipelines in the correct order with proper dependency management.
"""

import asyncio
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from .config import Settings
from .models import (
    GpuTaskType,
    PipelineConfig,
    StageConfig,
    Status,
    WorkItem,
)
from .planning import build_execution_plan
from .resources import ResourceManager
from .script_runner import ScriptResult, ScriptRunner
from .state import StateDatabase, ZipFileTracker
from .unraid import UnraidSession

logger = logging.getLogger(__name__)


# Pre-compiled pattern to strip ANSI escape codes from subprocess output
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _make_output_handler(
    pipeline_id: str,
    stage_id: str,
    on_progress: Optional[Callable[[str, str, str], None]],
) -> Optional[Callable[[str, str], None]]:
    """Return a ScriptRunner on_output callback that forwards lines to on_progress.

    Strips blank lines and ANSI escape sequences (e.g. tqdm bar redraws)
    so only meaningful text reaches the activity log.
    """
    if on_progress is None:
        return None

    def _handler(stream: str, line: str) -> None:
        stripped = line.strip()
        if not stripped:
            return
        clean = _ANSI_ESCAPE.sub("", stripped).strip()
        if not clean:
            return
        on_progress(pipeline_id, stage_id, clean)

    return _handler


def _resolve_script_path(script: str, server_batch_dir) -> str:
    """Resolve a script path relative to server_batch_dir."""
    full_path = Path(server_batch_dir) / script
    return str(full_path)


def _resolve_venv_python(server_batch_dir: Path) -> Optional[str]:
    """Resolve the Python executable in server-batch's .venv, or None if missing.

    Returns the platform-appropriate path (Scripts/python.exe on Windows,
    bin/python elsewhere) if the interpreter exists, else None.
    """
    is_windows = sys.platform == "win32"
    venv_bin = "Scripts" if is_windows else "bin"
    python_name = "python.exe" if is_windows else "python"
    candidate = server_batch_dir / ".venv" / venv_bin / python_name
    return str(candidate) if candidate.exists() else None


@dataclass
class OrchestratorResult:
    """Result of running pipelines through the orchestrator."""

    success: bool
    pipelines_run: int
    stages_run: int
    items_processed: int
    items_failed: int
    duration_seconds: float
    errors: list[str] = field(default_factory=list)


@dataclass
class StageResult:
    """Result of running a single stage."""

    success: bool
    items_processed: int
    items_failed: int
    duration_seconds: float
    errors: list[str] = field(default_factory=list)


class Orchestrator:
    """
    Main orchestrator that coordinates pipeline execution.

    Responsibilities:
    - Sort pipelines by dependency order
    - Execute stages in order within each pipeline
    - Manage GPU resources for GPU-requiring stages
    - Track state and progress
    - Handle graceful shutdown
    """

    def __init__(
        self,
        settings: Settings,
        state_db: StateDatabase,
        zip_tracker: ZipFileTracker,
    ):
        """
        Initialize the orchestrator.

        Args:
            settings: Application settings
            state_db: State database for tracking progress
            zip_tracker: ZIP file tracker for archive-based stages
        """
        self.settings = settings
        self.state_db = state_db
        self.zip_tracker = zip_tracker

        self.script_runner = ScriptRunner(
            python_executable=_resolve_venv_python(settings.paths.server_batch_dir)
        )
        self.resource_manager = ResourceManager(
            strata_base_url=settings.gpu.strata_base_url,
        )
        self._shutdown = False
        self._unraid: UnraidSession | None = None
        self._current_pipeline: str | None = None
        self._current_stage: str | None = None
        self._completed_stages: dict[str, set[str]] = (
            {}
        )  # pipeline_id -> set of completed stage_ids
        self._completed_pipelines: set[str] = (
            set()
        )  # pipelines that completed successfully
        self._skipped_pipelines: set[str] = (
            set()
        )  # pipelines explicitly skipped via --skip flag

    async def run_pipelines(
        self,
        pipeline_ids: list[str] | None = None,
        since: date | None = None,
        until: date | None = None,
        force: bool = False,
        dry_run: bool = False,
        on_progress: Callable[[str, str, str], None] | None = None,
        on_stage_status: Callable[[str, str, Status], None] | None = None,
    ) -> OrchestratorResult:
        """
        Run pipelines with the specified configuration.

        Args:
            pipeline_ids: List of pipeline IDs to run, or None for all enabled pipelines
            since: Start date filter for work items
            until: End date filter for work items
            force: If True, reprocess already-complete items
            dry_run: If True, simulate execution without making changes
            on_progress: Callback for progress updates (pipeline, stage, message)
            on_stage_status: Execution status callback, independent of script output

        Returns:
            OrchestratorResult with execution summary
        """
        start_time = datetime.now()
        errors: list[str] = []
        pipelines_run = 0
        stages_run = 0
        total_items_processed = 0
        total_items_failed = 0

        # Completion belongs to this invocation, including when a dashboard reuses us.
        self._completed_stages.clear()
        self._completed_pipelines.clear()

        def report_status(pipeline_id: str, stage_id: str, status: Status) -> None:
            if on_stage_status:
                try:
                    on_stage_status(pipeline_id, stage_id, status)
                except Exception as exc:
                    logger.warning(f"Stage status callback error: {exc}")

        try:
            if since and until and since > until:
                raise ValueError("Start date must not be after end date")
            # Get pipelines to run and track which are skipped
            all_enabled = [p for p in self.settings.pipelines.values() if p.enabled]
            pipelines = build_execution_plan(self.settings.pipelines, pipeline_ids)
            # Resolved mapped drives on Windows also have UNC paths. Local data
            # directories continue to use the workstation interpreter.
            paths = self.settings.paths
            remote_scripts = {
                stage.script for pipeline in pipelines for stage in pipeline.stages
                if stage.run_on_unraid
            }
            if remote_scripts and all(
                path.as_posix().startswith("//") for path in (paths.web_data_root, paths.raw_folder)
            ):
                self._unraid = UnraidSession(paths, remote_scripts, self.script_runner)

            # Track which pipelines are being skipped (enabled but not in run list)
            if pipeline_ids is not None:
                running_ids = {p.id for p in pipelines}
                self._skipped_pipelines = {
                    p.id for p in all_enabled if p.id not in running_ids
                }
            else:
                self._skipped_pipelines = set()

            if not pipelines:
                logger.warning("No pipelines to run")
                return OrchestratorResult(
                    success=True,
                    pipelines_run=0,
                    stages_run=0,
                    items_processed=0,
                    items_failed=0,
                    duration_seconds=0.0,
                )

            logger.info(
                f"Running {len(pipelines)} pipelines: {[p.id for p in pipelines]}"
            )

            # Execute each pipeline in full; comm follows independent data work.
            for pipeline in pipelines:
                if self._shutdown:
                    logger.info("Shutdown requested, stopping pipeline execution")
                    break

                self._current_pipeline = pipeline.id
                self._notify_progress(
                    on_progress, pipeline.id, "", f"Starting pipeline: {pipeline.name}"
                )

                # Check cross-pipeline dependencies
                missing = self._unsatisfied_pipeline_dependencies(pipeline)
                if missing:
                    msg = (
                        f"Pipeline {pipeline.id} dependencies not satisfied "
                        f"({', '.join(missing)} did not complete), skipping"
                    )
                    logger.warning(msg)
                    errors.append(msg)
                    for stage in pipeline.stages:
                        report_status(pipeline.id, stage.id, Status.SKIPPED)
                    self._notify_progress(on_progress, pipeline.id, "", msg)
                    continue

                # Run pipeline stages
                pipeline_success = True
                for stage in pipeline.stages:
                    if self._shutdown:
                        break

                    self._current_stage = stage.id
                    self._notify_progress(
                        on_progress,
                        pipeline.id,
                        stage.id,
                        f"Starting stage: {stage.name}"
                        + (" (Unraid)" if stage.run_on_unraid and self._unraid else ""),
                    )

                    # Check stage dependencies
                    if not self._check_stage_dependencies(pipeline, stage):
                        msg = f"Stage {stage.id} dependencies not satisfied, skipping"
                        logger.warning(msg)
                        errors.append(f"{pipeline.id}: {msg}")
                        pipeline_success = False
                        report_status(pipeline.id, stage.id, Status.SKIPPED)
                        self._notify_progress(on_progress, pipeline.id, stage.id, msg)
                        continue

                    # Discover work items
                    work_items = await self._discover_work_items(
                        pipeline, stage, since, until, force
                    )

                    if not work_items:
                        logger.info(f"No work items for stage {stage.id}")
                        self._notify_progress(
                            on_progress,
                            pipeline.id,
                            stage.id,
                            "No items to process",
                        )
                        # Mark as completed so dependencies are satisfied
                        self._mark_stage_complete(pipeline.id, stage.id)
                        report_status(pipeline.id, stage.id, Status.SKIPPED)
                        continue

                    logger.info(
                        f"Found {len(work_items)} work items for stage {stage.id}"
                    )

                    if dry_run:
                        logger.info(f"[DRY RUN] Would process {len(work_items)} items")
                        self._notify_progress(
                            on_progress,
                            pipeline.id,
                            stage.id,
                            f"[DRY RUN] Would process {len(work_items)} items: "
                            f"{stage.script} "
                            f"{self._expand_args_template(stage.args_template, work_items[0], force, False)}",
                        )
                        # Track as "completed" for dependency checking in dry-run
                        self._mark_stage_complete(pipeline.id, stage.id)
                        report_status(pipeline.id, stage.id, Status.SKIPPED)
                        continue

                    # Execute the stage
                    report_status(pipeline.id, stage.id, Status.PROCESSING)
                    stage_result = await self._run_stage(
                        pipeline,
                        stage,
                        work_items,
                        force=force,
                        dry_run=dry_run,
                        on_progress=on_progress,
                    )

                    stages_run += 1
                    total_items_processed += stage_result.items_processed
                    total_items_failed += stage_result.items_failed
                    errors.extend(stage_result.errors)
                    report_status(
                        pipeline.id,
                        stage.id,
                        Status.COMPLETE if stage_result.success else Status.FAILED,
                    )

                    # Track completed stage for dependency checking
                    if stage_result.success:
                        self._mark_stage_complete(pipeline.id, stage.id)

                    if not stage_result.success:
                        pipeline_success = False
                        # Check if stage has stop_on_error (default True for safety)
                        if getattr(stage, "stop_on_error", True):
                            logger.error(f"Stage {stage.id} failed, stopping pipeline")
                            for remaining in pipeline.stages[
                                pipeline.stages.index(stage) + 1 :
                            ]:
                                report_status(pipeline.id, remaining.id, Status.SKIPPED)
                            break

                    self._notify_progress(
                        on_progress,
                        pipeline.id,
                        stage.id,
                        f"Completed: {stage_result.items_processed} processed, "
                        f"{stage_result.items_failed} failed",
                    )

                pipelines_run += 1
                self._current_pipeline = None
                self._current_stage = None

                if pipeline_success and not self._shutdown:
                    self._completed_pipelines.add(
                        pipeline.id
                    )  # Track for dependency checking
                    self._notify_progress(
                        on_progress, pipeline.id, "", "Pipeline completed successfully"
                    )
                else:
                    self._notify_progress(
                        on_progress, pipeline.id, "", "Pipeline completed with errors"
                    )

        except Exception as e:
            logger.exception(f"Orchestrator error: {e}")
            errors.append(str(e))
        finally:
            self._current_pipeline = None
            self._current_stage = None
            if self._unraid is not None:
                try:
                    await self._unraid.close()
                except Exception as exc:
                    logger.error("%s", exc)
                    errors.append(str(exc))
                finally:
                    self._unraid = None
            if not dry_run:
                try:
                    await self.resource_manager.shutdown()
                except Exception as exc:
                    logger.exception("Failed to release GPU resources: %s", exc)
                    errors.append(f"Failed to release GPU resources: {exc}")

        if self._shutdown:
            errors.append("Update interrupted by shutdown")

        duration = (datetime.now() - start_time).total_seconds()

        return OrchestratorResult(
            success=len(errors) == 0,
            pipelines_run=pipelines_run,
            stages_run=stages_run,
            items_processed=total_items_processed,
            items_failed=total_items_failed,
            duration_seconds=duration,
            errors=errors,
        )

    async def _run_stage(
        self,
        pipeline: PipelineConfig,
        stage: StageConfig,
        work_items: list[WorkItem],
        force: bool = False,
        dry_run: bool = False,
        on_progress: Callable[[str, str, str], None] | None = None,
    ) -> StageResult:
        """Record a stage attempt around execution, even on failure or cancellation.

        Script-owned archive logs remain the authority for incremental skipping;
        this database records attempts for status/errors, not invented per-day success.
        """
        run_id = self.state_db.start_run(
            pipeline.id, stage.id, work_items_requested=len(work_items)
        )
        try:
            result = await self._execute_stage(
                pipeline, stage, work_items, force, dry_run, on_progress
            )
        except asyncio.CancelledError:
            self.state_db.complete_run(
                run_id, "cancelled", exit_code=130, error_message="Stage cancelled"
            )
            raise
        except Exception as exc:
            result = StageResult(False, 0, len(work_items), 0.0, [str(exc)])

        self.state_db.update_run_progress(
            run_id, result.items_processed, result.items_failed
        )
        self.state_db.complete_run(
            run_id,
            "success" if result.success else "failed",
            exit_code=0 if result.success else 1,
            error_message="\n".join(result.errors) or None,
        )
        for error in result.errors:
            self.state_db.log_error(
                "StageError",
                error,
                pipeline_id=pipeline.id,
                stage_id=stage.id,
                run_id=run_id,
            )
        return result

    async def _execute_stage(
        self,
        pipeline: PipelineConfig,
        stage: StageConfig,
        work_items: list[WorkItem],
        force: bool = False,
        dry_run: bool = False,
        on_progress: Callable[[str, str, str], None] | None = None,
    ) -> StageResult:
        """
        Execute a single stage with its work items.

        Args:
            pipeline: The pipeline containing this stage
            stage: The stage configuration
            work_items: Work items to process
            force: Whether to force reprocessing
            dry_run: Whether this is a dry run
            on_progress: Progress callback

        Returns:
            StageResult with execution summary
        """
        start_time = datetime.now()
        errors: list[str] = []
        items_processed = 0
        items_failed = 0
        gpu_acquired = False

        try:
            # Process work items
            for i, work_item in enumerate(work_items):
                if self._shutdown:
                    logger.info("Shutdown requested, stopping stage execution")
                    break

                # Log activity
                self.state_db.log_activity(
                    level="INFO",
                    message=f"Processing {work_item.item_id}",
                    pipeline_id=pipeline.id,
                    stage_id=stage.id,
                )

                # Build command arguments
                args = self._expand_args_template(
                    stage.args_template,
                    work_item=work_item,
                    force=force,
                    dry_run=dry_run,
                )
                logger.info(f"Running {stage.script} with args: {args}")

                self._notify_progress(
                    on_progress,
                    pipeline.id,
                    stage.id,
                    f"Processing item {i + 1}/{len(work_items)}: {work_item.item_id}",
                )

                # Run the script
                try:
                    script_path = _resolve_script_path(
                        stage.script, self.settings.paths.server_batch_dir
                    )
                    # Set environment variables for scripts
                    # Ensure trailing slash for folder paths (scripts expect it)
                    web_assets = str(self.settings.paths.web_data_root)
                    if not web_assets.endswith(("/", "\\")):
                        web_assets += "/"
                    script_env = {
                        "WEB_ASSETS_FOLDER": web_assets,
                        "WEB_DATA_ROOT": web_assets,
                        "RAW_FOLDER": str(self.settings.paths.raw_folder),
                        "RAW_AUDIO_FOLDER": str(self.settings.paths.raw_audio_folder),
                        "PYTHONIOENCODING": "utf-8",  # Fix Unicode output issues
                        "STRATA_BASE_URL": self.settings.gpu.strata_base_url,
                    }
                    on_output = _make_output_handler(pipeline.id, stage.id, on_progress)

                    async def run_script(arguments: list[str]) -> ScriptResult:
                        if stage.run_on_unraid and self._unraid:
                            return await self._unraid.run(
                                stage.script, arguments, stage.timeout_minutes, on_output
                            )
                        return await self.script_runner.run(
                            script_path=script_path, args=arguments, timeout_minutes=stage.timeout_minutes,
                            env=script_env, on_output=on_output,
                        )

                    if stage.work_check_args:
                        check = await run_script([*args, *stage.work_check_args])
                        if not check.success:
                            raise RuntimeError(
                                f"Work check failed: {check.error_message or check.stderr or check.stdout or check.exit_code}"
                            )
                        needs_work = (check.json_output or {}).get("needs_work")
                        if not isinstance(needs_work, bool):
                            raise RuntimeError("Work check did not return a boolean needs_work")
                        if not needs_work:
                            self._notify_progress(
                                on_progress, pipeline.id, stage.id, "No items to process"
                            )
                            continue

                    # Check script-owned completion before loading a GPU model.
                    if stage.requires_gpu and not gpu_acquired:
                        gpu_task_type = self._get_gpu_task_type(stage)
                        logger.info(f"Acquiring GPU for stage {stage.id} ({gpu_task_type})")
                        self._notify_progress(
                            on_progress, pipeline.id, stage.id, "Waiting for GPU..."
                        )
                        try:
                            await self.resource_manager.acquire_gpu(
                                gpu_task_type,
                                strata_model=stage.strata_model or self.settings.gpu.strata_default_model,
                            )
                            gpu_acquired = True
                        except Exception as exc:
                            msg = f"Failed to acquire GPU for stage {stage.id}: {exc}"
                            logger.error(msg)
                            return StageResult(
                                success=False,
                                items_processed=items_processed,
                                items_failed=items_failed + len(work_items) - i,
                                duration_seconds=(datetime.now() - start_time).total_seconds(),
                                errors=[*errors, msg],
                            )
                        logger.info(f"GPU acquired for stage {stage.id}")

                    if self.resource_manager.loaded_strata_model:
                        script_env["STRATA_MODEL"] = self.resource_manager.loaded_strata_model
                    result = await run_script(args)

                    if result.success:
                        items_processed += 1

                        logger.info(
                            f"Successfully processed {work_item.item_id} "
                            f"in {result.duration_seconds:.1f}s"
                        )
                    else:
                        items_failed += 1
                        # Try multiple sources for error info
                        error_msg = (
                            result.error_message
                            or result.stderr
                            or result.stdout
                            or f"Exit code {result.exit_code}"
                        )
                        errors.append(f"{work_item.item_id}: {error_msg}")

                        logger.error(
                            f"Failed to process {work_item.item_id}: {error_msg}"
                        )

                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    items_failed += 1
                    error_msg = str(e)
                    errors.append(f"{work_item.item_id}: {error_msg}")

                    logger.exception(f"Exception processing {work_item.item_id}: {e}")

        finally:
            # Release GPU if acquired
            if gpu_acquired:
                logger.info(f"Releasing GPU for stage {stage.id}")
                await self.resource_manager.release_gpu(keep_model=True)

        duration = (datetime.now() - start_time).total_seconds()

        if self._shutdown:
            errors.append("Stage interrupted by shutdown")

        return StageResult(
            success=items_failed == 0 and not self._shutdown,
            items_processed=items_processed,
            items_failed=items_failed,
            duration_seconds=duration,
            errors=errors,
        )

    async def _discover_work_items(
        self,
        pipeline: PipelineConfig,
        stage: StageConfig,
        since: date | None,
        until: date | None,
        force: bool,
    ) -> list[WorkItem]:
        """
        Discover work items that need processing for a stage.

        For now, this creates a single work item per stage. The actual
        discovery logic depends on the stage type:
        - Batch stages: single work item
        - Incremental stages with dates: could split by date range
        - ZIP-based stages: one item per unprocessed ZIP

        Args:
            pipeline: The pipeline configuration
            stage: The stage configuration
            since: Start date filter
            until: End date filter
            force: Whether to include already-complete items

        Returns:
            List of work items to process
        """
        if pipeline.id == "photos_earth" and stage.id == "fetch_recent":
            today = date.today()
            last_run = self.state_db.last_successful_run_date(pipeline.id, stage.id) or today
            oldest = last_run - timedelta(days=30)
            return [WorkItem(
                item_type="date_range",
                item_id=f"{oldest}_to_{today}",
                pipeline_id=pipeline.id,
                stage_id=stage.id,
                metadata={"since_date": oldest.isoformat(), "until_date": today.isoformat()},
            )]

        # For comm.download, always run - the script discovers new ZIPs from IA
        # The download script handles the discovery and only downloads what's missing
        if "download" in stage.id.lower() and "comm" in pipeline.id.lower():
            return [
                WorkItem(
                    item_type="zip_discovery",
                    item_id=f"{pipeline.id}:{stage.id}",
                    pipeline_id=pipeline.id,
                    stage_id=stage.id,
                    metadata={"description": "Check IA for new ZIP files"},
                )
            ]

        # Corpus completion comes from its SQLite table, independently of ZIP status.
        # The corpus script checks exact local ZIP dates rather than a date span.
        if pipeline.id == "comm" and stage.id == "corpus":
            return [WorkItem(
                item_type="corpus_discovery",
                item_id="comm:missing_corpuses",
                pipeline_id=pipeline.id,
                stage_id=stage.id,
                metadata={
                    "since_date": since.isoformat() if since else None,
                    "until_date": until.isoformat() if until else None,
                },
            )]

        # Transcription and web output discover dates from local ZIPs.
        if "comm" in pipeline.id.lower() and stage.id in (
            "transcribe",
            "web",
        ):
            # Transcription has its own versioned completion log and can cheaply
            # skip valid completed archives. Include recently processed ZIPs here
            # so it can also repair archives that an older extractor falsely
            # marked complete. The web stage likewise needs recent completed ZIPs.
            include_processed = stage.id in ("transcribe", "web")
            zip_dates = self._discover_dates_from_zips(
                include_processed=include_processed
            )
            zip_dates = [
                value
                for value in zip_dates
                if (since is None or value >= since.isoformat())
                and (until is None or value <= until.isoformat())
            ]
            if zip_dates:
                if stage.id == "transcribe":
                    # Bound argument length on Windows and pass only selected
                    # dates, rather than every day between the oldest and newest.
                    return [WorkItem(
                        item_type="zip_dates",
                        item_id=f"{batch[0]}_to_{batch[-1]}",
                        pipeline_id=pipeline.id,
                        stage_id=stage.id,
                        metadata={"dates": batch},
                    ) for batch in (zip_dates[i:i + 128] for i in range(0, len(zip_dates), 128))]
                # Use date range from zips
                min_date = min(zip_dates)
                max_date = max(zip_dates)
                return [
                    WorkItem(
                        item_type="date_range",
                        item_id=f"{min_date}_to_{max_date}",
                        pipeline_id=pipeline.id,
                        stage_id=stage.id,
                        metadata={
                            "since_date": min_date,
                            "until_date": max_date,
                            "dates": zip_dates,
                        },
                    )
                ]
            elif not force or since is not None or until is not None:
                logger.info(f"No unprocessed ZIP dates for {stage.id}")
                return []

        # Default: single work item for the stage
        item_id = since.isoformat() if since else "full"
        return [
            WorkItem(
                item_type="full" if not since else "date",
                item_id=item_id,
                pipeline_id=pipeline.id,
                stage_id=stage.id,
                metadata={
                    "since_date": since.isoformat() if since else None,
                    "until_date": until.isoformat() if until else None,
                },
            )
        ]

    def _discover_dates_from_zips(self, include_processed: bool = False) -> list[str]:
        """
        Discover dates from ZIP files that need processing.

        Uses the transcription database and local ZIPs to find new or pending
        audio. Text tracking files are not consulted.
        """
        # Get raw audio folder from settings
        raw_audio_folder = self.settings.paths.raw_audio_folder
        if not raw_audio_folder:
            logger.warning("RAW_AUDIO_FOLDER not configured")
            return []

        sg_folder = Path(raw_audio_folder) / "InternetArchive_space_to_grounds"
        ag_folder = Path(raw_audio_folder) / "InternetArchive_dragon_cst_to_grounds"
        if not sg_folder.exists() and not ag_folder.exists():
            logger.warning(f"Comm ZIP folders not found under: {raw_audio_folder}")
            return []

        # Get processed zips
        processed = self.zip_tracker.get_processed()
        skipped = self.zip_tracker.get_skipped()
        replaced = self.zip_tracker.get_replaced()
        errors = (
            self.zip_tracker.get_error_filenames()
        )  # Gets just filenames, not error msgs

        if include_processed:
            # If including processed, only ignore skipped and errors
            ignored = skipped | errors
        else:
            ignored = processed | skipped | errors

        logger.debug(
            f"Found {len(processed)} processed, {len(skipped)} skipped, {len(errors)} error zips"
        )

        # Preserve the existing 30-day modification window for routine updates.
        now = time.time()

        dates = set()
        date_pattern = re.compile(r"(\d{2})-(\d{2})-(\d{2})")

        zip_files = (
            path for folder in (sg_folder, ag_folder) for path in folder.glob("*.zip")
        )
        for zip_file in zip_files:
            if zip_file.name in ignored:
                continue  # Already processed/skipped/errored

            # Check if file was modified recently (within last 30 days)
            # This prevents picking up ancient unprocessed files when we only care about new data
            mtime = zip_file.stat().st_mtime
            if zip_file.name not in replaced and mtime < (now - (30 * 24 * 60 * 60)):
                logger.debug(f"Skipping old unprocessed ZIP: {zip_file.name}")
                continue

            match = date_pattern.match(zip_file.name)
            if match:
                month, day, year = match.groups()
                # Convert to YYYY-MM-DD format
                full_year = f"20{year}"
                date_str = f"{full_year}-{month}-{day}"
                dates.add(date_str)

        logger.info(f"Found {len(dates)} recently downloaded ZIP dates")
        return sorted(dates)

    def _expand_args_template(
        self,
        template: str,
        work_item: WorkItem,
        force: bool,
        dry_run: bool,
    ) -> list[str]:
        """
        Expand template variables in argument string.

        Template variables:
        - {since_date}: Work item date or range start (with flag removed if empty)
        - {until_date}: Work item date or range end (with flag removed if empty)
        - {overwrite_flag}: --overwrite if force=True
        - {dry_run_flag}: --dry-run if dry_run=True
        - {recent_60_days}: Date 60 days ago (YYYY-MM-DD)
        - {recent_180_days}: Date 180 days ago (YYYY-MM-DD)

        Args:
            template: Argument template string
            work_item: The work item being processed
            force: Whether force mode is enabled
            dry_run: Whether dry run mode is enabled

        Returns:
            Expanded argument list
        """
        if not template:
            return []

        expanded = template
        today = date.today()

        # Dynamic date expansions for incremental ranges
        expanded = expanded.replace(
            "{recent_60_days}", (today - timedelta(days=60)).isoformat()
        )
        expanded = expanded.replace(
            "{recent_180_days}", (today - timedelta(days=180)).isoformat()
        )

        # Date expansions - use metadata if available
        target_date = work_item.metadata.get("target_date")
        since_date = work_item.metadata.get("since_date")
        until_date = work_item.metadata.get("until_date")

        # Handle --flag {placeholder} patterns - remove the flag if value is empty
        if since_date:
            expanded = expanded.replace("{since_date}", str(since_date))
        elif target_date:
            expanded = expanded.replace("{since_date}", str(target_date))
        else:
            # Remove the entire "--start-date {since_date}" pattern
            expanded = re.sub(r"--start-date\s+\{since_date\}", "", expanded)
            expanded = expanded.replace("{since_date}", "")

        if until_date:
            expanded = expanded.replace("{until_date}", str(until_date))
        elif target_date:
            expanded = expanded.replace("{until_date}", str(target_date))
        else:
            # Remove the entire "--end-date {until_date}" pattern
            expanded = re.sub(r"--end-date\s+\{until_date\}", "", expanded)
            expanded = expanded.replace("{until_date}", "")

        # Flag expansions
        if force:
            expanded = expanded.replace("{overwrite_flag}", "--overwrite")
            expanded = expanded.replace("{force_flag}", "--force")
        else:
            expanded = expanded.replace("{overwrite_flag}", "")
            expanded = expanded.replace("{force_flag}", "")

        if dry_run:
            expanded = expanded.replace("{dry_run_flag}", "--dry-run")
        else:
            expanded = expanded.replace("{dry_run_flag}", "")

        # Split into args, filtering empty strings.
        args = [arg for arg in expanded.split() if arg]
        if work_item.pipeline_id == "comm" and work_item.stage_id == "transcribe":
            dates = work_item.metadata.get("dates")
            if dates:
                filtered_args = []
                remaining = iter(args)
                for arg in remaining:
                    if arg in ("--start-date", "--end-date"):
                        next(remaining, None)
                    else:
                        filtered_args.append(arg)
                args = filtered_args
                for value in dates:
                    args.extend(["--date", value])
        return args

    def _unsatisfied_pipeline_dependencies(self, pipeline: PipelineConfig) -> list[str]:
        """
        Return pipeline dependencies that did not complete in this run.

        Args:
            pipeline: The pipeline to check

        Returns:
            Dependency IDs that were not completed by this run
        """
        missing: list[str] = []
        for dep_id in pipeline.depends_on:
            # If the dependency pipeline was explicitly skipped, ignore this dependency
            if dep_id in self._skipped_pipelines:
                logger.debug(
                    f"Ignoring pipeline dependency {dep_id} " f"because it was skipped"
                )
                continue

            # Check if dependency pipeline completed in this run
            if dep_id not in self._completed_pipelines:
                logger.warning(
                    f"Pipeline {pipeline.id} depends on {dep_id} "
                    f"which has not completed successfully in this run"
                )
                missing.append(dep_id)
        return missing

    def _check_stage_dependencies(
        self, pipeline: PipelineConfig, stage: StageConfig
    ) -> bool:
        """
        Check if all stage dependencies are satisfied.

        A prerequisite must have completed in this invocation, unless its entire
        pipeline was explicitly omitted from a partial update. Historical run
        records are diagnostic and cannot satisfy dependencies here.

        Args:
            pipeline: The pipeline containing the stage
            stage: The stage to check

        Returns:
            True if all dependencies are satisfied
        """
        # For within-pipeline dependencies, we track which stages have
        # completed in this run using _completed_stages
        for dep_id in stage.depends_on_stages:
            if dep_id not in self._completed_stages.get(pipeline.id, set()):
                logger.warning(
                    f"Stage {stage.id} depends on stage {dep_id} "
                    f"which has not completed in this run"
                )
                return False

        # Check cross-pipeline dependencies
        for dep in stage.cross_dependencies:
            dep_pipeline_id = dep.get("pipeline")
            dep_stage_id = dep.get("stage")
            if dep_pipeline_id and dep_stage_id:
                # If the dependency pipeline was explicitly skipped, ignore this dependency
                if dep_pipeline_id in self._skipped_pipelines:
                    logger.debug(
                        f"Ignoring cross-dependency {dep_pipeline_id}:{dep_stage_id} "
                        f"because {dep_pipeline_id} was skipped"
                    )
                    continue

                if dep_stage_id not in self._completed_stages.get(
                    dep_pipeline_id, set()
                ):
                    logger.warning(
                        f"Stage {stage.id} depends on {dep_pipeline_id}:{dep_stage_id} "
                        f"which has not completed in this run"
                    )
                    return False

        return True

    def _get_gpu_task_type(self, stage: StageConfig) -> GpuTaskType:
        """Use the explicit configuration; script filenames are not an API."""
        return stage.gpu_task_type

    def _notify_progress(
        self,
        callback: Callable[[str, str, str], None] | None,
        pipeline: str,
        stage: str,
        message: str,
    ) -> None:
        """Notify progress if callback is provided."""
        if callback:
            try:
                callback(pipeline, stage, message)
            except Exception as e:
                logger.warning(f"Progress callback error: {e}")

    def _mark_stage_complete(self, pipeline_id: str, stage_id: str) -> None:
        """Mark a stage as completed in the current run."""
        self._completed_stages.setdefault(pipeline_id, set()).add(stage_id)

    async def shutdown(self) -> None:
        """
        Initiate graceful shutdown.

        This will:
        - Set the shutdown flag to stop processing new items
        - Wait for current operations to complete
        - Release any held resources
        """
        logger.info("Orchestrator shutdown requested")
        self._shutdown = True

        # Log the shutdown
        if self._current_pipeline:
            self.state_db.log_activity(
                level="WARNING",
                message="Shutdown requested - stopping after current item",
                pipeline_id=self._current_pipeline,
                stage_id=self._current_stage or "",
            )

        # Shutdown resource manager
        await self.resource_manager.shutdown()

        logger.info("Orchestrator shutdown complete")

    @property
    def is_shutting_down(self) -> bool:
        """Check if shutdown has been requested."""
        return self._shutdown

    async def get_status(self) -> dict:
        """
        Get current orchestrator status.

        Returns:
            Dictionary with current status information
        """
        return {
            "shutting_down": self._shutdown,
            "current_pipeline": self._current_pipeline,
            "current_stage": self._current_stage,
            "resource_status": self.resource_manager.get_status(),
        }
