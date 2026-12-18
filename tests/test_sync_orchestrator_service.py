from datetime import datetime, timedelta, timezone

from app.domain.statuses import SourceRunStatus
from app.schemas.run_report import SourceRunReport, StrategyAttempt
from app.schemas.sync_stages import SyncStageCode
from app.services.sync_orchestrator_service import RuntimeJob, SyncOrchestratorService


def test_build_product_batch_items_keeps_valid_products_without_variants() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    items = svc._build_product_batch_items(
        valid_products=[
            {
                "url": "https://demo.com/products/a",
                "handle": "a",
                "title": "A",
                "description": "A",
                "variants": [],
                "status": "available",
            }
        ],
        unavailable_products=[],
    )
    assert len(items) == 1
    assert items[0]["variants"] == []


def test_build_product_batch_items_keeps_valid_products_with_variants() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    items = svc._build_product_batch_items(
        valid_products=[
            {
                "url": "https://demo.com/products/a",
                "handle": "a",
                "title": "A",
                "description": "A",
                "variants": [
                    {"id": "v1", "title": "One", "price_amount": 100, "currency_code": "USD", "available": True}
                ],
                "status": "available",
            }
        ],
        unavailable_products=[],
    )
    assert len(items) == 1
    assert len(items[0]["variants"]) == 1
    assert items[0]["gender"] == "unisex"


def test_build_product_batch_items_keeps_unavailable_missing_weight_without_variants() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    items = svc._build_product_batch_items(
        valid_products=[],
        unavailable_products=[
            {
                "url": "https://demo.com/products/a",
                "handle": "a",
                "title": "A",
                "description": "A",
                "variants": [],
                "status": "unavailable",
                "status_reasons": ["missing_weight"],
            }
        ],
    )
    assert len(items) == 1
    assert items[0]["status_reasons"] == ["missing_weight"]


def test_build_product_batch_items_keeps_unavailable_missing_weight_with_variants() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    items = svc._build_product_batch_items(
        valid_products=[],
        unavailable_products=[
            {
                "url": "https://demo.com/products/a",
                "handle": "a",
                "title": "A",
                "description": "A",
                "variants": [
                    {"id": "v1", "title": "One", "price_amount": 100, "currency_code": "USD", "available": False}
                ],
                "status": "unavailable",
                "status_reasons": ["missing_weight"],
            }
        ],
    )
    assert len(items) == 1
    assert len(items[0]["variants"]) == 1


def test_build_product_batch_items_preserves_gender() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    items = svc._build_product_batch_items(
        valid_products=[
            {
                "url": "https://demo.com/products/a",
                "handle": "a",
                "title": "A",
                "description": "A",
                "gender": "female",
                "variants": [
                    {"id": "v1", "title": "One", "price_amount": 100, "currency_code": "USD", "available": True}
                ],
                "status": "available",
            }
        ],
        unavailable_products=[],
    )
    assert len(items) == 1
    assert items[0]["gender"] == "female"


def test_build_product_batch_items_emits_designer_category_and_nullable_status_reason() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    items = svc._build_product_batch_items(
        valid_products=[
            {
                "url": "https://demo.com/products/a",
                "handle": "a",
                "title": "A",
                "description": "A",
                "designer": "Rick Owens",
                "category": "Outerwear",
                "status_reason": "missing_weight",
                "variants": [
                    {"id": "v1", "title": "One", "price_amount": 100, "currency_code": "USD", "available": True}
                ],
                "status": "available",
            }
        ],
        unavailable_products=[],
    )
    assert len(items) == 1
    assert items[0]["designer"] == "Rick Owens"
    assert items[0]["category"] == "Outerwear"
    assert items[0]["status_reason"] == "missing_weight"


def test_build_product_batch_items_emits_normalized_tags() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    items = svc._build_product_batch_items(
        valid_products=[
            {
                "url": "https://demo.com/products/a",
                "handle": "a",
                "title": "A",
                "description": "A",
                "tags": "active_test, runway ,active_test",
                "variants": [
                    {"id": "v1", "title": "One", "price_amount": 100, "currency_code": "USD", "available": True}
                ],
                "status": "available",
            }
        ],
        unavailable_products=[],
    )
    assert len(items) == 1
    assert items[0]["tags"] == ["active_test", "runway"]


def test_build_product_batch_items_emits_source_weight_only() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    items = svc._build_product_batch_items(
        valid_products=[
            {
                "url": "https://demo.com/products/a",
                "handle": "a",
                "title": "A",
                "description": "A",
                "source_weight_grams": 820,
                "variants": [
                    {"id": "v1", "title": "One", "price_amount": 100, "currency_code": "USD", "available": True}
                ],
                "status": "available",
            }
        ],
        unavailable_products=[],
    )
    assert len(items) == 1
    assert items[0]["source_weight_grams"] == 820
    assert "weight_grams" not in items[0]


def test_build_product_batch_items_sets_null_status_reason_when_absent() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    items = svc._build_product_batch_items(
        valid_products=[
            {
                "url": "https://demo.com/products/a",
                "handle": "a",
                "title": "A",
                "description": "A",
                "designer": "Rick Owens",
                "category": "Outerwear",
                "variants": [
                    {"id": "v1", "title": "One", "price_amount": 100, "currency_code": "USD", "available": True}
                ],
                "status": "available",
            }
        ],
        unavailable_products=[],
    )
    assert len(items) == 1
    assert items[0]["status_reason"] is None


def test_build_product_batch_items_emits_product_source_ref() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    items = svc._build_product_batch_items(
        valid_products=[
            {
                "url": "https://demo.com/products/a",
                "source_ref": {
                    "external_id": "ext-123",
                },
                "handle": "a",
                "title": "A",
                "description": "A",
                "designer": "Rick Owens",
                "category": "Outerwear",
                "variants": [
                    {"id": "v1", "title": "One", "price_amount": 100, "currency_code": "USD", "available": True}
                ],
                "status": "available",
            }
        ],
        unavailable_products=[],
    )
    assert len(items) == 1
    assert items[0]["source_ref"] == {
        "external_id": "ext-123",
    }


def test_execute_emits_report_error_details_in_source_finished_payload() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    job = RuntimeJob(
        job_id="job-report-error",
        status="queued",
        created_at=datetime.now(timezone.utc),
        dry_run=False,
        source_keys=["demo-source"],
    )
    svc._jobs[job.job_id] = job
    svc._active_job_id = job.job_id

    def runner(source_key: str, dry_run: bool, run_id: str, candidate_urls: list[str], should_cancel=None) -> SourceRunReport:
        assert source_key == "demo-source"
        assert dry_run is False
        assert candidate_urls == []
        assert run_id
        return SourceRunReport(
            source_key=source_key,
            adapter_key="demo-adapter",
            status=SourceRunStatus.FAILED,
            errors=["s1: boom-s1"],
            attempts=[StrategyAttempt(strategy="s1", success=False, error="boom-s1")],
        )

    svc._execute(job.job_id, runner)

    event = next(evt for evt in job.events if evt.type == "source_finished")
    assert event.payload["stage_code"] == SyncStageCode.SOURCE_FAILED.value
    assert event.payload["error_code"] == "source_failed"
    assert event.payload["error_message"] == "boom-s1"
    assert event.payload["error"] == {
        "status": "failed",
        "report_errors": ["s1: boom-s1"],
        "attempt_errors": [
            {
                "strategy": "s1",
                "error": "boom-s1",
            }
        ],
    }


def test_execute_finishes_with_warnings_when_one_source_fails() -> None:
    """Один упавший источник не должен ронять весь запуск."""
    svc = SyncOrchestratorService(max_workers=1)
    job = RuntimeJob(
        job_id="job-partial-failure",
        status="queued",
        created_at=datetime.now(timezone.utc),
        dry_run=False,
        source_keys=["good-source", "bad-source"],
    )
    svc._jobs[job.job_id] = job
    svc._active_job_id = job.job_id

    def runner(source_key: str, dry_run: bool, run_id: str, candidate_urls: list[str], should_cancel=None) -> SourceRunReport:
        if source_key == "bad-source":
            return SourceRunReport(
                source_key=source_key,
                adapter_key="demo-adapter",
                status=SourceRunStatus.FAILED,
                errors=["s1: boom"],
                attempts=[StrategyAttempt(strategy="s1", success=False, error="boom")],
            )
        return SourceRunReport(
            source_key=source_key,
            adapter_key="demo-adapter",
            status=SourceRunStatus.SUCCESS,
            attempts=[StrategyAttempt(strategy="s1", success=True)],
        )

    svc._execute(job.job_id, runner)

    assert job.status == "completed"
    finished = next(evt for evt in job.events if evt.type == "job_finished")
    assert finished.payload["failed_sources"] == 1


def test_execute_fails_when_every_source_fails() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    job = RuntimeJob(
        job_id="job-total-failure",
        status="queued",
        created_at=datetime.now(timezone.utc),
        dry_run=False,
        source_keys=["bad-source"],
    )
    svc._jobs[job.job_id] = job
    svc._active_job_id = job.job_id

    def runner(source_key: str, dry_run: bool, run_id: str, candidate_urls: list[str], should_cancel=None) -> SourceRunReport:
        return SourceRunReport(
            source_key=source_key,
            adapter_key="demo-adapter",
            status=SourceRunStatus.FAILED,
            errors=["s1: boom"],
            attempts=[StrategyAttempt(strategy="s1", success=False, error="boom")],
        )

    svc._execute(job.job_id, runner)

    assert job.status == "failed"


def test_execute_uses_source_run_reconciliation_decision() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    job = RuntimeJob(
        job_id="job-manual-catalog",
        status="queued",
        created_at=datetime.now(timezone.utc),
        dry_run=False,
        source_keys=["demo-source"],
    )
    svc._jobs[job.job_id] = job
    svc._active_job_id = job.job_id

    def runner(source_key: str, dry_run: bool, run_id: str, candidate_urls: list[str], should_cancel=None) -> SourceRunReport:
        return SourceRunReport(
            source_key=source_key,
            adapter_key="demo-adapter",
            status=SourceRunStatus.SUCCESS,
            reconcile_missing=False,
            valid_products=[{"url": "https://demo.example/products/a", "title": "A", "variants": []}],
        )

    svc._execute(job.job_id, runner)

    event = next(evt for evt in job.events if evt.type == "product_batch")
    assert event.payload["reconcile_missing"] is False


def test_execute_marks_product_batch_incomplete_for_partial_source_response() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    job = RuntimeJob(
        job_id="job-partial-catalog",
        status="queued",
        created_at=datetime.now(timezone.utc),
        dry_run=False,
        source_keys=["demo-source"],
    )
    svc._jobs[job.job_id] = job
    svc._active_job_id = job.job_id

    def runner(source_key: str, dry_run: bool, run_id: str, candidate_urls: list[str], should_cancel=None) -> SourceRunReport:
        return SourceRunReport(
            source_key=source_key,
            adapter_key="demo-adapter",
            status=SourceRunStatus.PARTIAL,
            valid_products=[{"url": "https://demo.example/products/a", "title": "A", "variants": []}],
        )

    svc._execute(job.job_id, runner)

    event = next(evt for evt in job.events if evt.type == "product_batch")
    assert event.payload["reconcile_missing"] is False


def test_execute_emits_exception_error_details_in_source_finished_payload() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    job = RuntimeJob(
        job_id="job-exception-error",
        status="queued",
        created_at=datetime.now(timezone.utc),
        dry_run=False,
        source_keys=["demo-source"],
    )
    svc._jobs[job.job_id] = job
    svc._active_job_id = job.job_id

    def runner(source_key: str, dry_run: bool, run_id: str, candidate_urls: list[str], should_cancel=None) -> SourceRunReport:
        raise RuntimeError("hard fail")

    svc._execute(job.job_id, runner)

    event = next(evt for evt in job.events if evt.type == "source_finished")
    assert event.payload["stage_code"] == SyncStageCode.SOURCE_FAILED.value
    assert event.payload["error_code"] == "RuntimeError"
    assert event.payload["error_message"] == "hard fail"
    assert event.payload["error"] == {
        "type": "RuntimeError",
        "message": "hard fail",
    }


def test_ack_events_drops_processed_prefix_while_job_runs() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    job = RuntimeJob(
        job_id="job-ack",
        status="running",
        created_at=datetime.now(timezone.utc),
        dry_run=False,
    )
    svc._jobs[job.job_id] = job
    for index in range(4):
        svc._append_event(job, "source_progress", {"index": index})

    released = svc.ack_events(job.job_id, cursor=2)

    assert released == 2
    assert [event.seq_no for event in job.events] == [3, 4]
    assert job.seq_counter == 4


def test_release_events_clears_only_terminal_job() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    running = RuntimeJob(
        job_id="job-running",
        status="running",
        created_at=datetime.now(timezone.utc),
        dry_run=False,
    )
    svc._jobs[running.job_id] = running
    svc._append_event(running, "source_progress", {})
    assert svc.release_events(running.job_id) == 0
    assert len(running.events) == 1

    finished = RuntimeJob(
        job_id="job-finished",
        status="completed",
        created_at=datetime.now(timezone.utc),
        finished_at=datetime.now(timezone.utc),
        dry_run=False,
    )
    svc._jobs[finished.job_id] = finished
    svc._append_event(finished, "product_batch", {"items": []})
    assert svc.release_events(finished.job_id) == 1
    assert finished.events == []


def test_prune_clears_old_events_and_removes_old_jobs() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    now = datetime.now(timezone.utc)
    latest = RuntimeJob(
        job_id="job-latest",
        status="completed",
        created_at=now - timedelta(minutes=20),
        finished_at=now - timedelta(minutes=20),
        dry_run=False,
    )
    old_kept = RuntimeJob(
        job_id="job-old-kept",
        status="completed",
        created_at=now - timedelta(minutes=20),
        finished_at=now - timedelta(minutes=20),
        dry_run=False,
    )
    expired = RuntimeJob(
        job_id="job-expired",
        status="completed",
        created_at=now - timedelta(hours=2),
        finished_at=now - timedelta(hours=2),
        dry_run=False,
    )
    for job in (latest, old_kept, expired):
        svc._jobs[job.job_id] = job
        svc._append_event(job, "product_batch", {"items": [1]})
    svc._latest_job_id = latest.job_id

    assert svc.get_job(old_kept.job_id) is old_kept
    assert old_kept.events == []
    assert latest.events == []
    assert svc.get_job(expired.job_id) is None


def test_prune_keeps_recent_job_count_bounded() -> None:
    svc = SyncOrchestratorService(max_workers=1)
    now = datetime.now(timezone.utc)
    for index in range(25):
        job = RuntimeJob(
            job_id=f"job-{index}",
            status="completed",
            created_at=now - timedelta(minutes=25 - index),
            finished_at=now - timedelta(minutes=25 - index),
            dry_run=False,
        )
        svc._jobs[job.job_id] = job
    svc._latest_job_id = "job-24"

    svc.get_latest()

    assert len(svc._jobs) == svc._MAX_RETAINED_JOBS
    assert "job-24" in svc._jobs
