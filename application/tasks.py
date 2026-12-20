"""Task orchestration and persistence helpers."""
from __future__ import annotations

import json
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from sqlmodel import Session, select, func

from core.account_graph import (
    load_account_graphs,
    patch_account_graph,
    recover_lifecycle_status_for_valid_account,
)
from core.base_platform import AccountStatus, RegisterConfig
from core.datetime_utils import format_local_clock, serialize_datetime
from core.db import AccountModel, TaskEventModel, TaskLog, TaskModel, engine, save_account
from core.platform_accounts import build_platform_account
from core.registry import get
from infrastructure.platform_runtime import PlatformRuntime
from platforms.lingya_qq.cookies import LINGYA_QQ_COOKIE_NAMES

TASK_TYPE_REGISTER = "register"
TASK_TYPE_ACCOUNT_CHECK = "account_check"
TASK_TYPE_ACCOUNT_CHECK_ALL = "account_check_all"
TASK_TYPE_PLATFORM_ACTION = "platform_action"

TASK_STATUS_PENDING = "pending"
TASK_STATUS_CLAIMED = "claimed"
TASK_STATUS_RUNNING = "running"
TASK_STATUS_SUCCEEDED = "succeeded"
TASK_STATUS_FAILED = "failed"
TASK_STATUS_INTERRUPTED = "interrupted"
TASK_STATUS_CANCEL_REQUESTED = "cancel_requested"
TASK_STATUS_CANCELLED = "cancelled"

TERMINAL_TASK_STATUSES = {
    TASK_STATUS_SUCCEEDED,
    TASK_STATUS_FAILED,
    TASK_STATUS_INTERRUPTED,
    TASK_STATUS_CANCELLED,
}
ACTIVE_TASK_STATUSES = {
    TASK_STATUS_CLAIMED,
    TASK_STATUS_RUNNING,
    TASK_STATUS_CANCEL_REQUESTED,
}
ACTIVE_ACCOUNT_CHECK_LIFECYCLE_STATUSES = {"registered", "trial", "subscribed"}
LINGYA_STATUS_LABELS = {
    "signed": "已签到",
    "already_signed": "今日已签到",
    "not_available": "不可用",
    "panel_unavailable": "签到面板不可用",
    "disabled": "已关闭",
    "skipped": "已跳过",
    "succeeded": "成功",
    "failed": "失败",
}
LINGYA_POST_PUBLISH_QUOTA_DELAY_SECONDS = 10

_task_locks: dict[str, threading.Lock] = {}
_task_locks_guard = threading.Lock()
_register_task_create_lock = threading.Lock()


def _lingya_status_label(value: Any) -> str:
    text = str(value or "").strip()
    return LINGYA_STATUS_LABELS.get(text, text)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _utcnow_iso() -> str:
    return _utcnow().isoformat().replace("+00:00", "Z")


def _serialize_datetime(value: datetime | None) -> str | None:
    return serialize_datetime(value)


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return _serialize_datetime(value)
    raise TypeError(f"Object of type {value.__class__.__name__} is not JSON serializable")


def _dump_json(data: Any) -> str:
    return json.dumps(data or {}, ensure_ascii=False, default=_json_default)


def _task_lock(task_id: str) -> threading.Lock:
    with _task_locks_guard:
        lock = _task_locks.get(task_id)
        if lock is None:
            lock = threading.Lock()
            _task_locks[task_id] = lock
        return lock


def _mutate_task(task_id: str, fn: Callable[[TaskModel], None]) -> Optional[TaskModel]:
    with _task_lock(task_id):
        with Session(engine) as session:
            task = session.get(TaskModel, task_id)
            if not task:
                return None
            fn(task)
            task.updated_at = _utcnow()
            session.add(task)
            session.commit()
            session.refresh(task)
            return task


def _save_task_log(platform: str, email: str, status: str, error: str = "", detail: dict | None = None) -> None:
    with Session(engine) as session:
        log = TaskLog(
            platform=platform,
            email=email,
            status=status,
            error=error,
            detail_json=_dump_json(detail or {}),
        )
        session.add(log)
        session.commit()


def _task_result_seed(result: dict[str, Any] | None = None) -> dict[str, Any]:
    base = {"errors": [], "cashier_urls": [], "data": None}
    if result:
        base.update(result)
    return base


def _task_account_keys(task_type: str, payload: dict[str, Any]) -> list[str]:
    if task_type in {TASK_TYPE_ACCOUNT_CHECK, TASK_TYPE_PLATFORM_ACTION}:
        account_id = int(payload.get("account_id", 0) or 0)
        if account_id > 0:
            return [f"account:{account_id}"]
    return []


def serialize_task(task: TaskModel) -> dict[str, Any]:
    result = task.get_result()
    progress_total = int(task.progress_total or 0)
    progress_current = int(task.progress_current or 0)
    return {
        "id": task.id,
        "task_id": task.id,
        "type": task.type,
        "platform": task.platform,
        "status": task.status,
        "terminal": task.status in TERMINAL_TASK_STATUSES,
        "cancellable": task.status in {TASK_STATUS_PENDING, TASK_STATUS_CLAIMED, TASK_STATUS_RUNNING, TASK_STATUS_CANCEL_REQUESTED},
        "progress": f"{progress_current}/{progress_total}" if progress_total else "0/0",
        "progress_detail": {
            "current": progress_current,
            "total": progress_total,
            "label": f"{progress_current}/{progress_total}" if progress_total else "0/0",
        },
        "success": int(task.success_count or 0),
        "error_count": int(task.error_count or 0),
        "errors": list(result.get("errors", [])),
        "cashier_urls": list(result.get("cashier_urls", [])),
        "data": result.get("data"),
        "result": result,
        "error": task.error,
        "created_at": _serialize_datetime(task.created_at),
        "started_at": _serialize_datetime(task.started_at),
        "finished_at": _serialize_datetime(task.finished_at),
        "updated_at": _serialize_datetime(task.updated_at),
    }


def serialize_event(event: TaskEventModel) -> dict[str, Any]:
    return {
        "id": event.id,
        "task_id": event.task_id,
        "type": event.type,
        "level": event.level,
        "message": event.message,
        "line": f"[{format_local_clock(event.created_at)}] {event.message}",
        "detail": event.get_detail(),
        "created_at": _serialize_datetime(event.created_at),
    }


def create_task(
    *,
    task_type: str,
    platform: str,
    payload: dict[str, Any],
    progress_total: int = 1,
    result_seed: dict[str, Any] | None = None,
) -> dict[str, Any]:
    task_id = f"task_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
    task = TaskModel(
        id=task_id,
        type=task_type,
        platform=platform,
        status=TASK_STATUS_PENDING,
        payload_json=_dump_json(payload),
        result_json=_dump_json(_task_result_seed(result_seed)),
        progress_current=0,
        progress_total=max(int(progress_total or 0), 0),
    )
    with Session(engine) as session:
        session.add(task)
        session.commit()
        session.refresh(task)
    append_task_event(task.id, f"任务已创建: {task_type}", event_type="state")
    return serialize_task(task)


def create_register_task(payload: dict[str, Any]) -> dict[str, Any]:
    count = max(int(payload.get("count", 1) or 1), 1)
    platform = str(payload.get("platform", "")).strip()
    deduplicate_active = _bool_config(payload.get("deduplicate_active"), False)

    with _register_task_create_lock:
        if deduplicate_active:
            with Session(engine) as session:
                existing = session.exec(
                    select(TaskModel)
                    .where(TaskModel.type == TASK_TYPE_REGISTER)
                    .where(TaskModel.platform == platform)
                    .where(
                        TaskModel.status.in_(
                            {
                                TASK_STATUS_PENDING,
                                TASK_STATUS_CLAIMED,
                                TASK_STATUS_RUNNING,
                                TASK_STATUS_CANCEL_REQUESTED,
                            }
                        )
                    )
                    .order_by(TaskModel.created_at.desc())
                ).first()
                if existing:
                    task = serialize_task(existing)
                    task["deduplicated"] = True
                    return task

        task = create_task(
            task_type=TASK_TYPE_REGISTER,
            platform=platform,
            payload=payload,
            progress_total=count,
        )
        task["deduplicated"] = False
        return task


def create_account_check_task(account_id: int) -> dict[str, Any]:
    platform = ""
    with Session(engine) as session:
        model = session.get(AccountModel, account_id)
        if model:
            platform = model.platform
    return create_task(
        task_type=TASK_TYPE_ACCOUNT_CHECK,
        platform=platform,
        payload={"account_id": int(account_id)},
        progress_total=1,
    )


def create_account_check_all_task(platform: str = "", limit: int = 50) -> dict[str, Any]:
    return create_task(
        task_type=TASK_TYPE_ACCOUNT_CHECK_ALL,
        platform=platform,
        payload={"platform": platform, "limit": int(limit or 50)},
        progress_total=max(int(limit or 50), 1),
    )


def create_platform_action_task(payload: dict[str, Any]) -> dict[str, Any]:
    return create_task(
        task_type=TASK_TYPE_PLATFORM_ACTION,
        platform=str(payload.get("platform", "")),
        payload=payload,
        progress_total=1,
    )


def get_task(task_id: str) -> Optional[dict[str, Any]]:
    with Session(engine) as session:
        task = session.get(TaskModel, task_id)
        return serialize_task(task) if task else None


def list_tasks(*, platform: str = "", status: str = "", page: int = 1, page_size: int = 50) -> dict[str, Any]:
    page = max(page, 1)
    page_size = min(max(page_size, 1), 200)
    with Session(engine) as session:
        q = select(TaskModel)
        total_q = select(func.count()).select_from(TaskModel)
        if platform:
            q = q.where(TaskModel.platform == platform)
            total_q = total_q.where(TaskModel.platform == platform)
        if status:
            q = q.where(TaskModel.status == status)
            total_q = total_q.where(TaskModel.status == status)
        q = q.order_by(TaskModel.created_at.desc())
        total = int(session.exec(total_q).one() or 0)
        items = session.exec(q.offset((page - 1) * page_size).limit(page_size)).all()
    return {"total": total, "page": page, "items": [serialize_task(item) for item in items]}


def list_task_events(task_id: str, *, since: int = 0, limit: int = 200) -> list[dict[str, Any]]:
    limit = min(max(limit, 1), 500)
    with Session(engine) as session:
        q = (
            select(TaskEventModel)
            .where(TaskEventModel.task_id == task_id)
            .where(TaskEventModel.id > since)
            .order_by(TaskEventModel.id)
            .limit(limit)
        )
        items = session.exec(q).all()
    return [serialize_event(item) for item in items]


def append_task_event(task_id: str, message: str, *, event_type: str = "log", level: str = "info", detail: dict | None = None) -> dict[str, Any]:
    with Session(engine) as session:
        event = TaskEventModel(
            task_id=task_id,
            type=event_type,
            level=level,
            message=message,
            detail_json=_dump_json(detail or {}),
        )
        session.add(event)
        session.commit()
        session.refresh(event)
    return serialize_event(event)


def mark_incomplete_tasks_interrupted() -> None:
    with Session(engine) as session:
        tasks = session.exec(
            select(TaskModel).where(TaskModel.status.in_(list(ACTIVE_TASK_STATUSES)))
        ).all()
        for task in tasks:
            task.status = TASK_STATUS_INTERRUPTED
            task.error = task.error or "任务在服务重启后被中断"
            task.finished_at = _utcnow()
            task.updated_at = _utcnow()
            session.add(task)
        session.commit()
    for task in tasks:
        append_task_event(
            task.id,
            "任务在服务重启后被标记为中断",
            event_type="state",
            level="warning",
        )


def recover_orphaned_claimed_tasks(active_task_ids: set[str]) -> int:
    """Return claimed tasks to the queue when the dispatcher lost their worker."""
    active_task_ids = set(active_task_ids or set())
    with Session(engine) as session:
        tasks = session.exec(
            select(TaskModel).where(TaskModel.status == TASK_STATUS_CLAIMED)
        ).all()
        recovered: list[str] = []
        for task in tasks:
            if task.id in active_task_ids:
                continue
            task.status = TASK_STATUS_PENDING
            task.started_at = None
            task.updated_at = _utcnow()
            session.add(task)
            recovered.append(task.id)
        session.commit()
    for task_id in recovered:
        append_task_event(
            task_id,
            "任务调度器恢复了未启动的排队任务",
            event_type="state",
            level="warning",
        )
    return len(recovered)


def delete_task(task_id: str, *, force: bool = False) -> Optional[dict[str, Any]]:
    """删除单个任务及其事件。运行中任务默认拒绝，force=True 时强删（卡死任务清理）；
    强删后工作线程的后续状态写入会因任务不存在而安全跳过。"""
    with Session(engine) as session:
        task = session.get(TaskModel, task_id)
        if not task:
            return None
        if task.status in ACTIVE_TASK_STATUSES and not force:
            raise ValueError("任务进行中，请先取消或使用强制删除")
        events = session.exec(
            select(TaskEventModel).where(TaskEventModel.task_id == task_id)
        ).all()
        for event in events:
            session.delete(event)
        session.delete(task)
        session.commit()
    return {"id": task_id, "deleted": True, "events_deleted": len(events)}


def clear_tasks(scope: str = "finished") -> dict[str, Any]:
    """清空任务：finished=仅终态任务；all=全部（含进行中/卡死，强删）。"""
    scope = str(scope or "finished").strip().lower()
    if scope not in {"finished", "all"}:
        raise ValueError("scope 只能是 finished 或 all")
    with Session(engine) as session:
        q = select(TaskModel)
        if scope == "finished":
            q = q.where(TaskModel.status.in_(list(TERMINAL_TASK_STATUSES)))
        tasks = session.exec(q).all()
        ids = [task.id for task in tasks]
        events_deleted = 0
        for task_id in ids:
            events = session.exec(
                select(TaskEventModel).where(TaskEventModel.task_id == task_id)
            ).all()
            events_deleted += len(events)
            for event in events:
                session.delete(event)
        for task in tasks:
            session.delete(task)
        session.commit()
    return {"scope": scope, "deleted": len(ids), "events_deleted": events_deleted}


def request_cancel(task_id: str) -> Optional[dict[str, Any]]:
    task = _mutate_task(
        task_id,
        lambda model: _request_cancel_mutation(model),
    )
    if not task:
        return None
    append_task_event(task_id, "已请求取消任务", event_type="state", level="warning")
    return serialize_task(task)


def _request_cancel_mutation(task: TaskModel) -> None:
    if task.status in TERMINAL_TASK_STATUSES:
        return
    if task.status == TASK_STATUS_PENDING:
        task.status = TASK_STATUS_CANCELLED
        task.finished_at = _utcnow()
        task.error = task.error or "任务在开始前被取消"
    else:
        task.status = TASK_STATUS_CANCEL_REQUESTED


def claim_next_runnable_task(
    *,
    running_platform_counts: dict[str, int] | None = None,
    busy_account_keys: set[str] | None = None,
    max_parallel_per_platform: int = 1,
) -> Optional[dict[str, Any]]:
    running_platform_counts = dict(running_platform_counts or {})
    busy_account_keys = set(busy_account_keys or set())
    with Session(engine) as session:
        tasks = session.exec(
            select(TaskModel)
            .where(TaskModel.status == TASK_STATUS_PENDING)
            .order_by(TaskModel.created_at)
        ).all()
        for task in tasks:
            payload = task.get_payload()
            platform = task.platform or str(payload.get("platform", "") or "")
            account_keys = _task_account_keys(task.type, payload)
            if platform and running_platform_counts.get(platform, 0) >= max_parallel_per_platform:
                continue
            if account_keys and busy_account_keys.intersection(account_keys):
                continue
            task.status = TASK_STATUS_CLAIMED
            task.started_at = task.started_at or _utcnow()
            task.updated_at = _utcnow()
            session.add(task)
            session.commit()
            return {"id": task.id, "platform": platform, "account_keys": account_keys}
    return None


class TaskLogger:
    def __init__(self, task_id: str):
        self.task_id = task_id

    def log(self, message: str, *, level: str = "info", event_type: str = "log", detail: dict | None = None) -> None:
        append_task_event(
            self.task_id,
            message,
            event_type=event_type,
            level=level,
            detail=detail,
        )
        print(f"[task:{self.task_id}] {message}")

    def mark_running(self) -> None:
        def _update(task: TaskModel) -> None:
            task.status = TASK_STATUS_RUNNING
            task.started_at = task.started_at or _utcnow()

        _mutate_task(self.task_id, _update)
        self.log("任务已开始执行", event_type="state")

    def is_cancel_requested(self) -> bool:
        with Session(engine) as session:
            task = session.get(TaskModel, self.task_id)
            return bool(task and task.status == TASK_STATUS_CANCEL_REQUESTED)

    def set_progress(self, current: int, total: Optional[int] = None) -> None:
        current = max(int(current), 0)

        def _update(task: TaskModel) -> None:
            task.progress_current = current
            if total is not None:
                task.progress_total = max(int(total), 0)

        _mutate_task(self.task_id, _update)

    def record_success(self) -> None:
        def _update(task: TaskModel) -> None:
            task.success_count += 1

        _mutate_task(self.task_id, _update)

    def record_error(self, error: str) -> None:
        def _update(task: TaskModel) -> None:
            task.error_count += 1
            result = task.get_result()
            errors = list(result.get("errors", []))
            errors.append(error)
            result["errors"] = errors
            task.set_result(result)

        _mutate_task(self.task_id, _update)

    def add_cashier_url(self, url: str) -> None:
        def _update(task: TaskModel) -> None:
            result = task.get_result()
            urls = list(result.get("cashier_urls", []))
            urls.append(url)
            result["cashier_urls"] = urls
            task.set_result(result)

        _mutate_task(self.task_id, _update)

    def set_result_data(self, data: Any) -> None:
        def _update(task: TaskModel) -> None:
            result = task.get_result()
            result["data"] = data
            task.set_result(result)

        _mutate_task(self.task_id, _update)

    def finish(self, status: str, *, error: str = "") -> None:
        def _update(task: TaskModel) -> None:
            task.status = status
            task.finished_at = _utcnow()
            if error:
                task.error = error

        _mutate_task(self.task_id, _update)
        event_level = "error" if status == TASK_STATUS_FAILED else ("warning" if status in {TASK_STATUS_INTERRUPTED, TASK_STATUS_CANCELLED} else "info")
        self.log(
            f"任务结束: {status}",
            level=event_level,
            event_type="state",
            detail={"status": status, "error": error},
        )


def _auto_push_any2api(task_logger: TaskLogger, account) -> None:
    """注册成功后自动推送账号到 Any2API（如果已配置）。"""
    try:
        from core.any2api_sync import push_account_to_any2api
        push_account_to_any2api(account, log_fn=task_logger.log)
    except Exception as exc:
        task_logger.log(f"  [Any2API] 自动推送异常: {exc}", level="warning")


def _auto_sync_lingya2api(task_logger: TaskLogger, account) -> None:
    if getattr(account, "platform", "") != "lingya_qq":
        return
    try:
        from core.lingya2api_sync import sync_account_to_lingya2api

        result = sync_account_to_lingya2api(account, log_fn=task_logger.log)
        if result:
            task_logger.log("  [Lingya2API] LingYaQQ account synced")
        else:
            task_logger.log("  [Lingya2API] auto sync skipped or failed; check lingya2api_url/API key and previous warning logs", level="warning")
    except Exception as exc:
        task_logger.log(f"  [Lingya2API] auto sync error: {exc}", level="warning")


def _auto_sync_higg2api(task_logger: TaskLogger, account) -> None:
    if getattr(account, "platform", "") != "higg":
        return
    try:
        from core.higg2api_sync import is_higg2api_configured, sync_account_to_higg2api

        result = sync_account_to_higg2api(account, log_fn=task_logger.log)
        if result:
            task_logger.log("  [Higg2API] Higgsfield account synced")
        elif is_higg2api_configured():
            task_logger.log(
                "  [Higg2API] auto sync skipped or failed; check higg2api_url/API key and previous warning logs",
                level="warning",
            )
    except Exception as exc:
        task_logger.log(f"  [Higg2API] auto sync error: {exc}", level="warning")


def _auto_sync_freebeat2api(task_logger: TaskLogger, account) -> None:
    if getattr(account, "platform", "") != "freebeat":
        return
    try:
        from core.freebeat2api_sync import is_freebeat2api_configured, sync_account_to_freebeat2api

        result = sync_account_to_freebeat2api(
            account,
            log_fn=task_logger.log,
            heartbeat=True,
            balance=True,
            sign_in=_freebeat_has_sign_in_state(account),
        )
        if result:
            task_logger.log("  [Freebeat2API] Freebeat account synced")
        elif is_freebeat2api_configured():
            task_logger.log(
                "  [Freebeat2API] auto sync skipped or failed; check freebeat2api_url/API key and previous warning logs",
                level="warning",
            )
    except Exception as exc:
        task_logger.log(f"  [Freebeat2API] auto sync error: {exc}", level="warning")


def _auto_sync_quickframe2api(task_logger: TaskLogger, account) -> None:
    if getattr(account, "platform", "") != "quickframe":
        return
    try:
        from core.quickframe2api_sync import is_quickframe2api_configured, sync_account_to_quickframe2api

        result = sync_account_to_quickframe2api(
            account,
            log_fn=task_logger.log,
            heartbeat=True,
            check=True,
        )
        if result:
            task_logger.log("  [QuickFrame2API] QuickFrame account synced")
        elif is_quickframe2api_configured():
            task_logger.log(
                "  [QuickFrame2API] auto sync skipped or failed; check quickframe2api_url/API key and previous warning logs",
                level="warning",
            )
    except Exception as exc:
        task_logger.log(f"  [QuickFrame2API] auto sync error: {exc}", level="warning")


def _auto_sync_imgs2api(task_logger: TaskLogger, account) -> None:
    if getattr(account, "platform", "") != "imgs_weryai":
        return
    try:
        from core.imgs2api_sync import (
            is_imgs2api_auto_sync_after_register_enabled,
            is_imgs2api_configured,
            sync_account_to_imgs2api,
        )

        if not is_imgs2api_auto_sync_after_register_enabled():
            task_logger.log("  [Imgs2API] auto sync disabled by imgs2api_auto_sync_after_register=false")
            return

        result = sync_account_to_imgs2api(
            account,
            log_fn=task_logger.log,
            heartbeat=True,
            balance=True,
            check=True,
        )
        if result:
            task_logger.log("  [Imgs2API] ImgsWeryai account synced")
        elif is_imgs2api_configured():
            task_logger.log(
                "  [Imgs2API] auto sync skipped or failed; check imgs2api_url/API key and previous warning logs",
                level="warning",
            )
    except Exception as exc:
        task_logger.log(f"  [Imgs2API] auto sync error: {exc}", level="warning")


def _freebeat_has_sign_in_state(account) -> bool:
    extra = dict(getattr(account, "extra", {}) or {})
    overview = extra.get("account_overview") if isinstance(extra.get("account_overview"), dict) else {}
    daily = extra.get("daily_sign_in") if isinstance(extra.get("daily_sign_in"), dict) else {}
    status = str(
        extra.get("last_daily_sign_in_status")
        or extra.get("daily_sign_in_status")
        or daily.get("status")
        or overview.get("last_daily_sign_in_status")
        or overview.get("daily_sign_in_status")
        or ""
    ).strip().lower()
    return bool(status and status not in {"skipped", "skip", "disabled"})


def _existing_account_id(platform: str, email: str) -> int | None:
    if not platform or not email:
        return None
    try:
        with Session(engine) as session:
            model = session.exec(
                select(AccountModel)
                .where(AccountModel.platform == platform)
                .where(AccountModel.email == email)
            ).first()
            return int(model.id or 0) if model and model.id else None
    except Exception:
        return None


def _task_config_value(extra: dict[str, Any], key: str, default: Any = "") -> Any:
    if extra.get(key) not in (None, ""):
        return extra.get(key)
    try:
        from core.config_store import config_store

        return config_store.get(key, default)
    except Exception:
        return default


def _resolve_mailbox_provider_for_task(platform_name: str, extra: dict[str, Any]) -> str:
    explicit_provider = str(extra.get("mail_provider") or "").strip()
    if explicit_provider:
        return explicit_provider

    platform_key = f"{str(platform_name or '').strip().lower()}_mail_provider"
    platform_provider = str(_task_config_value(extra, platform_key, "") or "").strip()
    if platform_provider:
        return platform_provider

    from infrastructure.provider_settings_repository import ProviderSettingsRepository

    return str(ProviderSettingsRepository().get_default_provider_key("mailbox") or "").strip()


def _merge_lingya_followup_data(account, data: dict[str, Any]) -> None:
    extra = dict(getattr(account, "extra", {}) or {})
    overview = dict(extra.get("account_overview") or {})
    credential_keys = {
        "cookies",
        "cookie_header",
        "vuid",
        "vusession",
        "vurefresh",
        "vdevice_guid",
        "v_main_login",
        "video_appid",
        "video_platform",
        "vversion_platform",
        "vusession_expire_timestamp",
        "vusession_expire_in",
        *LINGYA_QQ_COOKIE_NAMES,
    }
    for key in credential_keys:
        if data.get(key) not in (None, ""):
            extra[key] = data.get(key)
    if data.get("vuid") not in (None, ""):
        account.user_id = str(data.get("vuid"))
    compact_keys = {
        "daily_sign_in_status",
        "daily_sign_in_at",
        "daily_sign_signed",
        "daily_sign_already_signed",
        "last_publish_vid",
        "last_publish_title",
        "last_publish_status",
        "last_publish_work_status",
        "last_publish_at",
        "last_publish_review_result",
        "last_publish_initial_first_post_credit_granted",
        "last_publish_first_post_credit_granted",
        "last_publish_first_post_credit_text",
        "publish_skipped",
        "publish_skip_reason",
        "nick",
        "avatar",
        "profile_updated",
        "profile_update_error",
        "quota_balance",
        "quota_sum",
    }
    for key in compact_keys:
        if data.get(key) not in (None, ""):
            extra[key] = data.get(key)
            overview[key] = data.get(key)
    publish_config_keys = {
        "lingya_qq_publish_source_url",
        "lingya_qq_publish_source_timeout",
        "lingya_qq_publish_source_retries",
        "lingya_qq_publish_cover_url",
        "lingya_qq_publish_creation_process_text",
        "lingya_qq_publish_initial_delay",
        "lingya_qq_publish_poll_interval",
        "lingya_qq_publish_timeout",
        "lingya_qq_publish_generation_timeout",
        "lingya_qq_publish_generation_poll_interval",
        "lingya_qq_publish_highlight_fallback_delay",
        "lingya_qq_publish_credit_timeout",
        "lingya_qq_publish_credit_poll_interval",
        "lingya_qq_video_upload_service_id",
    }
    publish_config = {
        key: data.get(key)
        for key in publish_config_keys
        if data.get(key) not in (None, "")
    }
    if publish_config:
        legacy_extra = dict(overview.get("legacy_extra") or {})
        legacy_extra.update(publish_config)
        overview["legacy_extra"] = legacy_extra
        extra.update(publish_config)
    quota = {
        "quota_balance": data.get("quota_balance"),
        "quota_sum": data.get("quota_sum"),
    }
    if quota.get("quota_balance") not in (None, "") or quota.get("quota_sum") not in (None, ""):
        extra["quota"] = quota
    chips = list(overview.get("chips") or [])
    if data.get("daily_sign_in_status"):
        chips.append(f"签到 {_lingya_status_label(data.get('daily_sign_in_status'))}")
    if data.get("last_publish_status"):
        chips.append(f"发布 {_lingya_status_label(data.get('last_publish_status'))}")
    if quota.get("quota_balance") not in (None, "") or quota.get("quota_sum") not in (None, ""):
        chips.append(f"额度 {quota.get('quota_balance', '-')}/{quota.get('quota_sum', '-')}")
    if chips:
        seen: set[str] = set()
        overview["chips"] = [chip for chip in chips if chip and not (chip in seen or seen.add(chip))]
    extra["account_overview"] = overview
    account.extra = extra


def _lingya_post_publish_quota_delay(extra_cfg: dict[str, Any]) -> int:
    value = _task_config_value(
        extra_cfg,
        "lingya_qq_publish_post_quota_delay",
        LINGYA_POST_PUBLISH_QUOTA_DELAY_SECONDS,
    )
    return max(0, min(300, _int_config(value, LINGYA_POST_PUBLISH_QUOTA_DELAY_SECONDS)))


def _refresh_lingya_quota_after_publish(*, platform, account, logger: "TaskLogger") -> bool:
    try:
        result = platform.execute_action(
            "keepalive_sync",
            account,
            {
                "force_refresh": "false",
                "refresh_quota": "true",
                "run_hello": "false",
                "sync_lingya2api": "false",
            },
        )
    except Exception as exc:
        logger.log(f"  [LingYaQQ] 发布后额度刷新异常: {exc}", level="warning")
        return False
    if not result.get("ok"):
        logger.log(f"  [LingYaQQ] 发布后额度刷新失败: {result.get('error')}", level="warning")
        return False

    data = dict(result.get("data") or {})
    _merge_lingya_followup_data(account, data)
    save_account(account)
    return data.get("quota_balance") not in (None, "") or data.get("quota_sum") not in (None, "")


def _auto_followup_lingya_qq_rewards(
    *,
    platform_name: str,
    payload: dict[str, Any],
    platform,
    account,
    logger: "TaskLogger",
) -> None:
    if platform_name != "lingya_qq" or getattr(account, "platform", "") != "lingya_qq":
        return

    def _target() -> None:
        try:
            _run_auto_followup_lingya_qq_rewards(
                platform_name=platform_name,
                payload=payload,
                platform=platform,
                account=account,
                logger=logger,
            )
        except Exception as exc:
            logger.log(f"  [LingYaQQ] async follow-up error: {exc}", level="warning")

    threading.Thread(
        target=_target,
        daemon=True,
        name=f"lingya-followup-{str(getattr(account, 'email', '') or 'account')[:24]}",
    ).start()
    logger.log("  [LingYaQQ] post-register follow-up queued in background")


def _run_auto_followup_lingya_qq_rewards(
    *,
    platform_name: str,
    payload: dict[str, Any],
    platform,
    account,
    logger: "TaskLogger",
) -> None:
    if platform_name != "lingya_qq" or getattr(account, "platform", "") != "lingya_qq":
        return
    if not hasattr(platform, "execute_action"):
        return
    extra_cfg = dict(payload.get("extra") or {})
    publish_source_url = str(_task_config_value(extra_cfg, "lingya_qq_publish_source_url", "") or "").strip()
    publish_required = _bool_config(_task_config_value(extra_cfg, "lingya_qq_publish_required", False), False)
    daily_sign_enabled = _bool_config(_task_config_value(extra_cfg, "lingya_qq_daily_sign_in_enabled", True), True)

    if not daily_sign_enabled:
        logger.log("  [LingYaQQ] 签到功能已关闭")
    elif _bool_config(_task_config_value(extra_cfg, "lingya_qq_auto_daily_sign_in", True), True):
        try:
            logger.log("  [LingYaQQ] 执行每日签到")
            result = platform.execute_action("daily_sign_in", account, {"_cancel_check": logger.is_cancel_requested})
            if result.get("ok"):
                _merge_lingya_followup_data(account, dict(result.get("data") or {}))
                save_account(account)
            else:
                logger.log(f"  [LingYaQQ] 签到跳过或失败: {result.get('error')}", level="warning")
        except Exception as exc:
            logger.log(f"  [LingYaQQ] 签到异常: {exc}", level="warning")

    try:
        should_publish = _bool_config(
            _task_config_value(extra_cfg, "lingya_qq_auto_publish_after_register", bool(publish_source_url)),
            bool(publish_source_url),
        )
        if not should_publish:
            return
        if not publish_source_url:
            message = "LingYaQQ 发布内容接口未配置"
            if publish_required:
                raise RuntimeError(message)
            logger.log(f"  [LingYaQQ] 发布已跳过: {message}", level="warning")
            return

        logger.log("  [LingYaQQ] 登录/注册后发布一个作品")
        result = platform.execute_action(
            "publish_work",
            account,
            {
                "source_url": publish_source_url,
                "initial_delay": _task_config_value(extra_cfg, "lingya_qq_publish_initial_delay", 600),
                "poll_interval": _task_config_value(extra_cfg, "lingya_qq_publish_poll_interval", 60),
                "timeout": _task_config_value(extra_cfg, "lingya_qq_publish_timeout", 7200),
                "generation_timeout": _task_config_value(extra_cfg, "lingya_qq_publish_generation_timeout", 600),
                "generation_poll_interval": _task_config_value(extra_cfg, "lingya_qq_publish_generation_poll_interval", 5),
                "highlight_fallback_delay": _task_config_value(
                    extra_cfg,
                    "lingya_qq_publish_highlight_fallback_delay",
                    30,
                ),
                "credit_timeout": _task_config_value(extra_cfg, "lingya_qq_publish_credit_timeout", 1800),
                "credit_poll_interval": _task_config_value(extra_cfg, "lingya_qq_publish_credit_poll_interval", 30),
                "_cancel_check": logger.is_cancel_requested,
            },
        )
        if result.get("ok"):
            _merge_lingya_followup_data(account, dict(result.get("data") or {}))
            save_account(account)
            post_quota_delay = _lingya_post_publish_quota_delay(extra_cfg)
            if post_quota_delay > 0:
                logger.log(f"  [LingYaQQ] 发布完成，等待 {post_quota_delay} 秒后刷新额度")
                time.sleep(post_quota_delay)
            if logger.is_cancel_requested():
                logger.log("  [LingYaQQ] 发布后额度刷新已取消", level="warning")
                return
            if _refresh_lingya_quota_after_publish(platform=platform, account=account, logger=logger):
                logger.log("  [LingYaQQ] 发布完成并已刷新额度")
            else:
                logger.log("  [LingYaQQ] 发布完成，额度刷新未返回新额度，继续同步下游", level="warning")
            logger.log("  [Lingya2API] 发布完成后再次同步 LingYaQQ 账号")
            _auto_sync_lingya2api(logger, account)
        else:
            message = str(result.get("error") or "LingYaQQ 发布失败")
            if publish_required:
                raise RuntimeError(message)
            logger.log(f"  [LingYaQQ] 发布失败: {message}", level="warning")
    except Exception as exc:
        if publish_required:
            raise
        logger.log(f"  [LingYaQQ] 后续自动化异常: {exc}", level="warning")


def _auto_upload_cpa(task_logger: TaskLogger, account) -> None:
    if getattr(account, "platform", "") != "chatgpt":
        return
    try:
        from core.config_store import config_store

        cpa_url = config_store.get("cpa_api_url", "")
        if cpa_url:
            from platforms.chatgpt.cpa_upload import generate_token_json, upload_to_cpa

            class _AccountProxy:
                pass

            target = _AccountProxy()
            target.email = account.email
            extra = account.extra or {}
            target.access_token = extra.get("access_token") or account.token
            target.refresh_token = extra.get("refresh_token", "")
            target.id_token = extra.get("id_token", "")
            target.session_token = extra.get("session_token", "")
            target.user_id = account.user_id or ""
            target.account_id = account.user_id or ""
            target.cookies = extra.get("cookies", "")

            token_data = generate_token_json(target)
            ok, msg = upload_to_cpa(token_data)
            task_logger.log(f"  [CPA] {'✓ ' + msg if ok else '✗ ' + msg}")
    except Exception as exc:
        task_logger.log(f"  [CPA] 自动上传异常: {exc}", level="warning")


def _build_platform_instance(platform_name: str, payload: dict[str, Any], logger: TaskLogger, resolved_proxy: str | None = None, shared_mailbox=None):
    from core.base_identity import normalize_identity_provider
    from core.base_mailbox import create_mailbox

    executor_type = str(payload.get("executor_type", "protocol") or "protocol")
    captcha_solver = str(payload.get("captcha_solver", "auto") or "auto")
    extra = dict(payload.get("extra") or {})
    extra.setdefault("_task_id", logger.task_id)
    config = RegisterConfig(
        executor_type=executor_type,
        captcha_solver=captcha_solver,
        proxy=resolved_proxy,
        extra=extra,
    )
    identity_provider = normalize_identity_provider(extra.get("identity_provider", "mailbox"))
    mailbox = shared_mailbox
    if mailbox is None and identity_provider == "mailbox" and getattr(get(platform_name), "needs_mailbox", True):
        extra["mail_provider"] = _resolve_mailbox_provider_for_task(platform_name, extra)
        mailbox = create_mailbox(
            provider=extra.get("mail_provider", ""),
            extra=extra,
            proxy=resolved_proxy,
        )

    platform_cls = get(platform_name)
    platform = platform_cls(config=config, mailbox=mailbox)
    if hasattr(platform, "set_logger"):
        platform.set_logger(logger.log)
    else:
        platform._log_fn = logger.log
    return platform


def _run_single_account_check(account_id: int, logger: TaskLogger | None = None) -> tuple[bool, dict[str, Any]]:
    with Session(engine) as session:
        model = session.get(AccountModel, account_id)
        if not model:
            raise ValueError("账号不存在")
        plugin = get(model.platform)(config=RegisterConfig())
        account = build_platform_account(session, model)

    valid = plugin.check_valid(account)
    with Session(engine) as session:
        model = session.get(AccountModel, account_id)
        if model:
            model.updated_at = _utcnow()
            current_graph = load_account_graphs(session, [account_id]).get(account_id, {})
            summary_updates = {"checked_at": _utcnow_iso(), "valid": bool(valid)}
            if hasattr(plugin, "get_last_check_overview"):
                summary_updates.update(plugin.get_last_check_overview() or {})
            lifecycle_status = None
            if valid:
                lifecycle_status = recover_lifecycle_status_for_valid_account(current_graph)
            patch_account_graph(
                session,
                model,
                lifecycle_status=lifecycle_status,
                summary_updates=summary_updates,
            )
            session.add(model)
            session.commit()

    result = {"account_id": account_id, "valid": bool(valid), "platform": account.platform, "email": account.email}
    if logger:
        logger.log(f"{account.email}: {'有效' if valid else '失效'}")
    return valid, result


def execute_task(task_id: str) -> None:
    with Session(engine) as session:
        task = session.get(TaskModel, task_id)
        if not task:
            return
        task_type = task.type
        payload = task.get_payload()

    logger = TaskLogger(task_id)
    logger.mark_running()

    if logger.is_cancel_requested():
        logger.finish(TASK_STATUS_CANCELLED, error="任务在启动后立即被取消")
        return

    handlers: dict[str, Callable[[dict[str, Any], TaskLogger], None]] = {
        TASK_TYPE_REGISTER: _execute_register_task,
        TASK_TYPE_ACCOUNT_CHECK: _execute_account_check_task,
        TASK_TYPE_ACCOUNT_CHECK_ALL: _execute_account_check_all_task,
        TASK_TYPE_PLATFORM_ACTION: _execute_platform_action_task,
    }
    handler = handlers.get(task_type)
    if not handler:
        logger.finish(TASK_STATUS_FAILED, error=f"未知任务类型: {task_type}")
        return
    handler(payload, logger)


def _resolve_sms_provider_for_task(extra: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    from infrastructure.provider_definitions_repository import ProviderDefinitionsRepository
    from infrastructure.provider_settings_repository import ProviderSettingsRepository

    settings_repo = ProviderSettingsRepository()
    definitions_repo = ProviderDefinitionsRepository()
    provider_key = str(
        extra.get("sms_provider")
        or extra.get("phone_provider")
        or settings_repo.get_default_provider_key("sms")
        or ""
    ).strip()
    if not provider_key:
        provider_key = "sms_activate" if extra.get("sms_activate_api_key") else ""
    definition = definitions_repo.get_by_key("sms", provider_key) if provider_key else None
    settings = settings_repo.resolve_runtime_settings("sms", provider_key, extra) if definition else dict(extra)
    return provider_key, settings


def _bool_config(value: Any, default: bool) -> bool:
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in {"0", "false", "no", "off", "否"}


def _int_config(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_proxy_url(value: Any) -> str:
    proxy = str(value or "").strip()
    if proxy.lower().startswith("socks://"):
        return f"socks5://{proxy.split('://', 1)[1]}"
    return proxy


def _looks_like_proxy_network_error(error: Any) -> bool:
    text = str(error or "").strip().lower()
    if not text:
        return False
    if _looks_like_mailbox_delivery_error(text):
        return False
    markers = (
        "curl: (5)",
        "curl: (6)",
        "curl: (7)",
        "curl: (28)",
        "connection timed out",
        "operation timed out",
        "could not resolve proxy",
        "couldn't connect",
        "proxyerror",
        "proxy error",
        "timed out",
    )
    return any(marker in text for marker in markers)


def _looks_like_mailbox_delivery_error(error: Any) -> bool:
    text = str(error or "").strip().lower()
    if not text:
        return False
    return any(
        marker in text
        for marker in (
            "cloud mail verification code wait timed out",
            "cloud mail verification link wait timed out",
            "获取 freebeat 邮箱验证码超时",
            "获取 quickframe 邮箱验证码超时",
            "邮箱验证码等待超时",
            "邮箱验证码超时",
        )
    )


def _looks_like_higg_risk_error(error: Any) -> bool:
    text = str(error or "").strip().lower()
    if not text:
        return False
    return any(
        marker in text
        for marker in (
            "captcha_invalid",
            "error loading captcha",
            "captcha failed to load",
            "turnstile",
            "cloudflare",
            "datadome",
            "risk context",
        )
    )


def _preflight_platform_proxy(platform_name: str, proxy: str | None, logger: "TaskLogger") -> None:
    if not proxy or platform_name != "freebeat":
        return
    try:
        from curl_cffi.requests import Session
    except Exception:
        return
    try:
        from platforms.freebeat.core import FREEBEAT_REGISTER_REFERER
    except Exception:
        FREEBEAT_REGISTER_REFERER = "https://freebeat.ai/tw"
    session = Session(
        impersonate="chrome",
        proxies={"http": proxy, "https": proxy},
        timeout=8,
    )
    response = session.get(
        FREEBEAT_REGISTER_REFERER,
        headers={
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
            "accept-language": "zh-HK,zh;q=0.9,en;q=0.8",
            "referer": "https://freebeat.ai/",
            "user-agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
            ),
        },
    )
    if response.status_code >= 400:
        raise RuntimeError(f"Freebeat proxy preflight failed: HTTP {response.status_code}")


def _auto_followup_windsurf_payment(
    *,
    platform_name: str,
    payload: dict[str, Any],
    platform,
    account,
    logger: "TaskLogger",
) -> None:
    if platform_name != "windsurf":
        return
    executor_type = str(payload.get("executor_type", "") or "").strip()
    use_browser = executor_type in {"headless", "headed"}
    if not use_browser:
        extra_cfg = dict(payload.get("extra") or {})
        if not _bool_config(extra_cfg.get("auto_payment_link"), True):
            return
    if not str(getattr(account, "password", "") or "").strip() and use_browser:
        logger.log("Windsurf 注册后自动升级已跳过: 账号缺少密码", level="error")
        return
    extra = dict(payload.get("extra") or {})
    turnstile_token = str(extra.get("turnstile_token") or "").strip()
    if use_browser:
        action_id = "payment_link_browser"
        params = {
            "timeout": _int_config(extra.get("windsurf_payment_timeout"), 240),
            "headless": "true" if _bool_config(extra.get("windsurf_payment_headless"), False) else "false",
            "payment_channel": "checkout",
        }
        if turnstile_token:
            params["turnstile_token"] = turnstile_token
    else:
        action_id = "payment_link"
        params = {}
        if turnstile_token:
            params["turnstile_token"] = turnstile_token
    logger.log("注册成功，开始自动生成 Windsurf Pro Trial Stripe 链接")
    try:
        result = platform.execute_action(action_id, account, params)
    except Exception as exc:
        message = f"Windsurf 注册后自动升级失败: {exc}"
        logger.record_error(message)
        logger.log(message, level="error")
        return
    if not result.get("ok"):
        message = f"Windsurf 注册后自动升级失败: {result.get('error') or 'unknown error'}"
        logger.record_error(message)
        logger.log(message, level="error")
        return
    data = dict(result.get("data") or {})
    if data:
        merged_extra = dict(getattr(account, "extra", {}) or {})
        merged_extra.update(data)
        account.extra = merged_extra
        save_account(account)
    cashier_url = str(data.get("cashier_url") or data.get("url") or "").strip()
    if cashier_url:
        logger.log(f"Windsurf 自动升级链接已生成: {cashier_url}")
        logger.add_cashier_url(cashier_url)


def _execute_register_task(payload: dict[str, Any], logger: TaskLogger) -> None:
    from core.base_identity import normalize_identity_provider
    from core.proxy_pool import proxy_pool

    count = max(int(payload.get("count", 1) or 1), 1)
    concurrency = min(max(int(payload.get("concurrency", 1) or 1), 1), count, 5)
    platform_name = str(payload.get("platform", ""))
    email = payload.get("email") or None
    password = payload.get("password") or None
    extra = dict(payload.get("extra") or {})
    identity_provider = normalize_identity_provider(extra.get("identity_provider", "mailbox"))
    if identity_provider == "mailbox" and getattr(get(platform_name), "needs_mailbox", True):
        extra["mail_provider"] = _resolve_mailbox_provider_for_task(platform_name, extra)
        payload = {**payload, "extra": extra}
    proxy = _normalize_proxy_url(payload.get("proxy")) or None
    use_proxy_pool = _bool_config(
        payload.get("use_proxy_pool")
        or extra.get("use_proxy_pool")
        or extra.get("use_proxy_mode"),
        False,
    )
    sms_provider_key, sms_settings = _resolve_sms_provider_for_task(extra)
    herosms_enabled = sms_provider_key == "herosms" and bool(str(sms_settings.get("herosms_api_key") or "").strip())
    hero_extra_max = max(_int_config(sms_settings.get("register_phone_extra_max"), 3), 0) if herosms_enabled else 0
    hero_reuse_to_max = _bool_config(sms_settings.get("register_reuse_phone_to_max"), True) if herosms_enabled else False
    target_success = count
    max_success = count + hero_extra_max if herosms_enabled and hero_reuse_to_max else count
    progress_total = max_success if herosms_enabled else count
    proxy_retry_attempts = max(_int_config(payload.get("proxy_retry_attempts") or extra.get("proxy_retry_attempts"), 4), 1)
    proxy_reuse_cooldown_seconds = max(
        _int_config(
            payload.get("proxy_reuse_cooldown_seconds")
            or extra.get("proxy_reuse_cooldown_seconds")
            or extra.get("higg_proxy_reuse_cooldown_seconds"),
            120 if platform_name == "higg" else 0,
        ),
        0,
    )
    proxy_direct_fallback_value = payload.get("proxy_direct_fallback")
    if proxy_direct_fallback_value in (None, ""):
        proxy_direct_fallback_value = extra.get("proxy_direct_fallback")
    if proxy_direct_fallback_value in (None, ""):
        proxy_direct_fallback_value = extra.get("freebeat_proxy_direct_fallback")
    proxy_direct_fallback = _bool_config(proxy_direct_fallback_value, platform_name == "freebeat")
    logger.set_progress(0, progress_total)
    if herosms_enabled:
        logger.log(
            f"HeroSMS 模式: 成功目标 {target_success}，失败自动补尝试，"
            f"号码仍可复用时最多额外成功 {hero_extra_max} 个"
        )
    if use_proxy_pool and proxy:
        logger.log("已填写固定代理，固定代理优先于代理池")
    elif use_proxy_pool:
        logger.log(
            "代理池模式已启用"
            + (f"，{concurrency} 并发优先分配不同代理" if concurrency > 1 else "")
        )

    try:
        get(platform_name)
    except Exception as exc:
        logger.log(f"致命错误: {exc}", level="error")
        logger.finish(TASK_STATUS_FAILED, error=str(exc))
        return

    success = 0
    errors: list[str] = []

    # Pre-create a shared mailbox instance for the entire task to avoid
    # concurrent initialization issues (e.g. MoeMail auto-registering
    # multiple provider accounts simultaneously).
    shared_mailbox = None
    try:
        from core.base_mailbox import create_mailbox

        if identity_provider == "mailbox" and getattr(get(platform_name), "needs_mailbox", True):
            shared_mailbox = create_mailbox(
                provider=extra.get("mail_provider", ""),
                extra=extra,
                proxy=proxy or None,
            )
    except Exception as exc:
        logger.log(f"邮箱初始化失败: {exc}", level="error")
        logger.finish(TASK_STATUS_FAILED, error=f"邮箱初始化失败: {exc}")
        return

    def _do_one(index: int) -> bool | str:
        if logger.is_cancel_requested():
            return "__cancel_requested__"
        resolved_proxy = proxy or (_normalize_proxy_url(proxy_pool.get_next()) if use_proxy_pool else None)
        platform = _build_platform_instance(platform_name, payload, logger, resolved_proxy=resolved_proxy, shared_mailbox=shared_mailbox)
        try:
            logger.log(f"开始注册第 {index + 1}/{count} 个账号")
            if resolved_proxy:
                logger.log(f"使用代理: {resolved_proxy}")
            account = platform.register(email=email, password=password)
            if resolved_proxy:
                account_extra = dict(account.extra or {})
                account_extra.setdefault("proxy_url", resolved_proxy)
                account.extra = account_extra
            existing_account_id = _existing_account_id(account.platform, account.email)
            save_account(account)
            saved_account_id = existing_account_id or _existing_account_id(account.platform, account.email) or 0
            if saved_account_id:
                save_mode = "updated existing" if existing_account_id else "created"
                logger.log(f"  [Accounts] saved account id={saved_account_id} ({save_mode})")
            _auto_sync_lingya2api(logger, account)
            _auto_sync_higg2api(logger, account)
            _auto_sync_freebeat2api(logger, account)
            _auto_sync_quickframe2api(logger, account)
            _auto_sync_imgs2api(logger, account)
            _auto_followup_windsurf_payment(
                platform_name=platform_name,
                payload=payload,
                platform=platform,
                account=account,
                logger=logger,
            )
            if resolved_proxy:
                proxy_pool.report_success(resolved_proxy)
            logger.record_success()
            logger.log(f"✓ 注册成功: {account.email}")
            _save_task_log(platform_name, account.email, "success")
            _auto_followup_lingya_qq_rewards(
                platform_name=platform_name,
                payload=payload,
                platform=platform,
                account=account,
                logger=logger,
            )
            _auto_upload_cpa(logger, account)
            _auto_push_any2api(logger, account)
            extra = dict(account.extra or {})
            overview = dict(extra.get("account_overview") or {})
            cashier_url = str(extra.get("cashier_url") or overview.get("cashier_url") or "")
            if cashier_url:
                logger.log(f"  [升级链接] {cashier_url}")
                logger.add_cashier_url(cashier_url)
            return True
        except Exception as exc:
            if resolved_proxy:
                proxy_pool.report_fail(resolved_proxy)
            error = str(exc)
            logger.record_error(error)
            logger.log(f"✗ 注册失败: {error}", level="error")
            _save_task_log(platform_name, email or "", "failed", error=error)
            return error

    def _reserve_pooled_proxy(exclude: set[str]) -> str | None:
        if not use_proxy_pool:
            return None
        max_draws = max(proxy_retry_attempts * max(concurrency, 1) * 2, 8)
        return _normalize_proxy_url(
            proxy_pool.acquire(
                exclude=exclude,
                cooldown_seconds=proxy_reuse_cooldown_seconds,
                max_draws=max_draws,
                wait_timeout=5 if platform_name == "higg" else 0,
            )
        ) or None

    def _release_pooled_proxy(resolved_proxy: str | None) -> None:
        if not resolved_proxy or proxy or not use_proxy_pool:
            return
        proxy_pool.release(resolved_proxy)

    def _candidate_attempts() -> list[str | None]:
        if proxy:
            attempts: list[str | None] = [proxy]
            if proxy_direct_fallback:
                attempts.append(None)
            return attempts
        if not use_proxy_pool:
            return [None]
        return []

    def _do_one_with_retries(index: int) -> bool | str:
        if logger.is_cancel_requested():
            return "__cancel_requested__"
        logger.log(f"开始注册第 {index + 1}/{count} 个账号")
        last_error = ""
        attempted_proxies: set[str] = set()
        attempts = _candidate_attempts()
        attempt = 0
        while True:
            if attempts:
                resolved_proxy = attempts.pop(0)
            elif use_proxy_pool:
                if attempt >= proxy_retry_attempts:
                    if proxy_direct_fallback:
                        resolved_proxy = None
                    else:
                        break
                else:
                    resolved_proxy = _reserve_pooled_proxy(attempted_proxies)
                    if resolved_proxy:
                        attempted_proxies.add(resolved_proxy)
                    else:
                        if not attempted_proxies:
                            last_error = (
                                "已启用代理池，但没有获取到可用代理；"
                                "请先在代理池添加并启用代理，或检查动态代理 provider"
                            )
                        if not proxy_direct_fallback:
                            break
                        resolved_proxy = None
            else:
                break
            attempt += 1
            try:
                if resolved_proxy:
                    suffix = f" (尝试 {attempt}/{proxy_retry_attempts})" if use_proxy_pool and proxy_retry_attempts > 1 else ""
                    logger.log(f"使用代理: {resolved_proxy}{suffix}")
                elif attempt > 1:
                    logger.log("代理不可用，尝试直连")
                _preflight_platform_proxy(platform_name, resolved_proxy, logger)
                platform = _build_platform_instance(platform_name, payload, logger, resolved_proxy=resolved_proxy, shared_mailbox=shared_mailbox)
                account = platform.register(email=email, password=password)
                if resolved_proxy:
                    account_extra = dict(account.extra or {})
                    account_extra.setdefault("proxy_url", resolved_proxy)
                    account.extra = account_extra
                existing_account_id = _existing_account_id(account.platform, account.email)
                save_account(account)
                saved_account_id = existing_account_id or _existing_account_id(account.platform, account.email) or 0
                if saved_account_id:
                    save_mode = "updated existing" if existing_account_id else "created"
                    logger.log(f"  [Accounts] saved account id={saved_account_id} ({save_mode})")
                _auto_sync_lingya2api(logger, account)
                _auto_sync_higg2api(logger, account)
                _auto_sync_freebeat2api(logger, account)
                _auto_sync_quickframe2api(logger, account)
                _auto_sync_imgs2api(logger, account)
                _auto_followup_windsurf_payment(
                    platform_name=platform_name,
                    payload=payload,
                    platform=platform,
                    account=account,
                    logger=logger,
                )
                if resolved_proxy:
                    proxy_pool.report_success(resolved_proxy)
                logger.record_success()
                logger.log(f"✓ 注册成功: {account.email}")
                _save_task_log(platform_name, account.email, "success")
                _auto_followup_lingya_qq_rewards(
                    platform_name=platform_name,
                    payload=payload,
                    platform=platform,
                    account=account,
                    logger=logger,
                )
                _auto_upload_cpa(logger, account)
                _auto_push_any2api(logger, account)
                account_extra = dict(account.extra or {})
                overview = dict(account_extra.get("account_overview") or {})
                cashier_url = str(account_extra.get("cashier_url") or overview.get("cashier_url") or "")
                if cashier_url:
                    logger.log(f"  [升级链接] {cashier_url}")
                    logger.add_cashier_url(cashier_url)
                return True
            except Exception as exc:
                raw_error = str(exc)
                mailbox_delivery_error = _looks_like_mailbox_delivery_error(raw_error)
                if resolved_proxy and not mailbox_delivery_error:
                    proxy_pool.report_fail(resolved_proxy)
                error = f"邮箱投递失败: {raw_error}" if mailbox_delivery_error else raw_error
                last_error = error
                if mailbox_delivery_error:
                    logger.record_error(error)
                    logger.log(f"✗ 注册失败: {error}", level="error")
                    _save_task_log(platform_name, email or "", "failed", error=error)
                    return error
                can_retry_proxy = bool(resolved_proxy and use_proxy_pool and attempt < proxy_retry_attempts)
                can_retry_direct = bool(resolved_proxy and proxy_direct_fallback)
                can_retry_fixed = bool(attempts)
                network_error = _looks_like_proxy_network_error(error)
                higg_risk_error = platform_name == "higg" and _looks_like_higg_risk_error(error)
                if (can_retry_proxy or can_retry_direct or can_retry_fixed) and (
                    network_error or higg_risk_error
                ):
                    reason = "Higgsfield 风控拒绝" if higg_risk_error else "代理连接失败"
                    logger.log(f"{reason}，释放当前代理并切换新出口重试: {error}", level="warning")
                    continue
                logger.record_error(error)
                logger.log(f"✗ 注册失败: {error}", level="error")
                _save_task_log(platform_name, email or "", "failed", error=error)
                return error
            finally:
                _release_pooled_proxy(resolved_proxy)
        logger.record_error(last_error)
        logger.log(f"✗ 注册失败: {last_error}", level="error")
        _save_task_log(platform_name, email or "", "failed", error=last_error)
        return last_error

    try:
        submitted = 0
        completed = 0
        futures: dict[Any, int] = {}
        max_attempts = max(count if not herosms_enabled else max_success * 3, 1)

        def _hero_phone_alive() -> bool:
            if not (herosms_enabled and hero_reuse_to_max):
                return False
            try:
                from core.base_sms import is_herosms_phone_cache_alive
                alive, info = is_herosms_phone_cache_alive(sms_settings)
                if alive:
                    logger.log(
                        "HeroSMS 号码仍可复用: "
                        f"{str(info.get('phone_number') or '')[:5]}**** "
                        f"剩余 {int(info.get('remaining_seconds') or 0)} 秒，"
                        f"已成功 {int(info.get('use_count') or 0)} 次"
                    )
                return bool(alive)
            except Exception:
                return False

        def _should_submit_more() -> bool:
            if submitted >= max_attempts or logger.is_cancel_requested():
                return False
            if not herosms_enabled:
                return submitted < count
            if success + len(futures) >= max_success:
                return False
            if success < target_success:
                return True
            if success >= max_success:
                return False
            return _hero_phone_alive()

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            while _should_submit_more() and len(futures) < concurrency:
                futures[pool.submit(_do_one_with_retries, submitted)] = submitted
                submitted += 1

            while futures:
                done, _ = wait(set(futures.keys()), return_when=FIRST_COMPLETED)
                for future in done:
                    futures.pop(future, None)
                    result = future.result()
                    completed += 1
                    if result is True:
                        success += 1
                    elif result != "__cancel_requested__":
                        errors.append(str(result))
                    logger.set_progress(min(success if herosms_enabled else completed, progress_total), progress_total)
                while _should_submit_more() and len(futures) < concurrency:
                    futures[pool.submit(_do_one_with_retries, submitted)] = submitted
                    submitted += 1
                if logger.is_cancel_requested() and not futures:
                    break
    except Exception as exc:
        logger.log(f"致命错误: {exc}", level="error")
        logger.finish(TASK_STATUS_FAILED, error=str(exc))
        return

    if herosms_enabled:
        logger.set_result_data({
            "target_count": target_success,
            "attempts": submitted,
            "success": success,
            "fail": len(errors),
            "extra_success": max(0, success - target_success),
            "hero_sms_reuse": True,
        })
    summary = f"完成: 成功 {success} 个, 失败 {len(errors)} 个"
    logger.log(summary, event_type="summary")
    if logger.is_cancel_requested():
        logger.finish(TASK_STATUS_CANCELLED, error="任务已取消")
        return
    final_status = TASK_STATUS_FAILED if errors and success == 0 else TASK_STATUS_SUCCEEDED
    final_error = "" if final_status == TASK_STATUS_SUCCEEDED else errors[0]
    logger.finish(final_status, error=final_error)


def _execute_platform_action_task(payload: dict[str, Any], logger: TaskLogger) -> None:
    command_platform = str(payload.get("platform", ""))
    account_id = int(payload.get("account_id", 0) or 0)
    action_id = str(payload.get("action_id", ""))
    params = dict(payload.get("params") or {})
    runtime = PlatformRuntime()
    result = runtime.execute_action(
        type("Command", (), {
            "platform": command_platform,
            "account_id": account_id,
            "action_id": action_id,
            "params": params,
        })(),
        log_fn=logger.log,
    )
    if not result.ok:
        logger.record_error(result.error)
        logger.finish(TASK_STATUS_FAILED, error=result.error)
        return
    logger.set_result_data(result.data)
    message = ""
    if isinstance(result.data, dict):
        message = str(result.data.get("message", "") or "")
    if message:
        logger.log(message, event_type="summary")
    logger.set_progress(1, 1)
    logger.finish(TASK_STATUS_SUCCEEDED)


def _execute_account_check_task(payload: dict[str, Any], logger: TaskLogger) -> None:
    account_id = int(payload.get("account_id", 0) or 0)
    if account_id <= 0:
        logger.finish(TASK_STATUS_FAILED, error="缺少 account_id")
        return
    try:
        _, result = _run_single_account_check(account_id, logger)
        logger.set_result_data(result)
        logger.set_progress(1, 1)
        logger.finish(TASK_STATUS_SUCCEEDED)
    except Exception as exc:
        logger.record_error(str(exc))
        logger.finish(TASK_STATUS_FAILED, error=str(exc))


def _execute_account_check_all_task(payload: dict[str, Any], logger: TaskLogger) -> None:
    platform = str(payload.get("platform", "") or "")
    limit = max(int(payload.get("limit", 50) or 50), 1)

    with Session(engine) as session:
        q = select(AccountModel)
        if platform:
            q = q.where(AccountModel.platform == platform)
        q = q.order_by(AccountModel.created_at.desc(), AccountModel.id.desc())
        accounts = session.exec(q.limit(limit)).all()
        graphs = load_account_graphs(session, [int(item.id or 0) for item in accounts if item.id])

    targets = [
        model for model in accounts
        if _is_active_account_check_target(graphs.get(int(model.id or 0), {}), platform=model.platform)
    ]
    skipped = len(accounts) - len(targets)
    total = len(targets)
    logger.set_progress(0, total)
    if total == 0:
        logger.set_result_data({"valid": 0, "invalid": 0, "error": 0, "skipped": skipped})
        logger.finish(TASK_STATUS_SUCCEEDED)
        return

    results = {"valid": 0, "invalid": 0, "error": 0, "skipped": skipped}
    completed = 0
    for model in targets:
        if logger.is_cancel_requested():
            logger.finish(TASK_STATUS_CANCELLED, error="任务已取消")
            return
        try:
            valid, _ = _run_single_account_check(int(model.id or 0), logger)
            if valid:
                results["valid"] += 1
            else:
                results["invalid"] += 1
        except Exception as exc:
            results["error"] += 1
            logger.record_error(str(exc))
            logger.log(f"{model.email}: 检测异常 {exc}", level="error")
        completed += 1
        logger.set_progress(completed, total)
    logger.set_result_data(results)
    logger.finish(TASK_STATUS_SUCCEEDED)


def _is_active_account_check_target(graph: dict[str, Any], *, platform: str = "") -> bool:
    overview = graph.get("overview") or {}
    lifecycle = str(graph.get("lifecycle_status") or overview.get("lifecycle_status") or "registered")
    if platform == "lingya_qq":
        return lifecycle != "expired"
    if lifecycle not in ACTIVE_ACCOUNT_CHECK_LIFECYCLE_STATUSES:
        return False
    validity = str(graph.get("validity_status") or overview.get("validity_status") or "").lower()
    if validity == "invalid" or overview.get("valid") is False:
        return False
    return True
