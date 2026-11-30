"""每日編排的純邏輯測試（不需要 ARK、Shioaji 或 launchd，任何平台可跑）"""
import json
import os
import tempfile
import unittest
from unittest import mock

import daily


def setUpModule():
    """整個模組的 daily.STATE／LOG 指到暫存目錄：測試絕不寫進使用者的 ~/.ark-toolkit/agent。"""
    global _state_dir, _patches
    _state_dir = tempfile.TemporaryDirectory()
    _patches = [mock.patch.object(daily, "STATE", _state_dir.name),
                mock.patch.object(daily, "LOG", os.path.join(_state_dir.name, "daily.log"))]
    for p in _patches:
        p.start()


def tearDownModule():
    for p in _patches:
        p.stop()
    _state_dir.cleanup()


class TestIsTradingWeekday(unittest.TestCase):
    def test_平日為真(self):
        for d in ("2026-08-10", "2026-08-11", "2026-08-12", "2026-08-13",
                  "2026-08-14"):
            self.assertTrue(daily.is_trading_weekday(d), d)

    def test_週末為假(self):
        self.assertFalse(daily.is_trading_weekday("2026-08-15"))   # 六
        self.assertFalse(daily.is_trading_weekday("2026-08-16"))   # 日


class TestDecisionWindow(unittest.TestCase):
    """launchd 對錯過的 StartCalendarInterval 會在喚醒後補跑一次。10:00 的判斷
    在 13:00 執行是另一回事——盤中價格早已不同，限價也全部失效。時間窗必須由
    程式自己守，不能寄望排程器的語意。"""

    def test_排定時間附近放行(self):
        for t in ("09:55", "10:00", "10:20", "10:45"):
            self.assertTrue(daily.is_within_window(t, "10:00", 60), t)

    def test_超出容許範圍拒絕(self):
        for t in ("08:30", "11:05", "13:20", "23:00"):
            self.assertFalse(daily.is_within_window(t, "10:00", 60), t)

    def test_排定時間之前也擋(self):
        """機器提早喚醒時，09:00 就跑會拿到還沒重算過的 ARK 指標"""
        self.assertFalse(daily.is_within_window("08:59", "10:00", 60))

    def test_邊界含端點(self):
        self.assertTrue(daily.is_within_window("09:00", "10:00", 60))
        self.assertTrue(daily.is_within_window("11:00", "10:00", 60))

    def test_結算窗較寬鬆(self):
        """結算是對既成事實的記錄，晚幾小時做結果一樣，窗開大一點無妨"""
        self.assertTrue(daily.is_within_window("17:00", "14:30", 240))


class TestRiskExitCode(unittest.TestCase):
    """risk.py 用離開碼區分「今天不該交易」（3）與「產不出邊界」（2）。
    編排把兩者混為一談的話，全面熔斷會被誤報成系統故障。"""

    def test_零為正常繼續(self):
        self.assertEqual(daily.classify_risk_exit(0), daily.PROCEED)

    def test_三為今日不交易(self):
        self.assertEqual(daily.classify_risk_exit(3), daily.SKIP)

    def test_其餘為錯誤(self):
        for code in (1, 2, 127, -9):
            self.assertEqual(daily.classify_risk_exit(code), daily.FAIL, code)


class TestPromptRendering(unittest.TestCase):
    TEMPLATE = ("讀 PACKET_PATH 與 ENVELOPE_PATH，"
                "寫到 DECISION_PATH，日期 TODAY。")

    def test_四個佔位符都被換掉(self):
        out = daily.render_prompt(self.TEMPLATE, packet="/p.json",
                                  envelope="/e.json", decision="/d.json",
                                  date="2026-08-11")
        self.assertEqual(out, "讀 /p.json 與 /e.json，寫到 /d.json，日期 2026-08-11。")

    def test_未被取代的佔位符會報錯(self):
        """漏換 DECISION_PATH 的話 Agent 會把決策寫到字面上的 'DECISION_PATH'，
        排程接著找不到檔案——與其那樣，不如當場失敗"""
        with self.assertRaises(ValueError):
            daily.render_prompt("讀 PACKET_PATH 和 MYSTERY_PATH", packet="/p",
                                envelope="/e", decision="/d", date="2026-08-11")


class TestQuotaExhausted(unittest.TestCase):
    """決策模型撞到用量上限時，claude CLI 也是非零離開——與 prompt 寫錯、
    網路斷線混在一起的話，換模型重試就會在不該重試的時候白燒一次決策。"""

    LIMIT = ("You've reached your Fable 5 limit. Run /usage-credits to "
             "continue or switch models with /model.")

    def test_額度訊息為真(self):
        self.assertTrue(daily.is_quota_exhausted(self.LIMIT))

    def test_額度訊息夾在其他輸出中也認得(self):
        """實際 log 裡前面還有工具呼叫與警告，額度訊息在最後一行"""
        self.assertTrue(daily.is_quota_exhausted(
            f"讀取 packet…\nDeprecationWarning: ...\n{self.LIMIT}\n"))

    def test_其他失敗為假(self):
        for out in ("", "Error: connection refused",
                    "提示模板有未取代的佔位符：['MYSTERY_PATH']",
                    "✅ 決策已寫入 /Users/someone/.ark-toolkit/agent/decisions/x.json"):
            self.assertFalse(daily.is_quota_exhausted(out), out)


class TestFallbackModel(unittest.TestCase):
    """額度耗盡就整天不交易的話，實驗數據會出現非市場因素的缺口——
    但降級只在額度這一種失敗上成立，其餘照舊直接失敗。"""

    LIMIT = "You've reached your Fable 5 limit. Run /usage-credits to continue."

    def test_額度耗盡回傳接手模型(self):
        self.assertEqual(
            daily.fallback_model(1, self.LIMIT, "fable", "opus"), "opus")

    def test_成功時不降級(self):
        """離開碼 0 代表決策已產出，輸出裡出現什麼字樣都不該再跑一次"""
        self.assertIsNone(daily.fallback_model(0, self.LIMIT, "fable", "opus"))

    def test_非額度失敗不降級(self):
        self.assertIsNone(
            daily.fallback_model(1, "Error: connection refused", "fable", "opus"))

    def test_接手模型與現用相同時不降級(self):
        """否則會拿同一個已耗盡的額度池再撞一次牆"""
        self.assertIsNone(
            daily.fallback_model(1, self.LIMIT, "opus", "opus"))

    def test_未設定接手模型時不降級(self):
        for fallback in ("", None):
            self.assertIsNone(
                daily.fallback_model(1, self.LIMIT, "fable", fallback), fallback)


class TestSettleOutcome(unittest.TestCase):
    """結算的每一步都要盡力做完再回報——成交對回失敗不該讓淨值記錄也跳過，
    否則熔斷基準會斷掉。"""

    def test_全成功(self):
        self.assertEqual(daily.settle_failures([("對回", 0), ("淨值", 0)]), [])

    def test_只回報失敗的步驟(self):
        self.assertEqual(
            daily.settle_failures([("對回", 1), ("淨值", 0), ("同步", 2)]),
            ["對回", "同步"])


class TestUnattendedSync(unittest.TestCase):
    def test_排程呼叫_sync_一定帶_no_prompt(self):
        """launchd 跑結算時沒人按視窗：config 缺均價口徑若開視窗詢問，整條流程會卡死"""
        self.assertIn("--no-prompt", daily.SYNC_ARGS)
        self.assertIn("--allow-delete", daily.SYNC_ARGS)
        self.assertIn("--with-cash", daily.SYNC_ARGS)


if __name__ == "__main__":
    unittest.main()


class TestReviewWindow(unittest.TestCase):
    def test_複盤窗在盤後且寬鬆(self):
        """複盤是對既成事實的檢討，晚幾小時做結果一樣；但不該在盤中跑"""
        scheduled, tolerance = daily.WINDOWS["review"]
        self.assertTrue(daily.is_within_window("15:00", scheduled, tolerance))
        self.assertTrue(daily.is_within_window("18:00", scheduled, tolerance))
        self.assertFalse(daily.is_within_window("10:00", scheduled, tolerance))


class TestReviewPromptRendering(unittest.TestCase):
    TEMPLATE = "讀 REVIEW_PATH 與 RULES_PATH，寫到 REVIEW_DOC_PATH，日期 TODAY。"

    def test_四個佔位符都被換掉(self):
        out = daily.render_review_prompt(self.TEMPLATE, review="/r.txt",
                                         rules="/rules.md", doc="/doc.md",
                                         date="2026-09-04")
        self.assertEqual(out, "讀 /r.txt 與 /rules.md，寫到 /doc.md，日期 2026-09-04。")

    def test_未被取代的佔位符會報錯(self):
        with self.assertRaises(ValueError):
            daily.render_review_prompt("讀 REVIEW_PATH 和 MYSTERY_PATH", review="/r",
                                       rules="/x", doc="/d", date="2026-09-04")

    def test_複盤提示帶閘門檔路徑(self):
        out = daily.render_review_prompt("R=REVIEW_PATH G=GATES_PATH D=TODAY",
                                         "/r.txt", "/rules.md", "/doc.md", "2026-09-12",
                                         gates_path="/docs/gates.json")
        self.assertIn("G=/docs/gates.json", out)


class TestReviewDocPath(unittest.TestCase):
    def test_檢討記錄放在準則檔旁的decision_reviews(self):
        self.assertEqual(
            daily.review_doc_path("/proj/docs/decision-rules.md", "2026-09-04"),
            "/proj/docs/decision-reviews/2026-09-04.md")


class TestRulesIntact(unittest.TestCase):
    """複盤由模型改準則檔。改壞了（編號消失、標題格式解析不到）隔天決策就拿不到
    準則，而且不會有人發現——寫回前要驗，驗不過就從備份還原。"""
    BEFORE = "### R-001 甲\n內文\n### R-002 乙\n內文\n"

    def test_原樣或新增準則都算完整(self):
        self.assertTrue(daily.rules_intact(self.BEFORE, self.BEFORE))
        self.assertTrue(daily.rules_intact(self.BEFORE,
                                           self.BEFORE + "### R-003 丙\n內文\n"))

    def test_淘汰的準則移到檔末仍算完整(self):
        moved = "### R-002 乙\n內文\n## 已淘汰\n### R-001 甲\n內文\n"
        self.assertTrue(daily.rules_intact(self.BEFORE, moved))

    def test_編號消失算損壞(self):
        self.assertFalse(daily.rules_intact(self.BEFORE, "### R-002 乙\n內文\n"))

    def test_清空算損壞(self):
        self.assertFalse(daily.rules_intact(self.BEFORE, ""))

    def test_標題格式被改壞算損壞(self):
        broken = self.BEFORE.replace("### R-001", "#### R-001")
        self.assertFalse(daily.rules_intact(self.BEFORE, broken))

    def test_原本沒有準則時新增即完整(self):
        self.assertTrue(daily.rules_intact("", "### R-001 甲\n內文\n"))


class TestGatesGuard(unittest.TestCase):
    def test_複盤改壞閘門就還原(self):
        import gates
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "gates.json")
            before = json.dumps(gates.DEFAULTS)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({**gates.DEFAULTS, "name_cap": 0.30}))
            restored = daily.guard_gates(p, before, mode="test")
            self.assertTrue(restored)
            with open(p, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), gates.DEFAULTS)

    def test_合法改動不動它(self):
        import gates
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "gates.json")
            before = json.dumps(gates.DEFAULTS)
            after = {**gates.DEFAULTS, "name_cap": 0.13}
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(after))
            self.assertFalse(daily.guard_gates(p, before, mode="test"))
            with open(p, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), after)


class TestLogIsolation(unittest.TestCase):
    """測試絕不能寫進使用者的真實 ~/.ark-toolkit/agent/daily.log（自 2026-09-09 起實際外漏 42 行）"""

    def test_日誌不落在使用者目錄(self):
        self.assertFalse(daily.LOG.startswith(os.path.expanduser("~/.ark-toolkit")),
                         f"daily.LOG 仍指向使用者目錄：{daily.LOG}")

    def test_還原理由寫進日誌(self):
        import gates
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "gates.json")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({**gates.DEFAULTS, "name_cap": 0.30}))
            daily.guard_gates(p, json.dumps(gates.DEFAULTS), mode="test")
        with open(daily.LOG, encoding="utf-8") as fh:
            self.assertIn("[test] ⚠️ gates.json 被改到區間或步幅之外，已還原：name_cap", fh.read())


class TestDecidePromptMentionsSatelliteBucket(unittest.TestCase):
    def test_提示含個股桶三道閘門與候選來源(self):
        with open(os.path.join(os.path.dirname(daily.__file__), "prompts", "decide.md"),
                  encoding="utf-8") as fh:
            text = fh.read()
        for needle in ("industry.candidates", "name_cap_value", "sector_cap_value",
                       "trim_candidates", "heating"):
            self.assertIn(needle, text)


class TestTradeWindow(unittest.TestCase):
    """手動一場（trade）不看排定時刻，只看是否還來得及在收盤前等單＋結算"""

    def test_交易窗含端點(self):
        for now in ("09:00", "10:43", "13:00"):
            self.assertTrue(daily.is_within_range(now, "09:00", "13:00"), now)

    def test_交易窗之外拒絕(self):
        for now in ("08:59", "13:01", "21:37"):
            self.assertFalse(daily.is_within_range(now, "09:00", "13:00"), now)

    def test_trade為合法模式(self):
        self.assertIn("trade", daily.MODES)


class TestHasDecision(unittest.TestCase):
    D = "2026-09-22"

    def test_當日有決策為真(self):
        self.assertTrue(daily.has_decision([{"type": "decision", "date": self.D}], self.D))

    def test_只有成交對回不算(self):
        self.assertFalse(daily.has_decision(
            [{"type": "fill", "date": self.D, "decision_ref": "2026-09-21"}], self.D))

    def test_別天的決策不算(self):
        self.assertFalse(daily.has_decision([{"type": "decision", "date": "2026-09-21"}], self.D))


class TestTradeOrchestration(unittest.TestCase):
    """trade 的順序寫死：對帳 → 決策送單（含等成交）→ 當日結算；任一前段失敗即停"""
    D = "2026-09-22"
    DECISION = {"type": "decision", "date": "2026-09-22"}

    def setUp(self):
        for name in ("notify", "log"):
            p = mock.patch.object(daily, name, lambda *a, **k: None)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(daily, "in_trade_window", return_value=True)
        p.start()
        self.addCleanup(p.stop)

    def run_trade(self, run_rc, journals, decide_rc=0):
        calls = []

        def fake_run(mode, *args):
            calls.append(args)
            return run_rc

        with mock.patch.object(daily, "run", fake_run), \
             mock.patch.object(daily, "load_journal", side_effect=journals), \
             mock.patch.object(daily, "_decide_steps", return_value=decide_rc) as ds:
            rc = daily.trade(self.D, "live")
        return rc, calls, ds

    def test_對帳失敗就不進決策(self):
        rc, calls, ds = self.run_trade(run_rc=1, journals=[[]])
        self.assertEqual(rc, 1)
        self.assertEqual([c[0] for c in calls], [daily.SYNC])
        ds.assert_not_called()

    def test_一場順序_對帳_決策_當日結算(self):
        rc, calls, ds = self.run_trade(run_rc=0, journals=[[], [self.DECISION]])
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][0], daily.SYNC)
        ds.assert_called_once_with("trade", self.D, "live", True, 30)
        settle = next(c for c in calls if str(c[0]).endswith("journal.py"))
        self.assertEqual(settle[1:], ("settle", "--same-day"))
        self.assertTrue(str(calls[-1][0]).endswith("record_return.py"))

    def test_當日已有決策不再交易(self):
        rc, calls, ds = self.run_trade(run_rc=0, journals=[[self.DECISION]])
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])
        ds.assert_not_called()

    def test_邊界全面阻擋時沒有決策也不結算(self):
        rc, calls, _ = self.run_trade(run_rc=0, journals=[[], []])
        self.assertEqual(rc, 0)
        self.assertEqual([c[0] for c in calls], [daily.SYNC])


class TestSettleStepsSameDay(unittest.TestCase):
    def test_當日結算把same_day旗標傳給journal(self):
        calls = []
        with mock.patch.object(daily, "run", lambda mode, *a: calls.append(a) or 0), \
             mock.patch.object(daily, "log", lambda *a, **k: None):
            daily._settle_steps("trade", same_day=True)
        self.assertEqual(calls[0][1:], ("settle", "--same-day"))

    def test_排程結算不帶same_day(self):
        calls = []
        with mock.patch.object(daily, "run", lambda mode, *a: calls.append(a) or 0), \
             mock.patch.object(daily, "log", lambda *a, **k: None):
            daily._settle_steps("settle")
        self.assertEqual(calls[0][1:], ("settle",))


class TestHolidaySkip(unittest.TestCase):
    """packet 回報休市（離開碼 3）＝今天不交易，不是故障；不可往下用舊行情做決策。"""

    def steps(self, packet_rc):
        calls = []

        def fake_run(mode, *args):
            calls.append(os.path.basename(args[0]))
            return packet_rc if args[0].endswith("packet.py") else 0
        with mock.patch.object(daily, "run", fake_run), \
             mock.patch.object(daily, "notify", lambda *a, **k: None), \
             mock.patch.object(daily.time, "sleep", lambda s: None), \
             mock.patch.object(daily, "in_window", return_value=True), \
             mock.patch.object(daily, "restart_ark", lambda m: None), \
             mock.patch.object(daily, "ask_model") as model:
            rc = daily._decide_steps("decide", "2026-10-09", "simulation", True, None)
        return rc, calls, model

    def test_休市_跳過且不跑風控與決策層(self):
        rc, calls, model = self.steps(daily.PACKET_MARKET_CLOSED)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["packet.py"])
        model.assert_not_called()

    def test_決策包其他失敗仍是故障(self):
        rc, calls, model = self.steps(1)
        self.assertEqual(rc, 1)
        self.assertEqual(calls, ["packet.py"] * (1 + len(daily.PACKET_RETRY_MINUTES)))
        model.assert_not_called()


class TestDecidePromptFieldSemantics(unittest.TestCase):
    """suggest_qty 是建議調節（賣出）股數，不是持有目標；燈號必賣由 lamp_exits 給出。"""

    def text(self, name):
        with open(os.path.join(os.path.dirname(daily.__file__), "prompts", name),
                  encoding="utf-8") as fh:
            return fh.read()

    def test_決策提示寫明欄位語意與燈號規則(self):
        text = daily.render_prompt(self.text("decide.md"), "P", "E", "D", "2026-10-12")
        for needle in ("建議調節（賣出）股數", "不是持有目標", "持有 − suggest_qty",
                       "lamp_exits", "確認無燈號", "unknown", "未經複盤", "只適用減碼"):
            self.assertIn(needle, text)

    def test_決策提示要求依前提套用準則並回報(self):
        text = daily.render_prompt(self.text("decide.md"), "P", "E", "D", "2026-10-12")
        for needle in ("前提不成立時", "rule_feedback", "refs_read", "premise_unmet",
                       "不能用來放寬硬邊界"):
            self.assertIn(needle, text)

    def test_複盤提示要求處理準則回報並維持前提原因欄位(self):
        text = daily.render_review_prompt(self.text("review.md"), "R", "RULES", "DOC", "2026-10-09")
        for needle in ("準則回報", "**前提**", "**原因**", "**前提不成立時**"):
            self.assertIn(needle, text)

    def test_複盤提示要求處理待複盤事項(self):
        text = daily.render_review_prompt(self.text("review.md"), "R", "RULES", "DOC", "2026-10-09")
        self.assertIn("待複盤事項", text)


class TestReviewSince(unittest.TestCase):
    """複盤區間從上次**成功**複盤的隔天起算——某次複盤失敗時，那幾天的案例
    不會永遠掉出 7 天視窗（2026-10-02 實錄）。輸入是已完成的複盤迄日。"""

    def test_從上次成功複盤隔天起算(self):
        self.assertEqual(daily.review_since(["2026-09-04", "2026-09-27"], "2026-10-09"),
                         "2026-09-28")

    def test_沒有前次複盤_用預設視窗(self):
        self.assertIsNone(daily.review_since([], "2026-10-09"))

    def test_上次複盤太久以前_最多回看28天(self):
        self.assertEqual(daily.review_since(["2026-06-01"], "2026-10-09"), "2026-09-12")

    def test_上次複盤就在近期_不比預設視窗短(self):
        self.assertIsNone(daily.review_since(["2026-10-08"], "2026-10-09"))


class TestCompletedReviews(unittest.TestCase):
    """哪些複盤算完成：成功紀錄（completed.jsonl）為準；成功紀錄機制上線前的
    檢討檔（9/04、9/11、9/27）保守兼容。之後只有檢討檔、沒有成功紀錄的＝失敗嘗試。"""

    DOCS = ["2026-09-04.md", "2026-09-27.md", "2026-10-08-learning.md", "README.md"]

    def test_上線前的檢討檔算完成(self):
        self.assertEqual(daily.completed_reviews([], self.DOCS), ["2026-09-04", "2026-09-27"])

    def test_上線後只有檢討檔沒有成功紀錄_不算完成(self):
        done = daily.completed_reviews([], self.DOCS + ["2026-10-09.md"])
        self.assertNotIn("2026-10-09", done)
        self.assertEqual(daily.review_since(done, "2026-10-16"), "2026-09-28")

    def test_成功紀錄推進起日(self):
        done = daily.completed_reviews([{"until": "2026-10-09", "ok": True}],
                                       self.DOCS + ["2026-10-09.md"])
        self.assertEqual(done[-1], "2026-10-09")
        self.assertEqual(daily.review_since(done, "2026-10-23"), "2026-10-10")

    def test_壞紀錄不算(self):
        done = daily.completed_reviews([{"until": "2026-10-09", "ok": False}, {"ts": "x"},
                                        {"until": "not-a-date", "ok": True}], [])
        self.assertEqual(done, [])


COMPLETE_DOC = "\n".join(f"{h}\n無\n" for h in (
    "## 流程稽核", "## 流程錯誤與修正", "## 建議升閘門", "## 準則變更清單", "## 下週要觀察什麼"))


class TestReviewRecordsOnlyOnSuccess(unittest.TestCase):
    """失敗的複盤嘗試即使已寫出檢討檔，也不能留下成功紀錄、不能推進下次起日。"""

    DATE = "2026-10-09"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "state")
        self.docs = os.path.join(self.tmp, "docs")
        os.makedirs(os.path.join(self.docs, "decision-reviews"))
        self.rules = os.path.join(self.docs, "decision-rules.md")
        with open(self.rules, "w", encoding="utf-8") as fh:
            fh.write("# 決策準則\n\n### R-001 甲\n內容\n")
        with open(os.path.join(self.docs, "decision-reviews", "2026-09-27.md"), "w") as fh:
            fh.write("舊的已完成複盤")

    def run_review(self, rc, break_rules=False):
        import packet
        import gates
        doc = daily.review_doc_path(self.rules, self.DATE)

        def fake_model(mode, prompt, model, tools=None, cwd=None, **kw):
            with open(doc, "w", encoding="utf-8") as fh:
                fh.write("模型先寫出的檢討記錄\n" + COMPLETE_DOC)
            if break_rules:
                with open(self.rules, "w", encoding="utf-8") as fh:
                    fh.write("# 決策準則\n（編號被刪光）\n")
            return rc, "結論"
        noop = lambda *a, **k: None
        with mock.patch.object(daily, "STATE", self.state), \
             mock.patch.object(daily, "in_window", return_value=True), \
             mock.patch.object(daily, "run", lambda mode, *a: 0), \
             mock.patch.object(daily, "ask_model", fake_model), \
             mock.patch.object(daily, "notify", noop), \
             mock.patch.object(daily, "log", noop), \
             mock.patch.object(daily, "commit_files", noop), \
             mock.patch.object(packet, "RULES_PATH", self.rules), \
             mock.patch.object(gates, "default_path",
                               return_value=os.path.join(self.tmp, "gates.json")):
            result = daily.review(self.DATE)
            records = daily.load_review_records()
        done = daily.completed_reviews(records, os.listdir(os.path.dirname(doc)))
        return result, records, done, os.path.exists(doc)

    def test_模型非零離開_檔案留著但不算完成(self):
        result, records, done, doc_left = self.run_review(rc=1)
        self.assertEqual(result, 1)
        self.assertTrue(doc_left)                      # 不刪失敗檔
        self.assertEqual(records, [])
        self.assertEqual(daily.review_since(done, "2026-10-16"), "2026-09-28")

    def test_準則被改壞_還原且不算完成(self):
        result, records, done, doc_left = self.run_review(rc=0, break_rules=True)
        self.assertEqual(result, 1)
        self.assertTrue(doc_left)
        self.assertEqual(records, [])
        self.assertIn("R-001", open(self.rules, encoding="utf-8").read())
        self.assertEqual(daily.review_since(done, "2026-10-16"), "2026-09-28")

    def test_成功才寫紀錄_記下涵蓋區間(self):
        result, records, done, _ = self.run_review(rc=0)
        self.assertEqual(result, 0)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["until"], self.DATE)
        self.assertEqual(records[0]["since"], "2026-09-28")
        self.assertTrue(records[0]["ok"])
        self.assertEqual(done[-1], self.DATE)


class TestDecisionCli(unittest.TestCase):
    """ARK_DECISION_CLI：claude（預設）或 codex。不論哪支，決策層都只產出決策 JSON，
    送單永遠是後面 execute.py 的事——codex 那支一定是唯讀沙箱。"""

    PROMPT = "你是 ark-agent 的決策層"

    def test_claude指令_不讀個人設定_工具只剩指定的(self):
        """實測：不隔離時載入 ~/.claude 的 plugins／MCP／CLAUDE.md，fable 每次固定開銷 $0.47→$0.21；
        --tools 讓 Bash 等工具根本不存在（原本只是沒放行）"""
        cmd = daily.model_command("claude", self.PROMPT, "fable", daily.DECIDE_TOOLS)
        self.assertEqual(cmd, ["claude", "-p", self.PROMPT, "--model", "fable",
                               "--setting-sources", "project", "--strict-mcp-config",
                               "--disable-slash-commands",
                               "--tools", "Read", "Write", "WebSearch", "WebFetch",
                               "--allowedTools", "Read", "Write", "WebSearch", "WebFetch",
                               "--permission-mode", "acceptEdits", "--output-format", "text"])
        self.assertNotIn("Bash", cmd)
        self.assertNotIn("--bare", cmd)          # 實測 --bare 下 WebSearch／Write 開不出來

    def test_claude指令_有設effort才帶上(self):
        cmd = daily.model_command("claude", self.PROMPT, "claude-fable-5-2",
                                  daily.DECIDE_TOOLS, effort="xhigh")
        i = cmd.index("--effort")
        self.assertEqual(cmd[i + 1], "xhigh")
        self.assertNotIn("--effort", daily.model_command("claude", self.PROMPT, "fable",
                                                         daily.DECIDE_TOOLS, effort=""))

    def test_claude複盤工具組含Edit(self):
        cmd = daily.model_command("claude", self.PROMPT, "fable", daily.REVIEW_TOOLS)
        i = cmd.index("--tools")
        self.assertEqual(cmd[i + 1:i + 5], ["Read", "Write", "Edit", "Agent"])   # Agent 只為叫核對子代理
        self.assertEqual(cmd[i + 5], "--allowedTools")

    def test_codex用exec_唯讀沙箱_不讀個人設定(self):
        cmd = daily.model_command("codex", self.PROMPT, "gpt-5", daily.DECIDE_TOOLS)
        self.assertEqual(cmd[:2], ["codex", "exec"])
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        self.assertIn("--ignore-user-config", cmd)
        self.assertIn("--skip-git-repo-check", cmd)
        self.assertEqual(cmd[cmd.index("-m") + 1], "gpt-5")

    def test_codex推理強度寫死xhigh(self):
        """實測：--ignore-user-config 下推理強度預設是 none"""
        for model in (None, "gpt-5"):
            cmd = daily.model_command("codex", self.PROMPT, model, daily.DECIDE_TOOLS)
            overrides = [cmd[i + 1] for i, a in enumerate(cmd[:-1]) if a == "-c"]
            self.assertIn('model_reasoning_effort="xhigh"', overrides)
            self.assertIn('web_search="live"', overrides)
        self.assertEqual(cmd[-1], self.PROMPT)

    def test_codex未設模型就不帶m(self):
        cmd = daily.model_command("codex", self.PROMPT, None, daily.DECIDE_TOOLS)
        self.assertNotIn("-m", cmd)
        self.assertNotIn("--model", cmd)

    def test_codex決策層不得有寫入或免沙箱旗標(self):
        """不變量：決策層只輸出 JSON。寫入沙箱或略過沙箱，模型就有機會自己送單"""
        for model in (None, "gpt-5"):
            cmd = daily.model_command("codex", self.PROMPT, model, daily.DECIDE_TOOLS)
            joined = " ".join(cmd[:-1])                  # 最後一個是提示本文
            for banned in ("workspace-write", "danger-full-access",
                           "--dangerously-bypass-approvals-and-sandbox", "--yolo",
                           "--full-auto", "--approve-for-me", "--not-so-yolo"):
                self.assertNotIn(banned, joined)
            self.assertEqual(cmd.count("--sandbox"), 1)
            self.assertNotIn("-s", cmd)

    def test_codex不接複盤的寫入工具(self):
        with self.assertRaises(ValueError):
            daily.model_command("codex", self.PROMPT, None, daily.REVIEW_TOOLS)

    def test_未知CLI報錯(self):
        with self.assertRaises(ValueError):
            daily.model_command("gemini", self.PROMPT, None, daily.DECIDE_TOOLS)

    def test_預設值_未設時走claude與fable(self):
        self.assertEqual(daily.model_settings({}), ("claude", "fable", "fable"))
        self.assertEqual(daily.model_settings({"ARK_DECISION_CLI": " "}),
                         ("claude", "fable", "fable"))

    def test_claude模式沿用ARK_DECISION_MODEL(self):
        self.assertEqual(daily.model_settings({"ARK_DECISION_MODEL": "opus"}),
                         ("claude", "opus", "opus"))

    def test_codex未設模型就用Codex預設(self):
        self.assertEqual(daily.model_settings({"ARK_DECISION_CLI": "codex"}),
                         ("codex", None, "fable"))

    def test_codex模式下複盤仍用claude的預設模型(self):
        self.assertEqual(daily.model_settings({"ARK_DECISION_CLI": "codex",
                                               "ARK_DECISION_MODEL": "gpt-5"}),
                         ("codex", "gpt-5", "fable"))

    def test_不認得的CLI在任何一步之前擋下(self):
        """trade 第一步就會寫 ARK App，設定錯不該走到那裡"""
        for mode in ("decide", "trade", "check"):
            with mock.patch.object(daily, "DECISION_CLI", "gemini"), \
                 mock.patch.object(daily.sys, "argv", ["daily.py", mode]), \
                 mock.patch.object(daily, "run") as run, \
                 mock.patch.object(daily, "notify", lambda *a, **k: None):
                self.assertEqual(daily.main(), 1, mode)
            run.assert_not_called()

    def test_preflight分流(self):
        self.assertEqual(daily.required_clis("claude"), (["claude"], []))
        self.assertEqual(daily.required_clis("codex"), (["codex"], ["claude"]))


class TestParseDecisionOutput(unittest.TestCase):
    def test_純JSON(self):
        self.assertEqual(daily.parse_decision_output('\n{"no_trade": true, "orders": []}\n'),
                         {"no_trade": True, "orders": []})

    def test_整段包在fence裡也認(self):
        self.assertEqual(daily.parse_decision_output('```json\n{"a": 1}\n```'), {"a": 1})

    def test_夾雜說明文字不認(self):
        with self.assertRaises(ValueError):
            daily.parse_decision_output('決策如下：\n{"a": 1}')

    def test_非物件不認(self):
        with self.assertRaises(ValueError):
            daily.parse_decision_output("[1, 2]")
        with self.assertRaises(ValueError):
            daily.parse_decision_output("")


class TestCheckFollowsDecisionCli(unittest.TestCase):
    """前置檢查找的是決策層用的那支 CLI；codex 模式缺 claude 只提醒（複盤要用），不擋"""

    def run_check(self, cli, present):
        notes, logs = [], []
        with mock.patch.object(daily, "DECISION_CLI", cli), \
             mock.patch.object(daily, "has_cli", side_effect=lambda n: n in present), \
             mock.patch.object(daily, "run", return_value=0), \
             mock.patch.object(daily, "notify", lambda mode, msg: notes.append(msg)), \
             mock.patch.object(daily, "log", lambda mode, msg: logs.append(msg)), \
             mock.patch.object(daily.subprocess, "run",
                               return_value=mock.Mock(returncode=0)):
            rc = daily.check("simulation")
        return rc, notes, logs

    def test_claude模式找claude(self):
        rc, notes, _ = self.run_check("claude", {"codex"})
        self.assertEqual(rc, 1)
        self.assertIn("找不到 claude", notes[-1])

    def test_codex模式找codex(self):
        rc, notes, _ = self.run_check("codex", {"claude"})
        self.assertEqual(rc, 1)
        self.assertIn("找不到 codex", notes[-1])

    def test_codex模式缺claude只提醒(self):
        rc, notes, logs = self.run_check("codex", {"codex"})
        self.assertEqual(rc, 0)
        self.assertTrue(any("claude" in m and "review" in m for m in logs))


class TestCodexDecideStep(unittest.TestCase):
    """codex 的決策 JSON 從 stdout 來，由 daily.py 代寫決策檔，再交給 journal 驗"""

    DATE = "2026-10-16"

    def setUp(self):
        self.state = tempfile.mkdtemp()
        for sub in ("packets", "envelopes"):
            os.makedirs(os.path.join(self.state, sub))
            with open(os.path.join(self.state, sub, f"{self.DATE}.json"), "w") as fh:
                fh.write("{}")

    def decide(self, output, rc=0):
        calls, prompts = [], []

        def fake_model(mode, prompt, model, tools=None, cwd=None, cli=None):
            prompts.append((prompt, model, cli))
            return rc, output
        with mock.patch.object(daily, "STATE", self.state), \
             mock.patch.object(daily, "DECISION_CLI", "codex"), \
             mock.patch.object(daily, "DECISION_MODEL", None), \
             mock.patch.object(daily, "run", lambda mode, *a: calls.append(a) or 0), \
             mock.patch.object(daily, "ask_model", fake_model), \
             mock.patch.object(daily, "check_decision", lambda mode, path: (0, [])), \
             mock.patch.object(daily, "notify", lambda *a, **k: None):
            result = daily._decide_steps("decide", self.DATE, "simulation", False, None)
        return result, calls, prompts

    def decision_path(self):
        return os.path.join(self.state, "decisions", f"{self.DATE}.json")

    def test_stdout的JSON寫成決策檔再交journal驗(self):
        result, calls, prompts = self.decide('{"date": "2026-10-16", "no_trade": true, "orders": []}')
        self.assertEqual(result, 0)
        with open(self.decision_path(), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["no_trade"], True)
        self.assertEqual(calls[-1][1:], ("record", self.decision_path()))
        prompt, model, cli = prompts[0]
        self.assertEqual(cli, "codex")
        self.assertIsNone(model)
        self.assertIn("唯讀沙箱", prompt)
        self.assertIn(self.decision_path(), prompt)

    def test_輸出不是JSON就停_不寫檔不送單(self):
        result, calls, _ = self.decide("我決定今天不動。")
        self.assertEqual(result, 1)
        self.assertFalse(os.path.exists(self.decision_path()))
        self.assertFalse(any(str(c[0]).endswith(("journal.py", "execute.py")) for c in calls))

    def test_codex非零離開不降級(self):
        """接手模型是 claude 的模型名，codex 撞牆時不能拿它重試"""
        result, _, prompts = self.decide("/usage-credits", rc=1)
        self.assertEqual(result, 1)
        self.assertEqual(len(prompts), 1)


class TestAskModelProcess(unittest.TestCase):
    """實測：codex exec 見到非 TTY 的 stdin 會讀到 EOF 才開始，繼承到不會關的 pipe 就永遠卡住"""

    def call(self, cli):
        proc = mock.Mock(returncode=0, stdout='{"a": 1}', stderr="進度")
        with mock.patch.object(daily.subprocess, "run", return_value=proc) as run, \
             mock.patch.object(daily, "log", lambda *a, **k: None):
            rc, out = daily.ask_model("decide", "提示", None if cli == "codex" else "fable",
                                      cli=cli)
        return rc, out, run.call_args.kwargs

    def test_stdin一律接devnull(self):
        for cli in ("claude", "codex"):
            _, _, kw = self.call(cli)
            self.assertIs(kw["stdin"], daily.subprocess.DEVNULL, cli)

    def test_codex的stderr不混進回傳的決策輸出(self):
        rc, out, kw = self.call("codex")
        self.assertIs(kw["stderr"], daily.subprocess.PIPE)
        self.assertEqual(out, '{"a": 1}')

    def test_找不到CLI回127(self):
        with mock.patch.object(daily.subprocess, "run", side_effect=FileNotFoundError), \
             mock.patch.object(daily, "log", lambda *a, **k: None):
            self.assertEqual(daily.ask_model("decide", "提示", None, cli="codex"), (127, ""))


class TestKeychainApiKey(unittest.TestCase):
    """ARK_ANTHROPIC_KEYCHAIN：claude -p 改走 API Key，Key 從 Keychain 讀、只給子程序"""

    def test_未設定就繼承環境(self):
        self.assertIsNone(daily.model_env("claude", "", {"A": "1"}, read_key=None))

    def test_codex不帶Key(self):
        self.assertIsNone(daily.model_env("codex", "svc", {"A": "1"},
                                          read_key=lambda s: "sk-x"))

    def test_有設定就注入Key且不動原環境(self):
        base = {"A": "1"}
        env = daily.model_env("claude", "svc", base, read_key=lambda s: f"key-of-{s}")
        self.assertEqual(env, {"A": "1", "ANTHROPIC_API_KEY": "key-of-svc"})
        self.assertNotIn("ANTHROPIC_API_KEY", base)

    def test_讀Keychain失敗就報錯(self):
        done = mock.Mock(returncode=44, stdout="", stderr="could not be found")
        with mock.patch.object(daily.subprocess, "run", return_value=done):
            with self.assertRaises(RuntimeError):
                daily.read_keychain("svc")

    def test_Keychain項目為空也算失敗(self):
        done = mock.Mock(returncode=0, stdout="\n", stderr="")
        with mock.patch.object(daily.subprocess, "run", return_value=done):
            with self.assertRaises(RuntimeError):
                daily.read_keychain("svc")

    def test_ask_model把Key交給claude子程序(self):
        proc = mock.Mock(returncode=0, stdout="ok", stderr="")
        with mock.patch.object(daily, "API_KEY_KEYCHAIN", "svc"), \
             mock.patch.object(daily, "read_keychain", return_value="sk-test"), \
             mock.patch.object(daily.subprocess, "run", return_value=proc) as run, \
             mock.patch.object(daily, "log", lambda *a, **k: None):
            daily.ask_model("decide", "提示", "fable")
        self.assertEqual(run.call_args.kwargs["env"]["ANTHROPIC_API_KEY"], "sk-test")

    def test_ask_model讀不到Key就不呼叫claude也不退回訂閱(self):
        notes = []
        with mock.patch.object(daily, "API_KEY_KEYCHAIN", "svc"), \
             mock.patch.object(daily, "read_keychain", side_effect=RuntimeError("Keychain 讀不到 'svc'")), \
             mock.patch.object(daily.subprocess, "run") as run, \
             mock.patch.object(daily, "notify", lambda mode, msg: notes.append(msg)), \
             mock.patch.object(daily, "log", lambda *a, **k: None):
            rc, out = daily.ask_model("decide", "提示", "fable")
        self.assertNotEqual(rc, 0)
        run.assert_not_called()
        self.assertIn("Keychain", notes[-1])

    def test_前置檢查會驗Keychain讀得到(self):
        notes = []
        with mock.patch.object(daily, "API_KEY_KEYCHAIN", "svc"), \
             mock.patch.object(daily, "read_keychain", side_effect=RuntimeError("Keychain 讀不到 'svc'")), \
             mock.patch.object(daily, "has_cli", return_value=True), \
             mock.patch.object(daily, "run", return_value=0), \
             mock.patch.object(daily, "notify", lambda mode, msg: notes.append(msg)), \
             mock.patch.object(daily, "log", lambda *a, **k: None), \
             mock.patch.object(daily.subprocess, "run", return_value=mock.Mock(returncode=0)):
            self.assertEqual(daily.check("simulation"), 1)
        self.assertIn("Keychain", notes[-1])


class TestPacketRetry(unittest.TestCase):
    """2026-11-03：方舟伺服器「系統異常」讓布局自選頁 10:00 載不出來，決策包失敗後整天沒交易，
    13:24 再跑就好了；通知只寫「決策包產生失敗」，看不出原因。"""

    TRACE = ("刷新布局自選（策略 › ETF價值區）…\n"
             "Traceback (most recent call last):\n"
             '  File "ark.py", line 377, in wait_for\n'
             "    raise RuntimeError(f\"等待逾時：{what}\")\n"
             "RuntimeError: 等待逾時：進入布局自選頁\n")

    def test_原因取最後一行並去掉例外類別(self):
        self.assertEqual(daily.failure_reason(self.TRACE), "等待逾時：進入布局自選頁")

    def test_登出的原因也讀得到(self):
        text = "ark.ArkLoggedOut: ARK 已登出（停在登入頁）——請先在 App 登入再重跑\n"
        self.assertIn("已登出", daily.failure_reason(text))
        self.assertFalse(daily.retryable(daily.failure_reason(text)))

    def test_沒有輸出回空字串(self):
        self.assertEqual(daily.failure_reason("\n\n"), "")

    def run_retry(self, results, mode="decide", window=True):
        notes, sleeps = [], []
        self.restarts = []
        with mock.patch.object(daily, "_run_packet", side_effect=results) as rp, \
             mock.patch.object(daily, "in_window", return_value=window), \
             mock.patch.object(daily.time, "sleep", lambda s: sleeps.append(s)), \
             mock.patch.object(daily, "restart_ark", lambda m: self.restarts.append(m)), \
             mock.patch.object(daily, "notify", lambda m, msg: notes.append(msg)):
            out = daily.packet_with_retry(mode)
        return out, rp.call_count, sleeps, notes

    def test_每次重試前先重啟App(self):
        """2026-11-09：運算頁「載入失敗」蓋住入口，等 10 分再試三次都一樣，重啟 App 才好"""
        self.run_retry([(1, "等待逾時：進入位階運算機")] * 3)
        self.assertEqual(self.restarts, ["decide"] * len(daily.PACKET_RETRY_MINUTES))

    def test_不重試就不重啟(self):
        self.run_retry([(1, "ARK 已登出（停在登入頁）")])
        self.assertEqual(self.restarts, [])
        self.run_retry([(1, "等待逾時")] * 3, window=False)
        self.assertEqual(self.restarts, [])

    def test_失敗後重試成功(self):
        out, calls, sleeps, notes = self.run_retry([(1, "等待逾時：進入布局自選頁"), (0, "")])
        self.assertEqual(out, (0, ""))
        self.assertEqual(calls, 2)
        self.assertEqual(sleeps, [daily.PACKET_RETRY_MINUTES[0] * 60])
        self.assertIn("等待逾時", notes[0])

    def test_重試次數有上限(self):
        fail = (1, "等待逾時")
        out, calls, _, _ = self.run_retry([fail] * 10)
        self.assertEqual(out, fail)
        self.assertEqual(calls, 1 + len(daily.PACKET_RETRY_MINUTES))

    def test_登出不重試(self):
        out, calls, sleeps, _ = self.run_retry([(1, "ARK 已登出（停在登入頁）")])
        self.assertEqual(calls, 1)
        self.assertEqual(sleeps, [])

    def test_休市不重試(self):
        out, calls, _, _ = self.run_retry([(daily.PACKET_MARKET_CLOSED, "")])
        self.assertEqual(calls, 1)

    def test_時窗過了就不再重試(self):
        out, calls, _, _ = self.run_retry([(1, "等待逾時")] * 3, window=False)
        self.assertEqual(calls, 1)

    def test_手動一場trade不重試(self):
        out, calls, _, _ = self.run_retry([(1, "等待逾時")] * 3, mode="trade")
        self.assertEqual(calls, 1)


class TestDecisionRetry(unittest.TestCase):
    """使用者 2026-11-25：決策違反硬閘門要退回模型重想，不是一次失敗就整天不交易。
    鎖定前先只驗不鎖（journal.py check），違規清單附進提示再叫一次模型。"""

    DATE = "2026-11-25"

    def setUp(self):
        self.state = tempfile.mkdtemp()
        for sub in ("packets", "envelopes"):
            os.makedirs(os.path.join(self.state, sub))
            with open(os.path.join(self.state, sub, f"{self.DATE}.json"), "w") as fh:
                fh.write("{}")

    def path(self, name=None):
        return os.path.join(self.state, "decisions", name or f"{self.DATE}.json")

    def decide(self, checks, window=True):
        """checks：每次檢查的 (離開碼, 違規清單)，依序回傳。"""
        prompts, runs, results = [], [], list(checks)

        def fake_model(mode, prompt, model, tools=None, cwd=None, cli=None):
            prompts.append(prompt)
            with open(self.path(), "w", encoding="utf-8") as fh:
                json.dump({"date": self.DATE, "orders": [], "n": len(prompts)}, fh)
            return 0, "ok"
        with mock.patch.object(daily, "STATE", self.state), \
             mock.patch.object(daily, "DECISION_CLI", "claude"), \
             mock.patch.object(daily, "packet_with_retry", lambda mode: (0, "")), \
             mock.patch.object(daily, "classify_risk_exit", lambda rc: daily.PROCEED), \
             mock.patch.object(daily, "run", lambda mode, *a: runs.append(a) or 0), \
             mock.patch.object(daily, "ask_model", fake_model), \
             mock.patch.object(daily, "check_decision", lambda mode, p: results.pop(0)), \
             mock.patch.object(daily, "in_window", lambda mode: window), \
             mock.patch.object(daily, "notify", lambda *a, **k: None):
            result = daily._decide_steps("decide", self.DATE, "simulation", False, None)
        records = [a for a in runs if str(a[0]).endswith("journal.py")]
        return result, prompts, records

    def test_違規退回後改好就鎖定(self):
        result, prompts, records = self.decide([(2, ["調節順位：跳過了能成單的 3044"]), (0, [])])
        self.assertEqual(result, 0)
        self.assertEqual(len(prompts), 2)
        self.assertIn("跳過了能成單的 3044", prompts[1])
        self.assertIn(self.path(f"{self.DATE}.rejected-1.json"), prompts[1])
        with open(self.path(f"{self.DATE}.rejected-1.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["n"], 1)              # 被退回的第一版留檔
        self.assertEqual(len(records), 1)                      # 只鎖定改好的那一版

    def test_退回次數用完就停_不鎖不送(self):
        bad = (2, ["參考調節 1,232 未被賣單覆蓋"])
        result, prompts, records = self.decide([bad] * (1 + daily.DECISION_RETRIES))
        self.assertEqual(result, 1)
        self.assertEqual(len(prompts), 1 + daily.DECISION_RETRIES)
        self.assertEqual(records, [])
        self.assertFalse(os.path.exists(self.path()))           # 不留違規版冒充當日決策

    def test_時窗過了不再重想(self):
        result, prompts, records = self.decide([(2, ["x"])], window=False)
        self.assertEqual(result, 1)
        self.assertEqual(len(prompts), 1)
        self.assertEqual(records, [])

    def test_檢查程式本身故障不重想(self):
        result, prompts, records = self.decide([(1, [])])
        self.assertEqual(result, 1)
        self.assertEqual(len(prompts), 1)
        self.assertEqual(records, [])


REPORT = """複盤區間 2026-11-23 ～ 2026-11-25　案例 2 則

## 流程稽核總表
- 2026-11-24　決策包：調節日沒讀到任何逐檔建議調節

## 2026-11-24　紀律分 100%
## 2026-11-25　紀律分 100%
"""


class TestReviewDocGate(unittest.TestCase):
    """使用者 2026-11-25：複盤也要硬閘門——漏回應稽核或缺段落就退回重寫。"""

    def test_從報告讀出案例日與稽核失敗(self):
        dates, fails = daily.report_items(REPORT)
        self.assertEqual(dates, ["2026-11-24", "2026-11-25"])
        self.assertEqual(fails, [("2026-11-24", "決策包")])

    def test_完整的檢討記錄通過(self):
        doc = ("## 11-24\n## 11/25\n" + COMPLETE_DOC.replace(
            "## 流程稽核\n無", "## 流程稽核\n- 11-24 決策包：先讀庫存後運算，已修"))
        self.assertEqual(daily.review_doc_violations(doc, *daily.report_items(REPORT)), [])

    def test_缺段落與漏回應都列出(self):
        v = daily.review_doc_violations("## 2026-11-24\n## 流程稽核\n無\n", *daily.report_items(REPORT))
        self.assertTrue(any("## 建議升閘門" in x for x in v))
        self.assertTrue(any("2026-11-25" in x for x in v))          # 案例日沒寫到
        self.assertTrue(any("決策包" in x for x in v))              # 稽核 ❌ 沒回應


class TestReviewRetry(unittest.TestCase):
    DATE = "2026-11-27"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "reviews"))
        with open(os.path.join(self.state, "reviews", f"{self.DATE}.txt"), "w", encoding="utf-8") as fh:
            fh.write(REPORT)
        self.docs = os.path.join(self.tmp, "docs")
        os.makedirs(os.path.join(self.docs, "decision-reviews"))
        self.rules = os.path.join(self.docs, "decision-rules.md")
        with open(self.rules, "w", encoding="utf-8") as fh:
            fh.write("# 決策準則\n\n### R-001 甲\n內容\n")

    def run_review(self, docs):
        import packet
        import gates
        doc = daily.review_doc_path(self.rules, self.DATE)
        prompts, kws = [], []

        def fake_model(mode, prompt, model, tools=None, cwd=None, **kw):
            prompts.append(prompt)
            kws.append(kw)
            with open(doc, "w", encoding="utf-8") as fh:
                fh.write(docs[min(len(prompts), len(docs)) - 1])
            return 0, "結論"
        noop = lambda *a, **k: None
        with mock.patch.object(daily, "STATE", self.state), \
             mock.patch.object(daily, "in_window", return_value=True), \
             mock.patch.object(daily, "run", lambda mode, *a: 0), \
             mock.patch.object(daily, "ask_model", fake_model), \
             mock.patch.object(daily, "notify", noop), \
             mock.patch.object(daily, "log", noop), \
             mock.patch.object(daily, "commit_files", noop), \
             mock.patch.object(packet, "RULES_PATH", self.rules), \
             mock.patch.object(gates, "default_path",
                               return_value=os.path.join(self.tmp, "gates.json")):
            result = daily.review(self.DATE)
            records = daily.load_review_records()
        return result, prompts, kws, records

    GOOD = "## 11-24\n## 11-25\n" + COMPLETE_DOC.replace("## 流程稽核\n無", "## 流程稽核\n11-24 決策包：已修")

    def test_缺漏就退回補寫_補齊才算完成(self):
        result, prompts, kws, records = self.run_review(["只寫了一句", self.GOOD])
        self.assertEqual(result, 0)
        self.assertEqual(len(prompts), 2)
        self.assertIn("## 流程稽核", prompts[1])
        self.assertTrue(records and records[-1]["ok"])
        self.assertIn("process-verifier", kws[0]["agents"])            # 帶 Haiku 子代理

    def test_退回次數用完仍缺_不算完成(self):
        result, prompts, _, records = self.run_review(["只寫了一句"])
        self.assertEqual(result, 1)
        self.assertEqual(len(prompts), 1 + daily.REVIEW_RETRIES)
        self.assertEqual(records, [])


class TestReviewAgents(unittest.TestCase):
    def test_複盤可叫Haiku子代理且子代理只讀(self):
        cmd = daily.model_command("claude", "p", "fable", daily.REVIEW_TOOLS, agents=daily.REVIEW_AGENTS)
        agents = json.loads(cmd[cmd.index("--agents") + 1])
        self.assertEqual(agents["process-verifier"]["model"], "haiku")
        self.assertEqual(agents["process-verifier"]["tools"], ["Read"])
        self.assertIn("Agent", daily.REVIEW_TOOLS)
        self.assertNotIn("Agent", daily.DECIDE_TOOLS)

    def test_決策層不帶子代理(self):
        self.assertNotIn("--agents", daily.model_command("claude", "p", "fable", daily.DECIDE_TOOLS))
