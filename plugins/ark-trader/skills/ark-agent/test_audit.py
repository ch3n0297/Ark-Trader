"""每日流程稽核的純邏輯測試"""
import unittest

import audit

PACKET = {
    "hash": "sha256:abc",
    "ark": {"declared_count": 3,
            "holdings": {"00897": {"roi": 0.88, "suggest_qty": 118},
                         "3044": {"roi": 9.4, "suggest_qty": 2},
                         "00960": {"roi": 1.4, "suggest_qty": 23}}},
    "account": {"positions": {"00897": {"qty": 353}, "3044": {"qty": 8}, "00960": {"qty": 73}}},
    "market": {"quotes": {"00897": {"close": 13.82}, "3044": {"close": 453.0},
                          "00960": {"close": 21.0}}},
    "discipline": {"max_names": 30, "names_cap": "advisory", "adjust_required_before_buy": True,
                   "adjust_amount": 1232.0, "sellable": ["00897", "00960", "3044"],
                   "sell_priority": ["00897", "3044", "00960"], "buy_candidates": []},
    "news_scope": {"codes": ["00897", "3044", "00960"]},
}
ENVELOPE = {"packet_hash": "sha256:abc", "can_buy": True, "can_sell": True,
            "limits": {"min_trade_value": 1000.0},
            "tracks": {t: {"codes": []} for t in ("core", "satellite", "inherited", "frozen")}}
ORDER = {"action": "sell", "code": "00897", "qty": 90, "limit_low": 13.82, "limit_high": 13.88,
         "reason": "sell_priority 首位、獲利 +0.88%", "rules_applied": ["R-010"],
         "ark_basis": {"signal": "suggest_qty", "value": 118}}
DECISION = {"date": "2026-11-25", "packet_hash": "sha256:abc", "orders": [ORDER],
            "rationale": "調節日", "rules_applied": ["R-010"], "news_used": []}
EXECUTION = {"legs": [{"action": "sell", "code": "00897", "ok": True}]}
LOG = ["2026-11-25 14:30:34 [settle] ✅ 2026-11-25 盤後結算完成"]


def steps(**kw):
    args = dict(packet=PACKET, envelope=ENVELOPE, decision=DECISION, executions=[EXECUTION],
                fill={"fills": [1], "unfilled": []}, log_lines=LOG)
    args.update(kw)
    return {s["step"]: s for s in audit.audit_day("2026-11-25", **args)}


class TestAuditDay(unittest.TestCase):
    def test_流程完整全部通過(self):
        self.assertEqual(audit.failures(list(steps().values())), [])

    def test_重放1124_調節日讀不到逐檔建議(self):
        holdings = {c: {**h, "suggest_qty": None} for c, h in PACKET["ark"]["holdings"].items()}
        pk = {**PACKET, "ark": {**PACKET["ark"], "holdings": holdings},
              "discipline": {**PACKET["discipline"], "sell_priority": []}}
        s = steps(packet=pk)["決策包"]
        self.assertEqual(s["status"], audit.FAIL)
        self.assertIn("逐檔建議", s["detail"])
        self.assertIn("sell_priority", s["detail"])

    def test_決策單沒寫清楚(self):
        d = {**DECISION, "orders": [{**ORDER, "reason": ""}]}
        self.assertEqual(steps(decision=d)["決策"]["status"], audit.FAIL)

    def test_有單卻沒送單紀錄(self):
        self.assertEqual(steps(executions=[])["送單"]["status"], audit.FAIL)

    def test_當天的成交對回等隔日不算錯(self):
        s = steps(fill=None, settle_due=False)["成交對回"]
        self.assertEqual(s["status"], audit.PENDING)
        self.assertEqual(steps(fill=None)["成交對回"]["status"], audit.FAIL)

    def test_沒有盤後結算(self):
        self.assertEqual(steps(log_lines=[])["盤後結算"]["status"], audit.FAIL)

    def test_日誌有錯誤(self):
        s = steps(log_lines=LOG + ["2026-11-25 10:00:39 [decide] 🛑 決策包產生失敗"])["日誌錯誤"]
        self.assertEqual(s["status"], audit.FAIL)

    def test_退回重想後通過記在說明(self):
        s = steps(rejected=1)["決策"]
        self.assertEqual(s["status"], audit.OK)
        self.assertIn("退回重想 1 次", s["detail"])


class TestAdjustView(unittest.TestCase):
    def test_重放1125_跳過報酬率較高的3044與00960(self):
        v = audit.adjust_view(PACKET, ENVELOPE, DECISION)
        self.assertEqual([r["code"] for r in v["rows"]], ["3044", "00960", "00897"])
        self.assertEqual(v["skipped_higher_roi"], ["3044", "00960"])
        self.assertAlmostEqual(v["covered"], 90 * 13.82)

    def test_非調節日沒有對照(self):
        pk = {**PACKET, "discipline": {**PACKET["discipline"], "adjust_required_before_buy": False}}
        self.assertIsNone(audit.adjust_view(pk, ENVELOPE, DECISION))


class TestFundsLine(unittest.TestCase):
    POINTS = [{"date": "2026-11-23", "total": 129804.87, "cash": 17524.0},
              {"date": "2026-11-24", "total": 138641.59, "cash": 20256.0},
              {"date": "2026-11-25", "total": 132160.09, "cash": 21526.0}]

    def test_淨值變化與回撤(self):
        f = audit.funds_line(self.POINTS, "2026-11-25")
        self.assertAlmostEqual(f["change"], 132160.09 - 138641.59)
        self.assertAlmostEqual(f["drawdown"], 132160.09 / 138641.59 - 1)
        self.assertEqual(f["cash"], 21526.0)

    def test_沒有當日淨值(self):
        self.assertIsNone(audit.funds_line(self.POINTS, "2026-11-26"))


if __name__ == "__main__":
    unittest.main()
