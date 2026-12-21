"""Persistent task runtime for single-process execution."""
from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time
import traceback

from application.tasks import (
    TASK_STATUS_FAILED,
    TASK_STATUS_INTERRUPTED,
    TERMINAL_TASK_STATUSES,
    TaskLogger,
    claim_next_runnable_task,
    execute_task,
    get_task,
    mark_incomplete_tasks_interrupted,
    recover_orphaned_claimed_tasks,
)


@dataclass(slots=True)
class TaskWorkerState:
    thread: threading.Thread
    platform: str = ""
    account_keys: set[str] = field(default_factory=set)


class TaskRuntime:
    def __init__(self, *, max_parallel_tasks: int = 3, max_parallel_per_platform: int = 1, poll_interval: float = 0.5):
        self.max_parallel_tasks = max_parallel_tasks
        self.max_parallel_per_platform = max_parallel_per_platform
        self.poll_interval = poll_interval
        self._running = False
        self._dispatcher: threading.Thread | None = None
        self._workers: dict[str, TaskWorkerState] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            mark_incomplete_tasks_interrupted()
            self._dispatcher = threading.Thread(target=self._loop, daemon=True, name="task-runtime")
            self._dispatcher.start()
            print("[TaskRuntime] 已启动")

    def stop(self) -> None:
        with self._lock:
            self._running = False
        print("[TaskRuntime] 停止中")

    def wake_up(self) -> None:
        # Polling loop wakes quickly already; this method exists as an explicit runtime hook.
        return

    def _loop(self) -> None:
        while self._running:
            try:
                self._dispatch_once()
            except Exception:
                print("[TaskRuntime] dispatcher loop error; continuing")
                traceback.print_exc()
            time.sleep(self.poll_interval)
        self._reap_workers()

    def _dispatch_once(self) -> None:
        self._reap_workers()
        with self._lock:
            active_task_ids = set(self._workers.keys())
            available_slots = self.max_parallel_tasks - len(self._workers)
            running_platform_counts: dict[str, int] = {}
            busy_account_keys: set[str] = set()
            for state in self._workers.values():
                if state.platform:
                    running_platform_counts[state.platform] = running_platform_counts.get(state.platform, 0) + 1
                busy_account_keys.update(state.account_keys)

        recovered = recover_orphaned_claimed_tasks(active_task_ids)
        if recovered:
            print(f"[TaskRuntime] recovered {recovered} orphaned claimed task(s)")

        while available_slots > 0 and self._running:
            task_info = claim_next_runnable_task(
                running_platform_counts=running_platform_counts,
                busy_account_keys=busy_account_keys,
                max_parallel_per_platform=self.max_parallel_per_platform,
            )
            if not task_info:
                break
            task_id = task_info["id"]
            worker = threading.Thread(
                target=self._run_task,
                args=(task_id,),
                daemon=True,
                name=f"task-worker-{task_id}",
            )
            with self._lock:
                self._workers[task_id] = TaskWorkerState(
                    thread=worker,
                    platform=str(task_info.get("platform", "") or ""),
                    account_keys=set(task_info.get("account_keys") or []),
                )
                if task_info.get("platform"):
                    running_platform_counts[str(task_info["platform"])] = running_platform_counts.get(str(task_info["platform"]), 0) + 1
                busy_account_keys.update(set(task_info.get("account_keys") or []))
            worker.start()
            available_slots -= 1

    def _run_task(self, task_id: str) -> None:
        try:
            execute_task(task_id)
        except Exception as exc:
            print(f"[TaskRuntime] task {task_id} crashed: {exc}")
            traceback.print_exc()
            try:
                TaskLogger(task_id).finish(TASK_STATUS_FAILED, error=f"Task runtime crashed: {exc}")
            except Exception:
                traceback.print_exc()
        finally:
            with self._lock:
                self._workers.pop(task_id, None)

    def _reap_workers(self) -> None:
        with self._lock:
            finished = [task_id for task_id, worker in self._workers.items() if not worker.thread.is_alive()]
            for task_id in finished:
                self._workers.pop(task_id, None)
            remaining = list(self._workers.keys())
        # 看门狗：任务在 DB 已终态但工作线程还挂着（浏览器/网络调用无超时等），
        # 释放调度槽位与平台/账号占用，否则 pending 任务永远排不上队。
        # 线程本身是 daemon，无法强杀，但不再阻塞调度。
        for task_id in remaining:
            try:
                task = get_task(task_id)
            except Exception:
                continue
            if not task:
                # 任务已被删除/清空但线程还挂着：释放槽位，否则队列永久堵死
                with self._lock:
                    self._workers.pop(task_id, None)
                print(f"[TaskRuntime] released slot of deleted task {task_id}")
                continue
            status = str(task.get("status") or "")
            if status in TERMINAL_TASK_STATUSES:
                with self._lock:
                    self._workers.pop(task_id, None)
                print(f"[TaskRuntime] released slot of terminal task {task_id} (worker thread still alive)")
                continue
            # 运行中但长时间无任何日志/状态更新（updated_at 不动）= 线程挂死：
            # 标记中断并释放槽位，避免同平台队列被无限堵住。正常长任务持续打日志，
            # updated_at 会不断刷新，不会误杀。
            updated_at = str(task.get("updated_at") or "")
            try:
                from datetime import datetime, timezone

                updated_dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
                if updated_dt.tzinfo is None:
                    updated_dt = updated_dt.replace(tzinfo=timezone.utc)
                stale_seconds = (datetime.now(timezone.utc) - updated_dt).total_seconds()
            except Exception:
                stale_seconds = 0
            if stale_seconds > 1800:
                try:
                    TaskLogger(task_id).finish(
                        TASK_STATUS_INTERRUPTED,
                        error=f"任务超过 {int(stale_seconds // 60)} 分钟无进展，看门狗标记中断并释放调度槽位",
                    )
                except Exception:
                    pass
                with self._lock:
                    self._workers.pop(task_id, None)
                print(f"[TaskRuntime] interrupted stale task {task_id} after {int(stale_seconds)}s without progress")


task_runtime = TaskRuntime()
