from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Lock
from typing import Callable
from uuid import uuid4

from app.schemas.run_report import SourceRunReport
from app.schemas.sync_stages import STAGE_LABEL_RU, SyncStageCode
from app.services.product_gender_service import ProductGenderService
from app.services.run_logger import subscribe_run_events, unsubscribe_run_events
from app.adapters.base import BaseProductAdapter


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


@dataclass(slots=True)
class RuntimeEvent:
    event_id: str
    job_id: str
    seq_no: int
    type: str
    ts: datetime
    payload: dict


@dataclass(slots=True)
class RuntimeJob:
    job_id: str
    status: str
    created_at: datetime
    dry_run: bool
    source_keys: list[str] = field(default_factory=list)
    source_candidate_urls: dict[str, list[str]] = field(default_factory=dict)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    current_source_key: str | None = None
    products_seen: int = 0
    products_applied: int = 0
    failed_products: int = 0
    progress_percent: float = 0.0
    error: str | None = None
    cancel_requested: bool = False
    seq_counter: int = 0
    events: list[RuntimeEvent] = field(default_factory=list)
    processed_sources: int = 0


class SyncOrchestratorService:
    # Завершённые задания хранят события ограниченное время: один
    # product_batch на 20k товаров занимает десятки мегабайт, и без
    # очистки память процесса растёт с каждым запуском синхронизации.
    _TERMINAL_JOB_STATUSES = {"completed", "failed", "canceled"}
    _EVENTS_RETENTION_SECONDS = 15 * 60
    _JOB_RETENTION_SECONDS = 60 * 60
    _MAX_RETAINED_JOBS = 20

    def __init__(self, max_workers: int = 1) -> None:
        self._lock = Lock()
        self._executor = ThreadPoolExecutor(max_workers=max_workers)
        self._jobs: dict[str, RuntimeJob] = {}
        self._active_job_id: str | None = None
        self._latest_job_id: str | None = None

    def _prune_locked(self, now: datetime | None = None) -> None:
        """Освободить события и метаданные старых завершённых заданий.

        Вызывается под self._lock. Активное и последнее задание не удаляются,
        но события давно завершённого последнего задания тоже очищаются.
        """
        current = now or _utcnow()
        protected_ids = {self._active_job_id, self._latest_job_id}

        for job_id, job in list(self._jobs.items()):
            if job.status not in self._TERMINAL_JOB_STATUSES:
                continue
            reference = job.finished_at or job.created_at
            age_sec = max(0.0, (current - reference).total_seconds())
            if job.events and age_sec > self._EVENTS_RETENTION_SECONDS:
                job.events.clear()

        removable: list[tuple[datetime, str]] = []
        for job_id, job in list(self._jobs.items()):
            if job_id in protected_ids or job.status not in self._TERMINAL_JOB_STATUSES:
                continue
            reference = job.finished_at or job.created_at
            age_sec = max(0.0, (current - reference).total_seconds())
            if age_sec > self._JOB_RETENTION_SECONDS:
                self._jobs.pop(job_id, None)
                continue
            removable.append((reference, job_id))

        if len(self._jobs) > self._MAX_RETAINED_JOBS:
            removable.sort()
            while len(self._jobs) > self._MAX_RETAINED_JOBS and removable:
                _, job_id = removable.pop(0)
                self._jobs.pop(job_id, None)

    def ack_events(self, job_id: str, *, cursor: int) -> int:
        """Удалить события, уже полученные backend'ом до cursor включительно."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return 0
            before = len(job.events)
            if before:
                job.events[:] = [evt for evt in job.events if evt.seq_no > cursor]
            return before - len(job.events)

    def release_events(self, job_id: str) -> int:
        """Полностью очистить события завершённого задания после финального ack."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in self._TERMINAL_JOB_STATUSES:
                return 0
            released = len(job.events)
            job.events.clear()
            return released

    def create_job(
        self,
        *,
        source_keys: list[str],
        source_candidate_urls: dict[str, list[str]] | None = None,
        dry_run: bool,
        runner: Callable[[str, bool, str, list[str]], SourceRunReport],
    ) -> RuntimeJob:
        with self._lock:
            self._prune_locked()
            if self._active_job_id:
                active = self._jobs.get(self._active_job_id)
                if active and active.status in {"queued", "running"}:
                    raise RuntimeError("sync already in progress")
            job = RuntimeJob(
                job_id=str(uuid4()),
                status="queued",
                created_at=_utcnow(),
                dry_run=dry_run,
                source_keys=list(source_keys),
                source_candidate_urls=dict(source_candidate_urls or {}),
            )
            self._jobs[job.job_id] = job
            self._active_job_id = job.job_id
            self._latest_job_id = job.job_id
        self._executor.submit(self._execute, job.job_id, runner)
        return job

    def get_job(self, job_id: str) -> RuntimeJob | None:
        with self._lock:
            self._prune_locked()
            return self._jobs.get(job_id)

    def get_latest(self) -> RuntimeJob | None:
        with self._lock:
            self._prune_locked()
            if not self._latest_job_id:
                return None
            return self._jobs.get(self._latest_job_id)

    def cancel(self, job_id: str) -> RuntimeJob | None:
        with self._lock:
            self._prune_locked()
            job = self._jobs.get(job_id)
            if not job:
                return None
            if job.status in {"completed", "failed", "canceled"}:
                return job
            job.cancel_requested = True
            # Release active slot immediately even for in-progress job:
            # long-running source execution can ignore cancel_requested for a while,
            # and we must not block all next probe/manual launches with 409.
            if job.status in {"queued", "running"}:
                job.status = "canceled"
                job.finished_at = _utcnow()
                if self._active_job_id == job.job_id:
                    self._active_job_id = None
                self._append_event(job, "job_canceled", {"reason": "cancel_requested_immediate"})
            return job

    def get_events(self, job_id: str, cursor: int, limit: int) -> tuple[list[RuntimeEvent], int]:
        with self._lock:
            self._prune_locked()
            job = self._jobs.get(job_id)
            if not job:
                return ([], cursor)
            items = [evt for evt in job.events if evt.seq_no > cursor][: max(1, limit)]
            next_cursor = cursor
            if items:
                next_cursor = items[-1].seq_no
            return (items, next_cursor)

    def _append_event(self, job: RuntimeJob, event_type: str, payload: dict) -> None:
        job.seq_counter += 1
        job.events.append(
            RuntimeEvent(
                event_id=f"evt_{job.job_id}_{job.seq_counter}",
                job_id=job.job_id,
                seq_no=job.seq_counter,
                type=event_type,
                ts=_utcnow(),
                payload=dict(payload or {}),
            )
        )

    @staticmethod
    def _stage_label(stage_code: SyncStageCode) -> str:
        return STAGE_LABEL_RU.get(stage_code, "Выполнение")

    @staticmethod
    def _raw_strategy_stage_to_contract(strategy: str | None, stage: str | None) -> tuple[SyncStageCode, str]:
        strategy_name = str(strategy or "").strip()
        stage_name = str(stage or "").strip()
        if stage_name == "discover_start":
            return (SyncStageCode.DISCOVER_PRODUCTS, STAGE_LABEL_RU[SyncStageCode.DISCOVER_PRODUCTS])
        if stage_name == "discover_done":
            return (SyncStageCode.DISCOVER_DONE, STAGE_LABEL_RU[SyncStageCode.DISCOVER_DONE])
        if stage_name == "fetch_start":
            return (SyncStageCode.FETCH_START, STAGE_LABEL_RU[SyncStageCode.FETCH_START])
        if stage_name == "fetch_progress":
            return (SyncStageCode.FETCH_PROGRESS, STAGE_LABEL_RU[SyncStageCode.FETCH_PROGRESS])
        if stage_name == "fetch_skip":
            return (SyncStageCode.FETCH_SKIP, STAGE_LABEL_RU[SyncStageCode.FETCH_SKIP])
        if stage_name in {"run_done", "done"}:
            return (SyncStageCode.SOURCE_DONE, STAGE_LABEL_RU[SyncStageCode.SOURCE_DONE])
        if stage_name.startswith("live_dom"):
            return (SyncStageCode.DISCOVER_PRODUCTS, "Сканирование витрины (DOM)")
        if stage_name.startswith("export progress"):
            return (SyncStageCode.EXPORT_PRODUCTS, "Экспорт карточек товаров")
        if stage_name.startswith("export done"):
            return (SyncStageCode.EXPORT_PRODUCTS, "Экспорт карточек товаров")
        if stage_name.startswith("export"):
            return (SyncStageCode.EXPORT_PRODUCTS, STAGE_LABEL_RU[SyncStageCode.EXPORT_PRODUCTS])
        if stage_name.startswith("sitemap "):
            return (SyncStageCode.DISCOVER_PRODUCTS, "Сбор ссылок товаров")
        if stage_name.startswith("products.js progress"):
            return (SyncStageCode.DISCOVER_PRODUCTS, "Проверка доступа к карточкам")
        if stage_name.startswith("phase="):
            return (SyncStageCode.STRATEGY_RUN, "Выполнение сценария браузера")
        if strategy_name == "shopify_browser_extension" and stage_name:
            return (SyncStageCode.STRATEGY_RUN, "Выполнение браузерного сценария")
        return (SyncStageCode.STRATEGY_RUN, stage_name or STAGE_LABEL_RU[SyncStageCode.STRATEGY_RUN])

    @staticmethod
    def _to_float(value: object) -> float | None:
        try:
            if value is None:
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _is_coming_soon(tags: list[str]) -> bool:
        for tag in tags:
            normalized = " ".join(str(tag or "").replace("_", " ").replace("-", " ").split()).lower()
            if normalized == "coming soon":
                return True
        return False

    @staticmethod
    def _to_int(value: object) -> int | None:
        try:
            if value is None:
                return None
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _normalize_product_batch_item(item: dict) -> dict:
        product_source_ref = item.get("source_ref") if isinstance(item.get("source_ref"), dict) else {}
        url = str(item.get("url") or "").strip()
        handle = str(item.get("handle") or "").strip()
        external_id = str(product_source_ref.get("external_id") or "").strip() or None
        title = str(item.get("title") or "").strip() or None
        description_html = str(item.get("description_html") or "").strip() or None
        description = str(item.get("description") or "").strip() or None
        designer = str(item.get("designer") or "").strip() or None
        category = str(item.get("category") or "").strip() or None
        tags = BaseProductAdapter._normalize_tags(item.get("tags"))
        gender = ProductGenderService.normalize(item.get("gender"))
        source_weight_grams = SyncOrchestratorService._to_int(item.get("source_weight_grams"))
        orderability_status = str(item.get("orderability_status") or "").strip().lower()
        if not orderability_status:
            orderability_status = "unavailable"
        status_reason = str(item.get("status_reason") or "").strip() or None
        status_reasons_raw = item.get("status_reasons") if isinstance(item.get("status_reasons"), list) else []
        status_reasons = [str(reason).strip().lower() for reason in status_reasons_raw if str(reason).strip()]

        images_raw = item.get("images") if isinstance(item.get("images"), list) else []
        images = [str(image or "").strip() for image in images_raw if str(image or "").strip()]
        dedup_images: list[str] = []
        seen_images: set[str] = set()
        for image_url in images:
            if image_url in seen_images:
                continue
            seen_images.add(image_url)
            dedup_images.append(image_url)

        variants_raw = item.get("variants") if isinstance(item.get("variants"), list) else []
        variants: list[dict] = []
        for variant in variants_raw:
            if not isinstance(variant, dict):
                continue
            v_price = SyncOrchestratorService._to_float(variant.get("price_amount"))
            source_variant_id = str(variant.get("id") or "").strip() or None
            source_variant_sku = str(variant.get("sku") or "").strip() or None
            normalized_variant = {
                "title": str(variant.get("title") or "").strip() or None,
                "price": v_price,
                "currency": str(variant.get("currency_code") or "").strip().upper() or None,
                "available": bool(variant.get("available", True)),
                "source_ref": {
                    "id": source_variant_id,
                    "sku": source_variant_sku,
                },
            }
            for optional_key in ("option1", "option2", "option3"):
                if optional_key in variant:
                    normalized_variant[optional_key] = str(variant.get(optional_key) or "").strip() or None
            compare_at_price = SyncOrchestratorService._to_float(variant.get("compare_at_price_amount"))
            if compare_at_price is not None:
                normalized_variant["compare_at_price"] = compare_at_price
            variants.append(normalized_variant)
        # Coming soon is a storefront tag, not a stock signal. Shopify still
        # marks those variants unavailable, which would hide a priced product
        # as sold out. A missing or zero price stays unavailable.
        if SyncOrchestratorService._is_coming_soon(tags):
            for variant in variants:
                price = variant.get("price")
                if isinstance(price, (int, float)) and price > 0:
                    variant["available"] = True
        available_variants = [v for v in variants if bool(v.get("available", False))]
        if variants and orderability_status == "orderable" and not available_variants:
            orderability_status = "sold_out"
        elif variants and orderability_status == "sold_out" and available_variants:
            orderability_status = "orderable"

        payload = {
            "url": url or None,
            "source_ref": {
                "external_id": external_id,
            },
            "handle": handle or None,
            "title": title,
            "description": description,
            "description_html": description_html,
            "published_at": str(item.get("published_at") or "").strip() or None,
            "designer": designer,
            "category": category,
            "tags": tags,
            "gender": gender,
            "source_weight_grams": source_weight_grams,
            "orderability_status": orderability_status,
            "status_reason": status_reason,
            "status_reasons": status_reasons,
            "images": dedup_images,
            "buyer_total_price": SyncOrchestratorService._to_float(item.get("buyer_total_price_amount")),
            "buyer_service_fee": SyncOrchestratorService._to_float(item.get("buyer_service_fee_amount")),
            "variants": variants,
        }
        return payload

    def _build_product_batch_items(self, *, valid_products: list[dict], unavailable_products: list[dict]) -> list[dict]:
        out: list[dict] = []
        for raw in valid_products:
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            item.setdefault("orderability_status", "orderable")
            normalized = self._normalize_product_batch_item(item)
            if not normalized.get("url"):
                continue
            out.append(normalized)
        for raw in unavailable_products:
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            item.setdefault("orderability_status", "unavailable")
            normalized = self._normalize_product_batch_item(item)
            if not normalized.get("url"):
                continue
            out.append(normalized)
        return out

    @staticmethod
    def _build_report_error_payload(report: SourceRunReport) -> dict:
        status = str(report.status.value).strip().lower()
        report_errors = [str(item).strip() for item in (report.errors or []) if str(item).strip()]
        attempt_errors = [
            {
                "strategy": str(attempt.strategy).strip(),
                "error": str(attempt.error).strip(),
            }
            for attempt in (report.attempts or [])
            if getattr(attempt, "error", None) and str(attempt.error).strip()
        ]
        if not report_errors and not attempt_errors and status not in {"failed", "skipped"}:
            return {}

        error_message = None
        if attempt_errors:
            error_message = str(attempt_errors[-1]["error"]).strip() or None
        if error_message is None and report_errors:
            error_message = report_errors[-1]
        if error_message is None and status == "failed":
            error_message = "source run failed without reported error"

        if status == "skipped":
            # Источник пропущен без ошибки: предупреждение, а не сбой.
            return {
                "error_code": "source_password_required",
                "error_message": error_message or "source_password_required",
                "error": {
                    "status": status,
                    "report_errors": report_errors,
                    "attempt_errors": attempt_errors,
                },
            }

        return {
            "error_code": "source_failed" if status == "failed" else "source_report_error",
            "error_message": error_message,
            "error": {
                "status": status,
                "report_errors": report_errors,
                "attempt_errors": attempt_errors,
            },
        }

    @staticmethod
    def _build_exception_error_payload(exc: Exception) -> dict:
        message = str(exc).strip() or exc.__class__.__name__
        return {
            "error_code": exc.__class__.__name__,
            "error_message": message,
            "error": {
                "type": exc.__class__.__name__,
                "message": message,
            },
        }

    def _execute(self, job_id: str, runner: Callable[..., SourceRunReport]) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            if job.cancel_requested:
                job.status = "canceled"
                job.finished_at = _utcnow()
                if self._active_job_id == job.job_id:
                    self._active_job_id = None
                self._append_event(job, "job_canceled", {"reason": "canceled_before_start"})
                return
            job.status = "running"
            job.started_at = _utcnow()
            self._append_event(job, "job_started", {"total_sources": len(job.source_keys)})

        max_source_requeues = 1
        source_attempts: dict[str, int] = {}
        pending_sources: list[str] = list(job.source_keys)
        failed_sources = 0
        skipped_sources = 0
        succeeded_sources = 0

        while pending_sources:
            source_key = pending_sources.pop(0)
            source_attempt = source_attempts.get(source_key, 0) + 1
            source_attempts[source_key] = source_attempt
            with self._lock:
                job = self._jobs[job_id]
                if job.cancel_requested:
                    job.status = "canceled"
                    job.finished_at = _utcnow()
                    self._append_event(job, "job_canceled", {"reason": "cancel_requested"})
                    if self._active_job_id == job.job_id:
                        self._active_job_id = None
                    return
                source_index = min(len(job.source_keys), max(job.processed_sources + 1, 1))
                job.current_source_key = source_key
                progress_percent = 0.0
                total = max(1, len(job.source_keys))
                if total > 0:
                    progress_percent = ((max(job.processed_sources, 0)) / total) * 100.0
                self._append_event(
                    job,
                    "source_started",
                    {
                        "source_key": source_key,
                        "source_index": source_index,
                        "total_sources": len(job.source_keys),
                        "attempt": source_attempt,
                        "stage_code": SyncStageCode.SOURCE_PREPARE.value,
                        "stage_label": self._stage_label(SyncStageCode.SOURCE_PREPARE),
                        "progress_percent": round(max(job.progress_percent, progress_percent), 2),
                    },
                )

            progress_run_id = f"sync:{job.job_id}:{source_key}:{source_index}:try{source_attempt}"
            candidate_urls = list(job.source_candidate_urls.get(source_key, []))

            def _on_strategy_progress(event_payload: dict) -> None:
                event_type = str(event_payload.get("type") or "").strip()
                if event_type != "progress":
                    return
                strategy = str(event_payload.get("strategy") or "").strip()
                fields = event_payload.get("fields") if isinstance(event_payload.get("fields"), dict) else {}
                raw_stage = str(fields.get("stage") or "").strip() or "progress"
                stage_code, stage_label = self._raw_strategy_stage_to_contract(strategy=strategy, stage=raw_stage)
                strategy_percent: float | None = None
                pct_value = self._to_float(fields.get("pct"))
                if pct_value is None:
                    pct_value = self._to_float(fields.get("percent"))
                if pct_value is not None:
                    strategy_percent = max(0.0, min(100.0, pct_value))
                if strategy_percent is None:
                    processed_text = str(fields.get("processed") or "").strip()
                    if "/" in processed_text:
                        try:
                            left, right = processed_text.split("/", 1)
                            done = float(left.strip())
                            total_items = float(right.strip())
                            if total_items > 0:
                                strategy_percent = max(0.0, min(100.0, (done / total_items) * 100.0))
                        except Exception:
                            strategy_percent = None
                with self._lock:
                    live_job = self._jobs.get(job_id)
                    if not live_job or live_job.status not in {"running", "queued"}:
                        return
                    stage_text = stage_label
                    total = max(1, len(live_job.source_keys))
                    source_completed_base = ((max(live_job.processed_sources, 0)) / total) * 100.0
                    source_share = 100.0 / total
                    stage_share = (strategy_percent or 0.0) / 100.0
                    progress_percent = source_completed_base + (source_share * stage_share)
                    progress_percent = max(0.0, min(100.0, progress_percent))
                    # Global progress must be monotonic for UI: strategy internal stage
                    # can reset (for example second pass), but overall job progress must not decrease.
                    progress_percent = max(float(live_job.progress_percent or 0.0), progress_percent)
                    if strategy_percent is not None:
                        stage_text = f"{stage_text} | {int(round(strategy_percent))}%"
                    live_job.progress_percent = progress_percent
                    self._append_event(
                        live_job,
                        "source_progress",
                        {
                            "source_key": source_key,
                            "source_index": source_index,
                            "total_sources": len(live_job.source_keys),
                            "strategy": strategy,
                            "stage": raw_stage,
                            "stage_code": stage_code.value,
                            "stage_label": stage_label,
                            "products_applied": live_job.products_applied,
                            "failed_products": live_job.failed_products,
                            "fields": fields,
                            "progress_percent": round(progress_percent, 2),
                        },
                    )

            subscribe_run_events(progress_run_id, _on_strategy_progress)

            def _should_cancel() -> bool:
                with self._lock:
                    live = self._jobs.get(job_id)
                    return bool(live and live.cancel_requested)

            try:
                report = runner(source_key, job.dry_run, progress_run_id, candidate_urls, _should_cancel)
                with self._lock:
                    cancel_after_run = bool(self._jobs[job_id].cancel_requested)
                valid_products = [] if cancel_after_run else list(report.valid_products or [])
                unavailable_products = [] if cancel_after_run else list(report.unavailable_products or [])
                all_products = self._build_product_batch_items(
                    valid_products=valid_products,
                    unavailable_products=unavailable_products,
                )
                strategy = None
                stage = "source_done"
                if report.attempts:
                    strategy = report.attempts[-1].strategy
                if str(report.status.value).lower() == "failed":
                    stage = "failed"
                stage_code = SyncStageCode.SOURCE_DONE if stage == "source_done" else SyncStageCode.SOURCE_FAILED
                status_value = str(report.status.value).lower()
                should_requeue = status_value == "failed" and source_attempt <= max_source_requeues
                error_payload = self._build_report_error_payload(report)

                if cancel_after_run:
                    # Canceled mid-source: drop the partial batch; the loop tail
                    # emits job_canceled and stops the remaining sources.
                    break

                with self._lock:
                    job = self._jobs[job_id]
                    job.products_applied += len(valid_products)
                    job.failed_products += len(unavailable_products)
                    job.products_seen = job.products_applied + job.failed_products
                    if should_requeue:
                        self._append_event(
                            job,
                            "source_progress",
                            {
                                "source_key": source_key,
                                "source_index": source_index,
                                "total_sources": len(job.source_keys),
                                "strategy": strategy,
                                "stage": "source_requeued",
                                "stage_code": SyncStageCode.SOURCE_PREPARE.value,
                                "stage_label": "Временная ошибка, повтор в конце очереди",
                                "attempt": source_attempt,
                                "max_attempts": max_source_requeues + 1,
                                "products_applied": job.products_applied,
                                "failed_products": job.failed_products,
                                "progress_percent": round(job.progress_percent, 2),
                            },
                        )
                    else:
                        job.processed_sources = min(len(job.source_keys), job.processed_sources + 1)
                        completed_sources_progress = max(0.0, min(100.0, (job.processed_sources / max(1, len(job.source_keys))) * 100.0))
                        job.progress_percent = max(float(job.progress_percent or 0.0), completed_sources_progress)
                        self._append_event(
                            job,
                            "source_progress",
                            {
                                "source_key": source_key,
                                "source_index": source_index,
                                "total_sources": len(job.source_keys),
                                "strategy": strategy,
                                "stage": stage,
                                "stage_code": stage_code.value,
                                "stage_label": self._stage_label(stage_code),
                                "products_applied": job.products_applied,
                                "failed_products": job.failed_products,
                                "progress_percent": round(job.progress_percent, 2),
                            },
                        )
                        self._append_event(
                            job,
                            "product_batch",
                            {
                                "batch_id": f"batch_{source_key}_{source_index}_try{source_attempt}",
                                "source_key": source_key,
                                "strategy": strategy,
                                "stage": stage,
                                "reconcile_missing": bool(report.reconcile_missing),
                                "items": all_products,
                            },
                        )
                        self._append_event(
                            job,
                            "source_finished",
                            {
                                "source_key": source_key,
                                "status": str(report.status.value),
                                "strategy": strategy,
                                "stage": stage,
                                "stage_code": stage_code.value,
                                "stage_label": self._stage_label(stage_code),
                                "valid_products": len(valid_products),
                                "unavailable_products": len(unavailable_products),
                                "issue_counts": dict(report.aggregated_status_reasons or {}),
                                "attempt": source_attempt,
                            },
                        )
                        if error_payload:
                            job.events[-1].payload.update(error_payload)
                if should_requeue:
                    pending_sources.append(source_key)
                elif status_value == "failed":
                    failed_sources += 1
                elif status_value == "skipped":
                    # Источник пропущен без ошибки (например, витрина под
                    # паролем): задание из-за него провалиться не должно.
                    skipped_sources += 1
                else:
                    succeeded_sources += 1
            except Exception as exc:  # noqa: BLE001
                should_requeue = source_attempt <= max_source_requeues
                error_payload = self._build_exception_error_payload(exc)
                with self._lock:
                    job = self._jobs[job_id]
                    job.failed_products += 1
                    job.products_seen = job.products_applied + job.failed_products
                    if should_requeue:
                        self._append_event(
                            job,
                            "source_progress",
                            {
                                "source_key": source_key,
                                "source_index": source_index,
                                "total_sources": len(job.source_keys),
                                "stage": "source_requeued",
                                "stage_code": SyncStageCode.SOURCE_PREPARE.value,
                                "stage_label": "Временная ошибка, повтор в конце очереди",
                                "attempt": source_attempt,
                                "max_attempts": max_source_requeues + 1,
                                "error": str(exc),
                                "progress_percent": round(job.progress_percent, 2),
                            },
                        )
                    else:
                        job.processed_sources = min(len(job.source_keys), job.processed_sources + 1)
                        completed_sources_progress = max(0.0, min(100.0, (job.processed_sources / max(1, len(job.source_keys))) * 100.0))
                        job.progress_percent = max(float(job.progress_percent or 0.0), completed_sources_progress)
                        self._append_event(
                            job,
                            "source_finished",
                            {
                                "source_key": source_key,
                                "status": "failed",
                                "stage": "failed",
                                "stage_code": SyncStageCode.SOURCE_FAILED.value,
                                "stage_label": self._stage_label(SyncStageCode.SOURCE_FAILED),
                                "attempt": source_attempt,
                            },
                        )
                        job.events[-1].payload.update(error_payload)
                if should_requeue:
                    pending_sources.append(source_key)
                else:
                    failed_sources += 1
            finally:
                unsubscribe_run_events(progress_run_id, _on_strategy_progress)

        with self._lock:
            job = self._jobs[job_id]
            if job.cancel_requested:
                job.status = "canceled"
                self._append_event(
                    job,
                    "job_canceled",
                    {"reason": "cancel_requested", "stage_code": SyncStageCode.JOB_CANCELED.value, "stage_label": self._stage_label(SyncStageCode.JOB_CANCELED)},
                )
            elif failed_sources > 0 and succeeded_sources == 0:
                # Ни один источник не обновился — это действительно провал.
                job.status = "failed"
                self._append_event(
                    job,
                    "job_failed",
                    {"failed_sources": failed_sources, "stage_code": SyncStageCode.JOB_FAILED.value, "stage_label": self._stage_label(SyncStageCode.JOB_FAILED)},
                )
            else:
                # Часть источников не обновилась, но остальные отработали:
                # запуск не считается упавшим, причины по источникам видит
                # администратор в итогах синхронизации.
                job.status = "completed"
                self._append_event(
                    job,
                    "job_finished",
                    {
                        "stage_code": SyncStageCode.JOB_DONE.value,
                        "stage_label": self._stage_label(SyncStageCode.JOB_DONE),
                        "skipped_sources": skipped_sources,
                        "failed_sources": failed_sources,
                    },
                )
            job.finished_at = _utcnow()
            if self._active_job_id == job.job_id:
                self._active_job_id = None
            self._prune_locked(job.finished_at)
