"""代理池负载均衡：least-used 分配，不总从第一个开始取。"""
from __future__ import annotations

from collections import Counter

import pytest
from sqlmodel import Session, select

from core import db as db_module
from core.db import AccountModel, AccountOverviewModel, ProxyModel
from core.proxy_pool import ProxyPool, bound_proxy_counts, pick_least_loaded

P1 = "http://user:pass@10.0.0.1:8080"
P2 = "http://user:pass@10.0.0.2:8080"
P3 = "http://user:pass@10.0.0.3:8080"


@pytest.fixture(autouse=True)
def _no_dynamic(monkeypatch):
    monkeypatch.setattr("core.proxy_providers.get_dynamic_proxy", lambda extra=None: None)


def _seed_proxies(*rows: dict) -> None:
    with Session(db_module.engine) as s:
        for row in rows:
            s.add(ProxyModel(**row))
        s.commit()


def _bind(email: str, proxy: str, platform: str = "google") -> None:
    with Session(db_module.engine) as s:
        account = AccountModel(platform=platform, email=email, password="x")
        s.add(account)
        s.commit()
        s.refresh(account)
        overview = AccountOverviewModel(account_id=account.id)
        overview.set_summary({"google_proxy_url": proxy, "proxy_url": proxy})
        s.add(overview)
        s.commit()


def test_consecutive_allocations_distribute_evenly():
    _seed_proxies({"url": P1}, {"url": P2}, {"url": P3})
    pool = ProxyPool()
    picks = Counter(pool.get_next() for _ in range(30))
    assert picks == {P1: 10, P2: 10, P3: 10}
    with Session(db_module.engine) as s:
        counts = {p.url: p.assigned_count for p in s.exec(select(ProxyModel)).all()}
    assert counts == {P1: 10, P2: 10, P3: 10}  # 计数落库，重启不归零


def test_restart_does_not_restart_from_first():
    _seed_proxies({"url": P1, "assigned_count": 5}, {"url": P2}, {"url": P3})
    pool = ProxyPool()  # 模拟重启后的新进程
    picks = Counter(pool.get_next() for _ in range(10))
    assert picks[P1] == 0  # 第一个已负载最高，先补齐其他两个
    assert picks[P2] == 5 and picks[P3] == 5


def test_bound_accounts_count_as_initial_load():
    _seed_proxies({"url": P1}, {"url": P2})
    for i in range(4):
        _bind(f"user{i}@gmail.com", P1)
    _bind("user0@gmail.com", P1, platform="freebeat")  # 下游同邮箱不重复计
    pool = ProxyPool()
    picks = Counter(pool.get_next() for _ in range(4))
    assert picks == {P2: 4}  # P1 已绑定 4 个，新分配先给 P2 补齐


def test_exclude_picks_least_loaded_of_rest():
    _seed_proxies(
        {"url": P1, "assigned_count": 0},
        {"url": P2, "assigned_count": 7},
        {"url": P3, "assigned_count": 2},
    )
    pool = ProxyPool()
    assert pool.get_next(exclude={P1}) == P3  # rotate 排除当前后选负载最少
    assert pool.get_next(exclude={P1, P2, P3}) is None


def test_inactive_and_failed_proxies_skipped_or_deprioritized():
    _seed_proxies(
        {"url": P1, "is_active": False},
        {"url": P2, "success_count": 0, "fail_count": 4},
        {"url": P3, "success_count": 9, "fail_count": 1},
    )
    pool = ProxyPool()
    assert pool.get_next() == P3  # 同负载成功率高者优先，禁用者不选
    for _ in range(5):
        pool.report_fail(P2)
    with Session(db_module.engine) as s:
        p2 = s.exec(select(ProxyModel).where(ProxyModel.url == P2)).first()
    assert p2.is_active is False  # 连续失败自动禁用逻辑保留


def test_acquire_leases_distinct_least_loaded():
    _seed_proxies({"url": P1}, {"url": P2}, {"url": P3})
    pool = ProxyPool()
    leased = [pool.acquire() for _ in range(3)]
    assert sorted(leased) == sorted([P1, P2, P3])  # 并发租约不重复
    assert pool.acquire() is None  # 全租出且不等待
    pool.release(leased[0])
    assert pool.acquire() == leased[0]


def test_bound_proxy_counts_dedupes_downstream():
    rows = [
        ("a@gmail.com", {"google_proxy_url": P1}),
        ("a@gmail.com", {"proxy_url": P1}),
        ("b@gmail.com", {"proxy_url": P1}),
        ("c@gmail.com", {"google_proxy_url": P2}),
        ("d@gmail.com", {}),
        ("e@gmail.com", {"google_proxy_url": ""}),
    ]
    assert bound_proxy_counts(rows) == {P1: 2, P2: 1}


def test_pick_least_loaded_pure():
    candidates = [
        {"url": P1, "assigned_count": 3, "success_count": 10, "fail_count": 0},
        {"url": P2, "assigned_count": 0, "success_count": 0, "fail_count": 0},
    ]
    # P2 已绑定 5 个账号，实际负载高于 P1
    assert pick_least_loaded(candidates, bound_counts={P2: 5})["url"] == P1
    assert pick_least_loaded(candidates)["url"] == P2
    assert pick_least_loaded([]) is None
