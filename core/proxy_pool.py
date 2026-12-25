"""代理池 - 从数据库读取代理，按负载均衡（least-used）选取。

选取口径（静态池）:
  负载 = max(assigned_count 持久化分配计数, 已绑定账号数)
  优先负载最少者；同负载按成功率降序、最近分配时间升序、随机打散。
assigned_count 落库，进程重启/多进程下也不会总从第一个开始取；
已绑定账号数给存量数据（assigned_count 还是 0 的旧池）提供初始负载，
避免新逻辑上线后仍把新账号全挤到第一个代理上。
失败降权保留: 成功率参与同负载排序，report_fail 连续失败自动禁用不变。
"""
from typing import Iterable, Optional
from sqlmodel import Session, select
from .db import AccountModel, AccountOverviewModel, ProxyModel, engine
import json
import time, threading, random
from datetime import datetime, timezone


def bound_proxy_counts(rows: Iterable[tuple[str, dict]]) -> dict[str, int]:
    """从账号 overview 统计每个代理已绑定的账号数。

    rows: (email, overview summary)。Google 账号与下游站点账号同邮箱
    同代理，只按 (email, proxy) 去重计数，避免下游同步把负载算重。
    """
    seen: set[tuple[str, str]] = set()
    counts: dict[str, int] = {}
    for email, summary in rows:
        if not isinstance(summary, dict):
            continue
        proxy = str(summary.get("google_proxy_url") or summary.get("proxy_url") or "").strip()
        if not proxy:
            continue
        key = (str(email or "").strip().lower(), proxy)
        if key in seen:
            continue
        seen.add(key)
        counts[proxy] = counts.get(proxy, 0) + 1
    return counts


def pick_least_loaded(
    candidates: list[dict],
    bound_counts: dict[str, int] | None = None,
    last_assigned: dict[str, float] | None = None,
    rng: random.Random | None = None,
) -> dict | None:
    """从候选代理中挑负载最少的一个（纯函数，便于测试）。

    candidates 每项含 url / assigned_count / success_count / fail_count。
    """
    if not candidates:
        return None
    bound = bound_counts or {}
    last = last_assigned or {}
    rand = rng or random

    def sort_key(item: dict):
        url = str(item.get("url") or "")
        load = max(int(item.get("assigned_count") or 0), int(bound.get(url, 0)))
        success = int(item.get("success_count") or 0)
        fail = int(item.get("fail_count") or 0)
        success_rate = success / max(success + fail, 1)
        return (load, -success_rate, float(last.get(url, 0)), rand.random())

    return min(candidates, key=sort_key)


class ProxyPool:
    def __init__(self):
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._leases: dict[str, int] = {}
        self._last_assigned: dict[str, float] = {}
        self._bound_cache: tuple[float, dict[str, int]] = (0.0, {})

    # -- 内部 ---------------------------------------------------------------
    def _dynamic_proxy(self, excluded: set[str]) -> Optional[str]:
        """动态代理 provider 路径不变；被排除时回退静态池。"""
        try:
            from core.proxy_providers import get_dynamic_proxy

            dynamic = str(get_dynamic_proxy() or "").strip()
            if dynamic and dynamic not in excluded:
                return dynamic
        except Exception:
            pass
        return None

    def _bound_counts(self, session: Session) -> dict[str, int]:
        """已绑定账号数（60s 进程内缓存；分配计数落库才是主口径）。"""
        now = time.monotonic()
        cached_at, cached = self._bound_cache
        if cached_at and now - cached_at < 60:
            return cached
        rows: list[tuple[str, dict]] = []
        try:
            overviews = session.exec(
                select(AccountOverviewModel).where(
                    AccountOverviewModel.summary_json.contains("proxy")
                )
            ).all()
            emails = {
                int(a.id): a.email
                for a in session.exec(select(AccountModel)).all()
                if a.id is not None
            }
            for overview in overviews:
                try:
                    summary = json.loads(overview.summary_json or "{}")
                except Exception:
                    continue
                rows.append((emails.get(int(overview.account_id), ""), summary))
        except Exception:
            rows = []
        counts = bound_proxy_counts(rows)
        self._bound_cache = (now, counts)
        return counts

    def _select_static(
        self,
        region: str = "",
        *,
        exclude: Iterable[str] | None = None,
        cooldown_seconds: float = 0,
    ) -> Optional[str]:
        """静态池 least-used 选择并落库递增分配计数（选择+计数同锁）。"""
        excluded = {str(i or "").strip() for i in (exclude or []) if str(i or "").strip()}
        with self._lock:
            with Session(engine) as s:
                q = select(ProxyModel).where(ProxyModel.is_active == True)  # noqa: E712
                if region:
                    q = q.where(ProxyModel.region == region)
                proxies = [p for p in s.exec(q).all() if p.url not in excluded]
                if not proxies:
                    return None
                bound = self._bound_counts(s)
                now = time.monotonic()
                cooldown = max(float(cooldown_seconds or 0), 0)
                fresh = [
                    p for p in proxies
                    if now - self._last_assigned.get(p.url, 0) >= cooldown
                ]
                # 全在冷却期时退回全集（least-used + 最久未分配优先），不空转
                pool = fresh or proxies
                picked = pick_least_loaded(
                    [
                        {
                            "url": p.url,
                            "assigned_count": int(getattr(p, "assigned_count", 0) or 0),
                            "success_count": p.success_count,
                            "fail_count": p.fail_count,
                        }
                        for p in pool
                    ],
                    bound_counts=bound,
                    last_assigned=self._last_assigned,
                )
                if not picked:
                    return None
                chosen = next(p for p in pool if p.url == picked["url"])
                chosen.assigned_count = int(getattr(chosen, "assigned_count", 0) or 0) + 1
                s.add(chosen)
                s.commit()
                self._last_assigned[chosen.url] = now
                return chosen.url

    # -- 对外 ---------------------------------------------------------------
    def get_next(
        self,
        region: str = "",
        *,
        exclude: Iterable[str] | None = None,
        cooldown_seconds: float = 0,
    ) -> Optional[str]:
        """获取下一个可用代理（负载均衡）。

        优先级:
          1. 动态代理 provider（如果已配置且启用，且不在 exclude 内）
          2. 静态代理池 least-used（排除 exclude 后选负载最少）
        """
        excluded = {str(i or "").strip() for i in (exclude or []) if str(i or "").strip()}
        dynamic = self._dynamic_proxy(excluded)
        if dynamic:
            return dynamic
        return self._select_static(region, exclude=excluded, cooldown_seconds=cooldown_seconds)

    def acquire(
        self,
        region: str = "",
        *,
        exclude: Iterable[str] | None = None,
        cooldown_seconds: float = 0,
        max_draws: int = 16,
        wait_timeout: float = 0,
    ) -> Optional[str]:
        """Lease a least-loaded proxy without duplicating active workers."""
        excluded = {str(item or "").strip() for item in (exclude or []) if str(item or "").strip()}
        deadline = time.monotonic() + max(float(wait_timeout or 0), 0)
        draws = 0
        while True:
            with self._condition:
                leased = {url for url, n in self._leases.items() if n > 0}
            candidate = self.get_next(
                region,
                exclude=excluded | leased,
                cooldown_seconds=cooldown_seconds,
            )
            draws += 1
            if candidate and (candidate in excluded or candidate in leased):
                # 选择层未 honored exclude 时有界重试，不把已租/已排除的发出去
                if draws >= max(int(max_draws or 1), 1):
                    candidate = None
                else:
                    continue
            if candidate:
                with self._condition:
                    if self._leases.get(candidate, 0) <= 0:
                        self._leases[candidate] = 1
                        self._last_assigned[candidate] = time.monotonic()
                        return candidate
                # 并发下刚被别人租走：换一个再选（计数已落库，不回滚，
                # 负载口径只会更保守，不影响均衡方向）
                excluded.add(candidate)
                if draws < max(int(max_draws or 1), 1):
                    continue
                candidate = None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            with self._condition:
                self._condition.wait(timeout=min(remaining, 1))

    def release(self, url: str) -> None:
        proxy = str(url or "").strip()
        if not proxy:
            return
        with self._condition:
            remaining = self._leases.get(proxy, 0) - 1
            if remaining > 0:
                self._leases[proxy] = remaining
            else:
                self._leases.pop(proxy, None)
            self._condition.notify_all()

    def report_success(self, url: str) -> None:
        with Session(engine) as s:
            p = s.exec(select(ProxyModel).where(ProxyModel.url == url)).first()
            if p:
                p.success_count += 1
                p.last_checked = datetime.now(timezone.utc)
                s.add(p)
                s.commit()

    def report_fail(self, url: str) -> None:
        with Session(engine) as s:
            p = s.exec(select(ProxyModel).where(ProxyModel.url == url)).first()
            if p:
                p.fail_count += 1
                p.last_checked = datetime.now(timezone.utc)
                # 连续失败超过10次自动禁用
                if p.fail_count > 0 and p.success_count == 0 and p.fail_count >= 5:
                    p.is_active = False
                s.add(p)
                s.commit()

    def check_all(self) -> dict:
        """检测所有代理可用性"""
        import requests
        with Session(engine) as s:
            proxies = s.exec(select(ProxyModel)).all()
        results = {"ok": 0, "fail": 0}
        for p in proxies:
            try:
                r = requests.get("https://httpbin.org/ip",
                                 proxies={"http": p.url, "https": p.url},
                                 timeout=8)
                if r.status_code == 200:
                    self.report_success(p.url)
                    results["ok"] += 1
                    continue
            except Exception:
                pass
            self.report_fail(p.url)
            results["fail"] += 1
        return results


proxy_pool = ProxyPool()
