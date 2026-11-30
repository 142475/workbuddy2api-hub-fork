"""每满 100 次成功请求，就把「这期间用过的那几个号」的积分刷一遍。

为什么要有这条路径：调度偏好读的是 `account.credits` 快照，而 `CreditsRefresher`
按 30 分钟 tick 一次只补**最陈旧的一个**号，一个 4 号池的有效刷新年龄会漂到十几
小时。快照说「还有 1.5 天到期」，实际可能只剩 0.8 天，24 小时门槛就会判错——本该
独占的号被跳过。请求量是最诚实的触发条件：有流量的号才需要新数据。

钉住这几件事：
  1. 不到 100 次不排程；满 100 次排一次，并且只排一次（101–199 次不再排）；
  2. 刷新的是这 100 次里真正用过的号（去重），没用过的号一个都不碰；
  3. 上一批还没醒时新的一批并进去，不排出一队定时器；
  4. 延迟落在 1–10 秒（随机，避开正在进行的派发）；
  5. 刷新失败按原口径 park，不污染 last_uid；
  6. `record_usage` 只对 completed 计数，失败/中断的请求不触发刷新。

    python tests/_test_credits_request_refresh.py
"""

import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _isolated_dirs import isolated_data_dirs    # noqa: E402

_TMP = isolated_data_dirs("wb-credits-request-")

import wb_accounts as A        # noqa: E402
import wb_proxy as P           # noqa: E402


class FakeAccount(object):
    def __init__(self, uid, enabled=True, fail=False):
        self.uid = uid
        self.enabled = enabled
        self.fail = fail
        self.credits = {"updated_at": 0, "updated_iso": "2026-11-30T11:00:00"}
        self.fetch_calls = 0

    def fetch_credits(self):
        self.fetch_calls += 1
        if self.fail:
            return {"ok": False, "error": "upstream said no"}
        self.credits = {"updated_at": time.time(), "updated_iso": "2026-11-30T11:04:00"}
        return {"ok": True}


class FakePool(object):
    def __init__(self, accounts):
        self.accounts = list(accounts)
        self._lock = threading.Lock()
        self.dir = _TMP


class RequestCountTests(unittest.TestCase):
    def setUp(self):
        self.accounts = [FakeAccount("uid-a"), FakeAccount("uid-b"), FakeAccount("uid-c")]
        self.pool = FakePool(self.accounts)
        self.refresher = A.CreditsRefresher(self.pool, interval_seconds=60)
        self._delay = A.CREDITS_REFRESH_DELAY
        A.CREDITS_REFRESH_DELAY = (0.01, 0.01)

    def tearDown(self):
        A.CREDITS_REFRESH_DELAY = self._delay
        timer = self.refresher._pending_timer
        if timer is not None:
            timer.cancel()

    def _fire(self):
        timer = self.refresher._pending_timer
        if timer is not None:
            timer.join(5)
        self.refresher._refresh_used()

    def test_nothing_is_scheduled_before_the_threshold(self):
        for _ in range(A.CREDITS_REFRESH_EVERY - 1):
            self.refresher.note_request("uid-a")
        self.assertEqual(self.refresher._request_count, A.CREDITS_REFRESH_EVERY - 1)
        self.assertIsNone(self.refresher._pending_timer, "不满 100 次不该排程")
        self.assertEqual(self.accounts[0].fetch_calls, 0)

    def test_the_hundredth_request_schedules_one_refresh(self):
        for _ in range(A.CREDITS_REFRESH_EVERY):
            self.refresher.note_request("uid-a")
        self.assertIsNotNone(self.refresher._pending_timer, "满 100 次要排一次刷新")

    def test_only_the_hundredth_request_schedules(self):
        for _ in range(A.CREDITS_REFRESH_EVERY):
            self.refresher.note_request("uid-a")
        self.assertIsNotNone(self.refresher._pending_timer, "满 100 次要排一次")
        self._fire()
        self.assertIsNone(self.refresher._pending_timer)
        for _ in range(A.CREDITS_REFRESH_EVERY - 1):     # 101..199
            self.refresher.note_request("uid-b")
        self.assertIsNone(self.refresher._pending_timer, "101–199 次不该再排")

    def test_only_the_accounts_actually_used_are_refreshed(self):
        for index in range(A.CREDITS_REFRESH_EVERY):
            self.refresher.note_request("uid-a" if index % 2 else "uid-b")
        self._fire()
        used = {"uid-a": self.accounts[0], "uid-b": self.accounts[1]}
        unused = self.accounts[2]
        for uid, account in used.items():
            self.assertEqual(account.fetch_calls, 1, "%s 用过，应当刷一次" % uid)
        self.assertEqual(unused.fetch_calls, 0, "没用过的号不该被打上游")

    def test_a_new_batch_merges_into_the_pending_one(self):
        for _ in range(A.CREDITS_REFRESH_EVERY):
            self.refresher.note_request("uid-a")
        first = self.refresher._pending_timer
        # 上一批还没醒，又来满 100 次：不排第二个定时器，直接并进待刷集合。
        for _ in range(A.CREDITS_REFRESH_EVERY):
            self.refresher.note_request("uid-c")
        self.assertIs(self.refresher._pending_timer, first, "不该排出第二个定时器")
        self.assertIn("uid-a", self.refresher._pending_uids)
        self.assertIn("uid-c", self.refresher._pending_uids)

    def test_a_failed_refresh_parks_the_account_without_touching_last_uid(self):
        self.accounts[0].fail = True
        for _ in range(A.CREDITS_REFRESH_EVERY):
            self.refresher.note_request("uid-a")
        self._fire()
        self.assertEqual(self.accounts[0].fetch_calls, 1)
        self.assertIn("uid-a", self.refresher._parked, "失败要暂缓，免得每轮都重试")
        self.assertIsNone(self.refresher.last_uid, "失败不该记成成功刷新")
        self.assertIn("upstream said no", self.refresher.last_error)

    def test_disabled_and_unknown_accounts_are_skipped(self):
        self.accounts[1].enabled = False
        for index in range(A.CREDITS_REFRESH_EVERY):
            self.refresher.note_request("uid-b" if index % 2 else "uid-gone")
        self._fire()
        self.assertEqual(self.accounts[1].fetch_calls, 0, "禁用号不刷")

    def test_the_delay_is_random_between_one_and_ten_seconds(self):
        A.CREDITS_REFRESH_DELAY = self._delay
        self.assertEqual(self._delay, (1.0, 10.0))
        for _ in range(A.CREDITS_REFRESH_EVERY):
            self.refresher.note_request("uid-a")
        timer = self.refresher._pending_timer
        self.assertIsNotNone(timer)
        timer.cancel()
        line = self.refresher.logs[-1]
        self.assertIn("满 100 次请求", line)
        delay = float(line.split("，")[1].split(" ")[0])
        self.assertGreaterEqual(delay, 1.0)
        self.assertLessEqual(delay, 10.0)


class RecordUsageHookTests(unittest.TestCase):
    def setUp(self):
        self.refresher = mock.Mock()
        self._orig = P.CREDITS_REFRESHER
        P.CREDITS_REFRESHER = self.refresher

    def tearDown(self):
        P.CREDITS_REFRESHER = self._orig

    def _record(self, outcome):
        P.record_usage("deepseek-v4.1-flash", {"credit": 0.5}, stream=False,
                       account="uid-a", outcome=outcome)

    def test_a_completed_request_counts(self):
        self._record("completed")
        self.refresher.note_request.assert_called_once_with("uid-a")

    def test_failed_or_aborted_requests_do_not_count(self):
        for outcome in ("failed", "client_aborted", "upstream_aborted"):
            self._record(outcome)
        self.refresher.note_request.assert_not_called()

    def test_a_broken_refresher_never_breaks_the_accounting(self):
        self.refresher.note_request.side_effect = RuntimeError("boom")
        self._record("completed")   # 不抛就是通过


if __name__ == "__main__":
    unittest.main(verbosity=2)