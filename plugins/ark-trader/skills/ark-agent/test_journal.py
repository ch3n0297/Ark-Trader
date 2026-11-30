"""ark-agent 決策日誌純邏輯測試（不需要 Shioaji，任何平台可跑）"""
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import journal
import tracks

PACKET = {
    "date": "2026-08-10",
    "hash": "sha256:abc",
    "account": {"positions": {"2330": {"qty": 50, "avg_price": 2062.38},
                              "2308": {"qty": 30, "avg_price": 1822.57}}},
    "market": {"quotes": {"2330": {"close": 2380.0}, "2308": {"close": 1650.0},
                          "00876": {"close": 88.0}}},
    "discipline": {"max_names": 2, "adjust_required_before_buy": True,
                   "adjust_amount": 45882.0,
                   "sellable": ["2308", "2330"], "sell_priority": ["2308"],
                   "buy_candidates": ["00876"]},
    "news_scope": {"codes": ["00876", "2308", "2330", "0050"]},
}


def sell(code="2308", qty=30, low=1600.0, high=1700.0):
    return {"action": "sell", "code": code, "qty": qty,
            "limit_low": low, "limit_high": high}


def buy(code="00876", qty=100, low=85.0, high=90.0):
    return {"action": "buy", "code": code, "qty": qty,
            "limit_low": low, "limit_high": high}


def decision(orders, date="2026-08-10", packet_hash="sha256:abc"):
    return {"date": date, "packet_hash": packet_hash, "no_trade": not orders,
            "orders": orders, "rationale": "測試"}


class TestLockHash(unittest.TestCase):
    def test_鎖定雜湊排除lock欄(self):
        entry = decision([sell()])
        h = journal.lock_hash(entry)
        entry["lock"] = h
        self.assertEqual(journal.lock_hash(entry), h)       # 事後重算一致

    def test_改動orders後雜湊不同(self):
        a = decision([sell()])
        b = decision([sell(qty=10)])
        self.assertNotEqual(journal.lock_hash(a), journal.lock_hash(b))


class TestValidateOrders(unittest.TestCase):
    def test_合規單無違規(self):
        self.assertEqual(journal.validate_orders([sell()], PACKET), [])

    def test_賣出虧損中標的被拒絕(self):
        v = journal.validate_orders([sell(code="0057")], PACKET)
        self.assertTrue(any("0057" in x for x in v))

    def test_有參考調節時買單需賣單覆蓋(self):
        v = journal.validate_orders([buy()], PACKET)          # 只買不賣
        self.assertTrue(any("參考調節" in x for x in v))
        ok = journal.validate_orders([sell(), buy()], PACKET)  # 賣 30×1650=49,500 ≥ 45,882
        self.assertEqual(ok, [])

    def test_賣單估值不足仍算未覆蓋(self):
        v = journal.validate_orders([sell(qty=10), buy()], PACKET)   # 16,500 < 45,882
        self.assertTrue(any("參考調節" in x for x in v))

    def test_買進非價值區被拒絕(self):
        v = journal.validate_orders([sell(), buy(code="2330")], PACKET)
        self.assertTrue(any("價值區" in x for x in v))

    def test_超過檔數上限被拒絕(self):
        pk = {**PACKET, "discipline": {**PACKET["discipline"], "max_names": 2,
                                       "buy_candidates": ["00876", "0056"],
                                       "adjust_required_before_buy": False}}
        v = journal.validate_orders([buy("00876"), buy("0056", low=30.0, high=35.0)], pk)
        self.assertTrue(any("檔數" in x for x in v))          # 2 持股 + 2 新倉 > 2

    def test_檔數上限為建議時不擋超限買單(self):
        """ARK_NAMES_CAP=advisory：檔數公式只是參考，買幾檔由決策層判斷"""
        pk = {**PACKET, "discipline": {**PACKET["discipline"], "max_names": 2,
                                       "names_cap": "advisory",
                                       "buy_candidates": ["00876", "0056"],
                                       "adjust_required_before_buy": False}}
        v = journal.validate_orders([buy("00876"), buy("0056", low=30.0, high=35.0)], pk)
        self.assertFalse(any("檔數" in x for x in v))

    def test_既有超限不歸咎於本日決策(self):
        """小資組合可能一開始就超過檔數公式；只擋「讓檔數變得更糟」的單"""
        pk = {**PACKET, "discipline": {**PACKET["discipline"], "max_names": 1}}
        self.assertEqual(journal.validate_orders(
            [], {**pk, "discipline": {**pk["discipline"], "adjust_required_before_buy": False}}), [])
        self.assertEqual(journal.validate_orders([sell(qty=30), buy()], pk), [])  # 換股不更糟
        v = journal.validate_orders(
            [sell(qty=30), buy(), buy("0056", low=30.0, high=35.0)],
            {**pk, "discipline": {**pk["discipline"], "buy_candidates": ["00876", "0056"],
                                  "adjust_required_before_buy": False}})
        self.assertTrue(any("檔數" in x for x in v))                    # 變 3 檔就擋

    def test_賣光的檔不佔檔數(self):
        pk = {**PACKET, "discipline": {**PACKET["discipline"],
                                       "adjust_required_before_buy": False}}
        v = journal.validate_orders([sell(qty=30), buy()], pk)   # 2308 賣光後買 00876
        self.assertEqual(v, [])

    def test_代號不在資訊邊界內被拒絕(self):
        v = journal.validate_orders([sell(code="9999")], PACKET)
        self.assertTrue(any("news_scope" in x for x in v))

    def test_no_trade空單合法(self):
        """調節日有獲利部位可賣時空單不合法，見 TestAdjustDayGates"""
        pk = {**PACKET, "discipline": {**PACKET["discipline"], "adjust_required_before_buy": False}}
        self.assertEqual(journal.validate_orders([], pk), [])


ENVELOPE = {
    "packet_hash": "sha256:abc", "can_buy": True, "can_sell": True,
    "limits": {"per_order_cap": 200000.0, "daily_buy_cap": 400000.0,
               "daily_turnover_cap": 600000.0, "min_trade_value": 1000.0},
    "tracks": {
        "core": {"codes": ["2308"], "value": 49500.0},
        "satellite": {"codes": ["2330"], "allowlist": ["2330", "00631L", "6274", "3374"],
                      "value": 47600.0, "quota": 52755.5, "remaining": 5155.5,
                      "halted": False},
        "inherited": {"codes": [], "value": 0.0},
        "frozen": {"codes": [], "value": 0.0},
    },
    "satellite": {"stop_loss": -0.12, "candidates": [],
                  "name_cap_value": 24000.0, "sector_cap_value": 50000.0,
                  "sectors": {"2330": "半導體", "6274": "PCB-製造", "3374": "IC-封測"},
                  "sector_exposure": {"半導體": 47600.0},
                  "trim_candidates": []},
}
# 2330 虧損中（不在 sellable），且不必先調節——用來單獨檢驗軌道分流
LOSS_PACKET = {**PACKET, "discipline": {**PACKET["discipline"],
                                        "sellable": ["2308"],
                                        "adjust_required_before_buy": False}}


def sat(order):
    return {**order, "track": "satellite"}


def frz(order):
    return {**order, "track": "frozen"}


# 00911：15 股虧損中、市值低於最小金額、已不在 ARK 價值區；0053：碎片但仍掛價值
FROZEN_PACKET = {**LOSS_PACKET,
                 "account": {"positions": {**LOSS_PACKET["account"]["positions"],
                                           "00911": {"qty": 15, "avg_price": 55.67},
                                           "0053": {"qty": 2, "avg_price": 245.5}}},
                 "ark": {"holdings": {"00911": {"tiers": []}, "0053": {"tiers": ["價值"]}}},
                 "news_scope": {"codes": [*LOSS_PACKET["news_scope"]["codes"], "00911", "0053"]}}
FROZEN_ENVELOPE = {**ENVELOPE, "tracks": {**ENVELOPE["tracks"],
                                          "frozen": {"codes": ["00911", "0053"], "value": 1277.0}}}


class TestFrozenExit(unittest.TestCase):
    """凍結軌出場（使用者 2026-09-07 決定）：碎片只准整筆清掉，且已離開價值區。
    這是對「獲利才賣」的明示偏離，所以條件要收得很緊。"""

    def validate(self, orders):
        return journal.validate_orders(orders, FROZEN_PACKET, FROZEN_ENVELOPE)

    def test_整筆清掉已離開價值區的碎片可放行(self):
        self.assertEqual(self.validate([frz(sell(code="00911", qty=15,
                                                 low=51.0, high=53.0))]), [])

    def test_主軌賣同一檔仍被獲利才賣擋下(self):
        v = journal.validate_orders([sell(code="00911", qty=15, low=51.0, high=53.0)],
                                    FROZEN_PACKET, FROZEN_ENVELOPE)
        self.assertTrue(any("可調節" in x for x in v))

    def test_只賣一部分被拒(self):
        v = self.validate([frz(sell(code="00911", qty=10, low=51.0, high=53.0))])
        self.assertTrue(any("整筆" in x for x in v))

    def test_仍在價值區的碎片被拒(self):
        v = self.validate([frz(sell(code="0053", qty=2, low=240.0, high=250.0))])
        self.assertTrue(any("價值區" in x for x in v))

    def test_不在凍結軌的標的被拒(self):
        v = self.validate([frz(sell(code="2308", qty=30))])
        self.assertTrue(any("不在凍結軌" in x for x in v))

    def test_凍結軌不可買進(self):
        v = self.validate([frz(buy(code="00911", qty=10, low=51.0, high=53.0))])
        self.assertTrue(any("不可買進" in x for x in v))

    def test_缺執行邊界不放行(self):
        v = journal.validate_orders([frz(sell(code="00911", qty=15, low=51.0, high=53.0))],
                                    FROZEN_PACKET, None)
        self.assertTrue(any("執行邊界" in x for x in v))


class TestTrackRouting(unittest.TestCase):
    def validate(self, orders, packet=None, envelope=ENVELOPE):
        return journal.validate_orders(orders, packet or LOSS_PACKET, envelope)

    def test_衛星軌可賣虧損中的部位(self):
        """停損是衛星軌存在的理由——主軌的『獲利才賣』不該套到它身上"""
        self.assertEqual(self.validate([sat(sell(code="2330", qty=20,
                                                 low=2370.0, high=2390.0))]), [])

    def test_主軌賣虧損中部位仍被拒(self):
        v = self.validate([sell(code="2330", qty=20, low=2370.0, high=2390.0)])
        self.assertTrue(any("2330" in x for x in v))

    def test_衛星軌買進不受價值區限制(self):
        # 與本測試主題無關，關掉新的個股桶上限閘門
        env = {**ENVELOPE, "satellite": {**ENVELOPE["satellite"],
                                         "name_cap_value": None, "sector_cap_value": None}}
        self.assertEqual(self.validate([sat(buy(code="2330", qty=1,
                                                low=2370.0, high=2390.0))], envelope=env), [])

    def test_衛星軌買進超過配額被拒(self):
        v = self.validate([sat(buy(code="2330", qty=5, low=2370.0, high=2390.0))])
        self.assertTrue(any("配額" in x for x in v))     # 5×2380=11,900 > 5,155.5

    def test_已超額時仍可賣出減碼(self):
        """remaining 為負代表已超過配額，此時賣出正是唯一能修正的動作。
        用 net > remaining 判斷會把淨賣出也擋掉——開局整理將永遠無法通過。"""
        over = {**ENVELOPE, "tracks": {**ENVELOPE["tracks"],
                "satellite": {**ENVELOPE["tracks"]["satellite"],
                              "value": 119000.0, "remaining": -70106.0}}}
        orders = [sat(sell(code="2330", qty=8, low=2330.0, high=2430.0))] * 3
        self.assertEqual(self.validate(orders, envelope=over), [])

    def test_已超額時不得再買進(self):
        over = {**ENVELOPE, "tracks": {**ENVELOPE["tracks"],
                "satellite": {**ENVELOPE["tracks"]["satellite"],
                              "value": 119000.0, "remaining": -70106.0}}}
        v = self.validate([sat(buy(code="2330", qty=1, low=2370.0, high=2390.0))],
                          envelope=over)
        self.assertTrue(any("配額" in x for x in v))

    def test_買賣互抵後淨賣出可放行(self):
        """同日既買又賣時看淨額：淨賣出不增加曝險，不該被配額擋"""
        # 與本測試主題無關，關掉新的個股桶上限閘門
        over = {**ENVELOPE,
                "satellite": {**ENVELOPE["satellite"],
                              "name_cap_value": None, "sector_cap_value": None},
                "tracks": {**ENVELOPE["tracks"],
                "satellite": {**ENVELOPE["tracks"]["satellite"],
                              "value": 119000.0, "remaining": -70106.0}}}
        orders = [sat(sell(code="2330", qty=8, low=2330.0, high=2430.0)),
                  sat(buy(code="2330", qty=2, low=2370.0, high=2390.0))]
        self.assertEqual(self.validate(orders, envelope=over), [])

    def test_衛星軌標的須在白名單內(self):
        """白名單只認當日 ARK 候選、目前持有與 tracks.json 指定，程式不自己擴充"""
        pk = {**LOSS_PACKET,
              "news_scope": {"codes": LOSS_PACKET["news_scope"]["codes"] + ["2317"]},
              "market": {"quotes": {**LOSS_PACKET["market"]["quotes"],
                                    "2317": {"close": 200.0}}}}
        v = self.validate([sat(buy(code="2317", qty=10, low=195.0, high=205.0))], pk)
        self.assertTrue(any("白名單" in x for x in v))

    def test_已歸繼承軌的標的不可用個股桶加碼(self):
        """換軌是人的決定：個股桶對繼承軌標的加碼等於偷偷把它搬進停損軌"""
        env = {**ENVELOPE, "tracks": {
            **ENVELOPE["tracks"],
            "core": {"codes": [], "value": 0.0},
            "inherited": {"codes": ["2308"], "value": 49500.0},
            "satellite": {**ENVELOPE["tracks"]["satellite"],
                          "allowlist": [*ENVELOPE["tracks"]["satellite"]["allowlist"],
                                        "2308"]}}}
        v = self.validate([sat(buy(code="2308", qty=1, low=1810.0, high=1830.0))],
                          envelope=env)
        self.assertTrue(any("目前歸 inherited 軌" in x for x in v), v)

    def test_已歸繼承軌的標的仍可賣(self):
        """賣不會改變軌道歸屬，擋賣只會讓部位卡住"""
        env = {**ENVELOPE, "tracks": {
            **ENVELOPE["tracks"],
            "core": {"codes": [], "value": 0.0},
            "inherited": {"codes": ["2330"], "value": 47600.0}}}
        self.assertEqual(self.validate([sat(sell(code="2330", qty=20,
                                                 low=2370.0, high=2390.0))],
                                       envelope=env), [])

    def test_衛星軌部位不計入主軌檔數(self):
        """2330 歸衛星軌後，主軌只剩 2308 一檔，還買得下一檔"""
        pk = {**LOSS_PACKET, "discipline": {**LOSS_PACKET["discipline"],
                                            "max_names": 2}}
        self.assertEqual(self.validate([buy()], pk), [])
        without_track = journal.validate_orders([buy()], pk)     # 無 envelope
        self.assertTrue(any("檔數" in x for x in without_track))

    def test_缺執行邊界時衛星軌單一律拒絕(self):
        """沒有邊界就沒有配額與白名單可查，此時放行等於無條件繞過紀律"""
        v = journal.validate_orders(
            [sat(sell(code="2330", qty=20, low=2370.0, high=2390.0))], LOSS_PACKET)
        self.assertTrue(any("執行邊界" in x for x in v))

    def test_調節先行對衛星軌買單同樣適用(self):
        """ARK 的參考調節是帳戶級曝險訊號；衛星軌趁機加碼會讓總曝險失控"""
        v = self.validate([sat(buy(code="2330", qty=1, low=2370.0, high=2390.0))],
                          PACKET)
        self.assertTrue(any("參考調節" in x for x in v))

    def test_主軌不得買槓桿或反向ETF(self):
        """主軌不停損，標的必須會均值回歸。槓桿／反向 ETF 有波動耗損，盤整市
        會慢性失血且不保證回得來——沒有出場機制的軌道抱它是最糟的組合。
        它們在 ARK 的價值區裡是合法候選，所以得在這裡擋。"""
        pk = {**LOSS_PACKET,
              "discipline": {**LOSS_PACKET["discipline"],
                             "buy_candidates": ["00631L", "00632R", "0050"]},
              "news_scope": {"codes": LOSS_PACKET["news_scope"]["codes"]
                             + ["00631L", "00632R", "0050"]},
              "market": {"quotes": {**LOSS_PACKET["market"]["quotes"],
                                    "00631L": {"close": 34.7},
                                    "00632R": {"close": 10.0},
                                    "0050": {"close": 104.25}}}}
        for code in ("00631L", "00632R"):
            v = self.validate([buy(code=code, qty=100, low=30.0, high=40.0)], pk)
            self.assertTrue(any("槓桿" in x or "反向" in x for x in v), code)

    def test_主軌可買一般ETF(self):
        pk = {**LOSS_PACKET,
              "discipline": {**LOSS_PACKET["discipline"], "buy_candidates": ["0050"]},
              "news_scope": {"codes": LOSS_PACKET["news_scope"]["codes"] + ["0050"]},
              "market": {"quotes": {**LOSS_PACKET["market"]["quotes"],
                                    "0050": {"close": 104.25}}}}
        self.assertEqual(self.validate([buy(code="0050", qty=100,
                                            low=103.0, high=105.0)], pk), [])

    def test_衛星軌可買槓桿ETF(self):
        """衛星軌有 −12% 停損，槓桿的波動耗損有出場機制擋著，可以放行"""
        over = {**ENVELOPE, "tracks": {**ENVELOPE["tracks"],
                "satellite": {**ENVELOPE["tracks"]["satellite"],
                              "allowlist": ["2330", "00631L"], "remaining": 50000.0}}}
        pk = {**LOSS_PACKET,
              "market": {"quotes": {**LOSS_PACKET["market"]["quotes"],
                                    "00631L": {"close": 34.7}}}}
        v = self.validate([sat(buy(code="00631L", qty=100, low=34.0, high=35.0))],
                          pk, envelope=over)
        self.assertEqual(v, [])

    def test_未標軌道者視為主軌(self):
        self.assertEqual(journal.validate_orders([sell()], PACKET, ENVELOPE), [])


class TestSatelliteCaps(unittest.TestCase):
    """個股桶硬閘門：買單執行後單檔與同產業市值不得超過 envelope 給的金額。"""
    PACKET = {**LOSS_PACKET,
              "market": {"quotes": {**LOSS_PACKET["market"]["quotes"],
                                    "6274": {"close": 100.0}, "3374": {"close": 200.0}}}}
    ENV = {**ENVELOPE,
           "tracks": {**ENVELOPE["tracks"],
                      "satellite": {**ENVELOPE["tracks"]["satellite"], "remaining": 100000.0}}}

    def validate(self, orders):
        return journal.validate_orders(orders, self.PACKET, self.ENV)

    def test_新檔在上限內放行(self):
        self.assertEqual(self.validate([sat(buy(code="6274", qty=200, low=99.0, high=101.0))]), [])

    def test_買到超過單檔上限被拒(self):
        v = self.validate([sat(buy(code="6274", qty=250, low=99.0, high=101.0))])    # 25,000 > 24,000
        self.assertTrue(any("單檔上限" in x for x in v))

    def test_加碼既有部位以執行後市值計(self):
        v = self.validate([sat(buy(code="2330", qty=1, low=2370.0, high=2390.0))])
        # 持有 2330 50 股，無 last_price 故退用估價 2,380：50×2,380+2,380=121,380 > 24,000
        self.assertTrue(any("單檔上限" in x for x in v))

    def test_同檔拆單合計仍受單檔上限(self):
        """一次決策拆成兩張買單，執行後市值仍要合計計算，不能各自逃過上限"""
        v = self.validate([sat(buy(code="6274", qty=150, low=99.0, high=101.0)),
                           sat(buy(code="6274", qty=150, low=99.0, high=101.0))])  # 合計 30,000 > 24,000
        self.assertTrue(any("單檔上限" in x for x in v))

    def test_同產業合計超過產業上限被拒(self):
        env = {**self.ENV, "satellite": {**self.ENV["satellite"],
                                         "sectors": {**self.ENV["satellite"]["sectors"], "6274": "半導體"}}}
        v = journal.validate_orders([sat(buy(code="6274", qty=100, low=99.0, high=101.0))],
                                    self.PACKET, env)                                  # 47,600 + 10,000 > 50,000
        self.assertTrue(any("產業上限" in x for x in v))

    def test_沒有閘門值時不驗上限(self):
        env = {**self.ENV, "satellite": {**self.ENV["satellite"],
                                         "name_cap_value": None, "sector_cap_value": None}}
        v = journal.validate_orders([sat(buy(code="6274", qty=250, low=99.0, high=101.0))],
                                    self.PACKET, env)
        self.assertEqual(v, [])

    def test_賣單不驗上限(self):
        self.assertEqual(self.validate([sat(sell(code="2330", qty=5, low=2370.0, high=2390.0))]), [])


class TestRecordDecision(unittest.TestCase):
    def test_合規決策產生鎖定entry(self):
        entry, v = journal.record_decision(decision([sell()]), PACKET, [])
        self.assertEqual(v, [])
        self.assertEqual(entry["type"], "decision")
        self.assertTrue(entry["lock"].startswith("sha256:"))

    def test_packet_hash不符拒絕(self):
        entry, v = journal.record_decision(
            decision([sell()], packet_hash="sha256:old"), PACKET, [])
        self.assertIsNone(entry)
        self.assertTrue(any("packet_hash" in x for x in v))

    def test_違規未覆寫拒絕寫入(self):
        entry, v = journal.record_decision(decision([sell("0057")]), PACKET, [])
        self.assertIsNone(entry)
        self.assertTrue(v)

    def test_override寫入並記violations(self):
        entry, v = journal.record_decision(decision([sell("0057")]), PACKET, [],
                                           override=True)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["violations"], v)

    def test_同日第二筆決策標記為修訂(self):
        first, _ = journal.record_decision(decision([sell()]), PACKET, [])
        second, _ = journal.record_decision(decision([sell(qty=29)]), PACKET, [first])
        self.assertNotIn("amended", first)
        self.assertTrue(second["amended"])

    def test_evaluate只認第一筆(self):
        first, _ = journal.record_decision(decision([sell()]), PACKET, [])
        second, _ = journal.record_decision(decision([sell(qty=29)]), PACKET, [first])
        picked = journal.first_decision([first, second], "2026-08-10")
        self.assertIs(picked, first)

    def test_latest_decision取同日最後一筆(self):
        first, _ = journal.record_decision(decision([sell()]), PACKET, [])
        second, _ = journal.record_decision(decision([sell(qty=29)]), PACKET, [first])
        self.assertIs(journal.latest_decision([first, second], "2026-08-10"), second)
        self.assertIsNone(journal.latest_decision([first, second], "2026-08-11"))


class TestJournalIO(unittest.TestCase):
    def test_壞行略過不中斷(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "journal.jsonl")
            journal.append_entry({"type": "decision", "date": "2026-08-10"}, path)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write("{壞掉的 json\n")
            journal.append_entry({"type": "fill", "date": "2026-08-11"}, path)
            entries = journal.load_entries(path)
            self.assertEqual([e["type"] for e in entries], ["decision", "fill"])


class TestInferBuyPrice(unittest.TestCase):
    def test_均價反推買進成交價(self):
        # 原 50 股 @2062.38，買 10 股 @2380 → 新均價 (50*2062.38+10*2380)/60
        new_avg = (50 * 2062.38 + 10 * 2380.0) / 60
        got = journal.infer_buy_price(50, 2062.38, 60, new_avg)
        self.assertAlmostEqual(got, 2380.0, places=4)

    def test_原持股為零時即為新均價(self):
        self.assertAlmostEqual(journal.infer_buy_price(0, 0.0, 100, 88.0), 88.0)


class TestRawPositions(unittest.TestCase):
    """買進成交價由持倉均價 diff 反推，事前事後必須同一口徑（券商原值）。
    2026-09-04 實例：事前用 packet 的含手續費均價、事後用券商原值，0052 持股 185 股
    只買 21 股，每股 0.07 元的口徑差被放大成 0.6 元，反推價低於當日最低價。"""

    def test_有券商原值就用原值(self):
        got = journal.raw_positions({"0052": {"qty": 185, "avg_price": 62.28,
                                               "raw_avg_price": 62.21}})
        self.assertEqual(got, {"0052": {"qty": 185, "avg_price": 62.21}})

    def test_舊決策包沒有原值時退用換算均價(self):
        got = journal.raw_positions({"0052": {"qty": 185, "avg_price": 62.28}})
        self.assertEqual(got["0052"]["avg_price"], 62.28)

    def test_對回不受含費口徑污染(self):
        before = {"0052": {"qty": 185, "avg_price": 100.07, "raw_avg_price": 100.0}}
        after = {"0052": {"qty": 206, "avg_price": (185 * 100.0 + 21 * 101.0) / 206}}
        fills, _ = journal.match_fills([buy(code="0052", qty=21, low=100.5, high=101.5)],
                                       [], journal.raw_positions(before), after)
        self.assertAlmostEqual(fills[0]["price"], 101.0, places=6)


class TestMatchFills(unittest.TestCase):
    PL = [{"code": "2308", "quantity": 20, "price": 1660.0},
          {"code": "2308", "quantity": 10, "price": 1650.0}]

    def test_成交對回配對買賣單(self):
        before = {"2308": {"qty": 30, "avg_price": 1822.57}}
        after = {"00876": {"qty": 100, "avg_price": 88.0}}
        fills, unfilled = journal.match_fills(
            [sell(), buy()], self.PL, before, after)
        by_code = {f["code"]: f for f in fills}
        self.assertEqual(by_code["2308"]["qty"], 30)
        self.assertAlmostEqual(by_code["2308"]["price"], (20 * 1660 + 10 * 1650) / 30,
                               places=3)
        self.assertEqual(by_code["2308"]["source"], "profit_loss")
        self.assertAlmostEqual(by_code["00876"]["price"], 88.0)
        self.assertEqual(by_code["00876"]["source"], "position_diff")
        self.assertEqual(unfilled, [])

    def test_未成交列入unfilled(self):
        fills, unfilled = journal.match_fills([sell(code="2330", qty=10)], [], {}, {})
        self.assertEqual(fills, [])
        self.assertEqual(unfilled[0]["code"], "2330")

    def test_滑價計算(self):
        # sell 限價區間 1600–1700，中點 1650；成交 1656.67 → 滑價 ≈ +0.4%
        fills, _ = journal.match_fills(
            [sell()], self.PL, {"2308": {"qty": 30, "avg_price": 1822.57}}, {})
        self.assertAlmostEqual(fills[0]["slippage"],
                               (fills[0]["price"] - 1650.0) / 1650.0, places=6)


class TestExternalLegs(unittest.TestCase):
    """同日的計畫外執行（phase0／amended 決策的送單）不可歸給第一決策。

    2026-08-11 實例：決策賣 2330 8 股、phase0 又賣 24 股——不扣的話對回
    會記成決策成交 32 股，滑價與 evaluate 全被污染。"""

    ENTRIES = [
        {"type": "decision", "date": "2026-08-11", "lock": "L1"},
        {"type": "execution", "date": "2026-08-11", "decision_lock": "L1",
         "legs": [{"code": "2330", "action": "sell", "shares": 8,
                   "price": 2385.0, "ok": True}]},
        {"type": "phase0", "date": "2026-08-11",
         "legs": [{"code": "2330", "action": "sell", "shares": 24,
                   "price": 2395.0, "ok": True},
                  {"code": "0052", "action": "sell", "shares": 7,
                   "price": 60.8, "ok": True},
                  {"code": "9999", "action": "sell", "shares": 5,
                   "price": 10.0, "ok": False}]},
    ]

    def test_收集計畫外腿_排除本決策與失敗腿(self):
        legs = journal.external_legs(self.ENTRIES, "2026-08-11", "L1")
        self.assertEqual([(l["code"], l["shares"]) for l in legs],
                         [("2330", 24), ("0052", 7)])

    def test_amended決策的執行也算計畫外(self):
        entries = self.ENTRIES + [
            {"type": "execution", "date": "2026-08-11", "decision_lock": "L2",
             "legs": [{"code": "0050", "action": "buy", "shares": 3,
                       "price": 100.0, "ok": True}]}]
        legs = journal.external_legs(entries, "2026-08-11", "L1")
        self.assertIn(("0050", 3), [(l["code"], l["shares"]) for l in legs])

    def test_扣除計畫外賣單_整列精確對消(self):
        pl = [{"code": "2330", "quantity": 8, "price": 2390.0},
              {"code": "2330", "quantity": 24, "price": 2395.0}]
        legs = [{"code": "2330", "action": "sell", "shares": 24,
                 "price": 2395.0, "ok": True}]
        left = journal.deduct_external_legs(pl, legs)
        self.assertEqual(left, [{"code": "2330", "quantity": 8, "price": 2390.0}])

    def test_扣除計畫外賣單_無恰等列時依序扣量(self):
        pl = [{"code": "2330", "quantity": 30, "price": 2390.0}]
        legs = [{"code": "2330", "action": "sell", "shares": 24,
                 "price": 2395.0, "ok": True}]
        left = journal.deduct_external_legs(pl, legs)
        self.assertEqual(left, [{"code": "2330", "quantity": 6, "price": 2390.0}])

    def test_扣除後對回只剩決策量(self):
        pl = [{"code": "2330", "quantity": 8, "price": 2390.0},
              {"code": "2330", "quantity": 24, "price": 2395.0}]
        legs = [{"code": "2330", "action": "sell", "shares": 24,
                 "price": 2395.0, "ok": True}]
        fills, _ = journal.match_fills(
            [sell(code="2330", qty=8, low=2385.0, high=2405.0)],
            journal.deduct_external_legs(pl, legs), {}, {})
        self.assertEqual(fills[0]["qty"], 8)
        self.assertAlmostEqual(fills[0]["price"], 2390.0)

    def test_計畫外買單不污染買進對回(self):
        before = {}
        after = {"0050": {"qty": 10, "avg_price": 100.0}}
        fills, _ = journal.match_fills(
            [buy(code="0050", qty=4, low=99.0, high=101.0)],
            [], before, after, external_buys={"0050": 6})
        self.assertEqual(fills[0]["qty"], 4)


class TestPreviousWeekday(unittest.TestCase):
    def test_跨週末(self):
        self.assertEqual(journal.previous_weekday("2026-08-10"), "2026-08-07")  # 一→五

    def test_平日取前一日(self):
        self.assertEqual(journal.previous_weekday("2026-08-07"), "2026-08-06")


class TestSatelliteExits(unittest.TestCase):
    DECISION = {"orders": [
        {"action": "sell", "code": "2330", "qty": 5, "track": "satellite"},
        {"action": "sell", "code": "2308", "qty": 30, "track": "core"},
        {"action": "buy", "code": "6274", "qty": 100, "track": "satellite"}]}
    BEFORE = {"2330": {"qty": 18, "avg_price": 2000.0},
              "2308": {"qty": 30, "avg_price": 1822.57}}

    def test_個股桶賣單成交才記_主軌與買單不記(self):
        fills = [{"code": "2330", "action": "sell", "qty": 5, "price": 1700.0},
                 {"code": "2308", "action": "sell", "qty": 30, "price": 1900.0}]
        out = journal.satellite_exits_from(self.DECISION, fills, self.BEFORE, stop_loss=-0.12)
        self.assertEqual([r["code"] for r in out], ["2330"])
        self.assertAlmostEqual(out[0]["roi"], -0.15)
        self.assertTrue(out[0]["stopped"])

    def test_獲利賣出不算停損(self):
        fills = [{"code": "2330", "action": "sell", "qty": 5, "price": 2300.0}]
        out = journal.satellite_exits_from(self.DECISION, fills, self.BEFORE, stop_loss=-0.12)
        self.assertFalse(out[0]["stopped"])

    def test_未成交不記(self):
        self.assertEqual(journal.satellite_exits_from(self.DECISION, [], self.BEFORE, -0.12), [])

    def test_append往返(self):
        import risk
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "exits.jsonl")
            journal.append_exits([{"date": "2026-09-10", "code": "2330", "roi": -0.15,
                                   "stopped": True}], p)
            self.assertEqual(risk.load_exits(p)[0]["code"], "2330")


class TestSatelliteAssignments(unittest.TestCase):
    """成交是事實才寫入 tracks.json：個股桶現在會買 ARK 候選裡沒人指派過的代號，
    tracks.resolve 對未指派代號預設 core（無停損、套 ARK 紀律）——沒有這道，
    填單成交後隔天就會被當成主軌部位。"""

    DECISION = {"orders": [
        {"action": "sell", "code": "2330", "qty": 5, "track": "satellite"},
        {"action": "buy", "code": "6274", "qty": 100, "track": "satellite"},
        {"action": "buy", "code": "00876", "qty": 50, "track": "core"}]}

    def test_衛星軌買單成交才新增指派(self):
        fills = [{"code": "6274", "action": "buy", "qty": 100, "price": 80.0}]
        out = journal.satellite_assignments(self.DECISION, fills, {})
        self.assertEqual(out, {"6274": tracks.SATELLITE})

    def test_賣單不新增指派(self):
        fills = [{"code": "2330", "action": "sell", "qty": 5, "price": 1700.0}]
        out = journal.satellite_assignments(self.DECISION, fills, {})
        self.assertEqual(out, {})

    def test_主軌買單不新增指派(self):
        fills = [{"code": "00876", "action": "buy", "qty": 50, "price": 90.0}]
        out = journal.satellite_assignments(self.DECISION, fills, {})
        self.assertEqual(out, {})

    def test_未成交不新增指派(self):
        out = journal.satellite_assignments(self.DECISION, [], {})
        self.assertEqual(out, {})

    def test_已是衛星軌則維持原物件不動(self):
        assigned = {"6274": tracks.SATELLITE}
        fills = [{"code": "6274", "action": "buy", "qty": 100, "price": 80.0}]
        out = journal.satellite_assignments(self.DECISION, fills, assigned)
        self.assertIs(out, assigned)

    def test_已歸別軌的代號不被自動搬成衛星軌(self):
        """自動指派只補「還沒人指定」的新倉；已歸繼承軌者搬軌要人改 tracks.json"""
        assigned = {"6274": tracks.INHERITED}
        fills = [{"code": "6274", "action": "buy", "qty": 100, "price": 80.0}]
        out = journal.satellite_assignments(self.DECISION, fills, assigned)
        self.assertIs(out, assigned)

    def test_persist寫回tracks檔(self):
        fills = [{"code": "6274", "action": "buy", "qty": 100, "price": 80.0}]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "tracks.json")
            journal.persist_satellite_assignments(self.DECISION, fills, path=p)
            self.assertEqual(tracks.load(p), {"6274": tracks.SATELLITE})


class FakeBroker:
    stock_account = object()

    def __init__(self, pl_rows, positions):
        self.pl_rows, self.positions = pl_rows, positions
        self.pl_range = None

    def list_profit_loss(self, account, start, end, unit=None):
        self.pl_range = (start, end)
        return [types.SimpleNamespace(code=c, quantity=q, price=p) for c, q, p in self.pl_rows]

    def list_positions(self, account, unit=None):
        return [types.SimpleNamespace(code=c, quantity=q, price=p) for c, q, p in self.positions]


class TestSettleDay(unittest.TestCase):
    """成交後立刻結算當日決策：fill 的 date 與 decision_ref 同一天，損益查的也是當天"""
    D = "2026-08-10"

    def test_當日結算(self):
        api = FakeBroker(pl_rows=[("2308", 30, 1650.0)], positions=[("2330", 50, 2062.38)])
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "journal.jsonl")
            entry, _ = journal.record_decision(decision([sell()]), PACKET, [])
            journal.append_entry(entry, path)
            # settle_day 查損益要帶 sj.Unit.Share；塞假模組讓乾淨環境（未裝 shioaji）也能跑
            fake_sj = types.SimpleNamespace(Unit=types.SimpleNamespace(Share="Share"))
            with mock.patch.dict(sys.modules, {"shioaji": fake_sj}), \
                 mock.patch.object(journal.market, "fetch_daily", return_value=[{"date": self.D}]), \
                 mock.patch("packet.load_packet", return_value=PACKET), \
                 mock.patch.object(journal, "append_exits"), \
                 mock.patch.object(journal, "persist_satellite_assignments"):
                out = journal.settle_day(api, self.D, self.D, path=path)
        self.assertEqual((out["type"], out["date"], out["decision_ref"]),
                         ("fill", self.D, self.D))
        self.assertEqual(api.pl_range, (self.D, self.D))
        self.assertEqual([(f["code"], f["qty"]) for f in out["fills"]], [("2308", 30)])

    def test_改單決策的個股桶買單成交也登記軌道(self):
        """2026-11-06 實例：第二份（amended）決策買 3044、8069，結算只看第一份，
        兩檔沒進 tracks.json，被當成主軌。成績仍只認第一份，但軌道要照實際成交登記。"""
        first = {"type": "decision", "date": self.D, "lock": "L1",
                 "orders": [{"action": "buy", "code": "00876", "track": "core"}]}
        amended = {"type": "decision", "date": self.D, "lock": "L2", "amended": True,
                   "orders": [{"action": "buy", "code": "3044", "track": "satellite"},
                              {"action": "buy", "code": "8069", "track": "satellite"}]}
        execution = {"type": "execution", "date": self.D, "decision_lock": "L2",
                     "legs": [{"code": "3044", "action": "buy", "shares": 24, "ok": True},
                              {"code": "8069", "action": "buy", "shares": 70, "ok": True}]}
        # 8069 送了但沒成交 → 不登記
        api = FakeBroker(pl_rows=[], positions=[("2330", 50, 2062.38), ("3044", 24, 300.0)])
        fake_sj = types.SimpleNamespace(Unit=types.SimpleNamespace(Share="Share"))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "journal.jsonl")
            tracks_path = os.path.join(d, "tracks.json")
            for e in (first, amended, execution):
                journal.append_entry(e, path)
            with mock.patch.dict(sys.modules, {"shioaji": fake_sj}), \
                 mock.patch.object(journal.market, "fetch_daily", return_value=[{"date": self.D}]), \
                 mock.patch("packet.load_packet", return_value=PACKET), \
                 mock.patch.object(journal, "append_exits"), \
                 mock.patch.object(journal.tracks, "TRACKS_PATH", tracks_path):
                out = journal.settle_day(api, self.D, self.D, path=path)
            self.assertEqual(tracks.load(tracks_path), {"3044": tracks.SATELLITE})
        # 成績口徑不變：fill 只對第一份決策的單
        self.assertEqual([u["code"] for u in out["unfilled"]], ["00876"])

    def test_結算前一日是當日結算的特例(self):
        api = FakeBroker([], [])
        with mock.patch.object(journal, "settle_day", return_value="entry") as sd:
            self.assertEqual(journal.settle_previous(api, "2026-08-11", path="p"), "entry")
        sd.assert_called_once_with(api, "2026-08-10", "2026-08-11", "p", None)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- 確認無燈號必賣（使用者 2026-10-08 明示）

LAMP_ENVELOPE = {**ENVELOPE, "satellite": {**ENVELOPE["satellite"],
                                           "lamp_exits": [{"code": "2330", "qty": 50}]}}


def lamp_violations(orders, envelope=LAMP_ENVELOPE):
    return [v for v in journal.validate_orders(orders, LOSS_PACKET, envelope) if "無燈號" in v]


class TestRequiredLampExits(unittest.TestCase):
    def test_確認無燈號卻沒賣_違規(self):
        self.assertTrue(lamp_violations([]))

    def test_只賣一部分_違規(self):
        self.assertTrue(lamp_violations([sat(sell("2330", 20, 2300.0, 2400.0))]))

    def test_整筆賣出_合規(self):
        self.assertEqual(lamp_violations([sat(sell("2330", 50, 2300.0, 2400.0))]), [])

    def test_沒有必賣清單_不誤觸發(self):
        self.assertEqual(lamp_violations([], ENVELOPE), [])

    def test_不能賣的日子不強制(self):
        self.assertEqual(lamp_violations([], {**LAMP_ENVELOPE, "can_sell": False}), [])

    def test_今天不動的決策被拒(self):
        entry, v = journal.record_decision(decision([]), LOSS_PACKET, [], envelope=LAMP_ENVELOPE)
        self.assertIsNone(entry)
        self.assertTrue(any("2330" in x for x in v))


class TestAdjustDayGates(unittest.TestCase):
    """2026-11-25 升閘門：調節日的義務原本只寫在提示詞，模型漏做也不會被擋。"""

    def test_調節日沒有賣單被拒(self):
        v = journal.validate_orders([], PACKET, ENVELOPE)
        self.assertTrue(any("參考調節" in x for x in v))

    def test_調節日賣單不足也被拒_即使沒有買單(self):
        v = journal.validate_orders([sell(qty=10)], PACKET, ENVELOPE)   # 16,500 < 45,882
        self.assertTrue(any("參考調節" in x for x in v))

    def test_獲利部位不足以覆蓋時不強迫(self):
        """ARK：位階高的一路看下去全在虧損則等待——獲利部位湊不滿就不硬賣"""
        pk = {**PACKET, "discipline": {**PACKET["discipline"], "sellable": ["2308"],
                                       "adjust_amount": 60000.0}}       # 只有 49,500 可賣
        self.assertEqual(journal.validate_orders([], pk, ENVELOPE), [])

    def test_不可賣出時不強迫(self):
        self.assertEqual(journal.validate_orders([], PACKET, {**ENVELOPE, "can_sell": False}), [])

    def test_調節日不買開關(self):
        pk = {**PACKET, "discipline": {**PACKET["discipline"], "adjust_day_buy": False}}
        v = journal.validate_orders([sell(), buy()], pk, ENVELOPE)
        self.assertTrue(any("調節日不買" in x for x in v))
        self.assertEqual(journal.validate_orders([sell(), buy()], PACKET, ENVELOPE), [])


FRAG_PACKET = {**PACKET,
               "account": {"positions": {"00897": {"qty": 353, "avg_price": 13.70}}},
               "market": {"quotes": {"00897": {"close": 13.82}}},
               "discipline": {**PACKET["discipline"], "adjust_required_before_buy": False,
                              "sellable": ["00897"]},
               "news_scope": {"codes": ["00897"]}}


class TestFragmentGate(unittest.TestCase):
    """R-016 升閘門：賣後殘股要嘛歸零，要嘛留在 min_trade_value × 1.05 之上"""

    def frag(self, qty):
        return journal.validate_orders([sell("00897", qty, 13.82, 13.88)], FRAG_PACKET, ENVELOPE)

    def test_殘股成碎片被拒(self):
        self.assertTrue(any("碎片" in x for x in self.frag(300)))   # 殘 53 股約 732

    def test_整筆賣出合規(self):
        self.assertEqual(self.frag(353), [])

    def test_殘股在邊際之上合規(self):
        self.assertEqual(self.frag(90), [])                        # 殘 263 股約 3,635


def holding(roi, tiers=(), sug=1):
    return {"roi": roi, "tiers": list(tiers), "suggest_qty": sug}


# 2026-11-25 實例：參考調節 1,232；報酬率順位 3044（+9.4%）→ 00960 → 00897，決策只賣了 00897
ORDER_PACKET = {
    "date": "2026-11-25", "hash": "sha256:abc",
    "account": {"positions": {"00897": {"qty": 353}, "3044": {"qty": 8},
                              "00960": {"qty": 73}}},
    "market": {"quotes": {"00897": {"close": 13.82}, "3044": {"close": 453.0},
                          "00960": {"close": 21.0}}},
    "ark": {"holdings": {"00897": holding(0.88), "3044": holding(9.4),
                         "00960": holding(1.4)}},
    "discipline": {"max_names": 30, "names_cap": "advisory", "adjust_required_before_buy": True,
                   "adjust_amount": 1232.0, "sellable": ["00897", "00960", "3044"],
                   "sell_order": "profit", "sell_priority": ["3044", "00960", "00897"],
                   "buy_candidates": []},
    "news_scope": {"codes": ["00897", "3044", "00960"]},
}


class TestSellOrderGate(unittest.TestCase):
    """使用者 2026-11-25：調節要賺的先賣。sell_order=profit 時不可跳過能成單的前順位。"""

    def check(self, orders, packet=ORDER_PACKET):
        return journal.validate_orders(orders, packet, ENVELOPE)

    def test_重放1125_跳過3044只賣00897被拒(self):
        v = self.check([sell("00897", 90, 13.82, 13.88)])
        self.assertTrue(any("3044" in x and "順位" in x for x in v))

    def test_照順位賣3044合規(self):
        self.assertEqual(self.check([sell("3044", 3, 453.0, 455.0)]), [])

    def test_前順位成不了單可跳過(self):
        """3044 只剩 2 股（906 < 最小金額，整筆也不夠）→ 跳過它不算違規"""
        pk = {**ORDER_PACKET, "account": {"positions": {**ORDER_PACKET["account"]["positions"],
                                                        "3044": {"qty": 2}}}}
        self.assertEqual(self.check([sell("00960", 73, 21.0, 21.1)], pk), [])

    def test_App順位模式不擋(self):
        pk = {**ORDER_PACKET, "discipline": {**ORDER_PACKET["discipline"], "sell_order": "app"}}
        self.assertEqual(self.check([sell("00897", 90, 13.82, 13.88)], pk), [])


class TestCheckDecision(unittest.TestCase):
    """只驗不鎖：給 daily.py 在鎖定前把違規退回模型"""

    def test_合規回傳空清單(self):
        d = {**decision([documented(sell(low=1645.0, high=1655.0))]),
             "rules_applied": ["R-010"], "news_used": []}
        self.assertEqual(journal.check_decision(d, PACKET, ENVELOPE), [])

    def test_送出前檢查也一起跑(self):
        v = journal.check_decision(decision([sell(low=1500.0, high=1510.0)]), PACKET, ENVELOPE)
        self.assertTrue(any("偏離" in x for x in v))           # 1500 對 1650 偏離 9%

    def test_決策包不符被拒(self):
        v = journal.check_decision(decision([sell()], packet_hash="sha256:zzz"), PACKET, ENVELOPE)
        self.assertTrue(any("packet_hash" in x for x in v))


class TestSellOrderGateReplay1124(unittest.TestCase):
    """2026-11-24 實例：參考調節 2,734，決策只賣 00960×126（+1.49%），報酬率最高的 3044（+17.62%）沒動"""

    PK = {**ORDER_PACKET,
          "account": {"positions": {"00960": {"qty": 199}, "3044": {"qty": 8},
                                    "2027": {"qty": 90}}},
          "market": {"quotes": {"00960": {"close": 21.73}, "3044": {"close": 486.5},
                                "2027": {"close": 47.85}}},
          "discipline": {**ORDER_PACKET["discipline"], "adjust_amount": 2734.0,
                         "sellable": ["00960", "2027", "3044"],
                         "sell_priority": ["3044", "2027", "00960"]},
          "news_scope": {"codes": ["00960", "3044", "2027"]}}

    def test_跳過3044與2027被拒(self):
        v = journal.validate_orders([sell("00960", 126, 21.73, 21.83)], self.PK, ENVELOPE)
        self.assertTrue(any("3044" in x for x in v))


def documented(order, reason="2308 升溫且獲利，賣 30 股 49,500 覆蓋參考調節 45,882"):
    return {**order, "reason": reason, "rules_applied": ["R-010"],
            "ark_basis": {"signal": "suggest_qty", "value": 30}}


class TestDecisionDocumentation(unittest.TestCase):
    """使用者 2026-11-25：決策單要寫清楚做了什麼——缺欄位就退回重寫，不靠複盤事後發現。"""

    def check(self, dec):
        return journal.check_decision(dec, PACKET, ENVELOPE)

    def good(self, **kw):
        d = decision([documented(sell(low=1645.0, high=1655.0))])
        d.update({"rules_applied": ["R-010"], "news_used": [], **kw})
        return d

    def test_寫齊合規(self):
        self.assertEqual(self.check(self.good()), [])

    def test_缺整體理由被退回(self):
        self.assertTrue(any("rationale" in x for x in self.check(self.good(rationale=" "))))

    def test_委託缺理由被退回(self):
        d = self.good()
        d["orders"][0]["reason"] = ""
        self.assertTrue(any("reason" in x for x in self.check(d)))

    def test_委託缺ARK依據被退回(self):
        d = self.good()
        d["orders"][0].pop("ark_basis")
        self.assertTrue(any("ark_basis" in x for x in self.check(d)))

    def test_缺準則欄位被退回(self):
        d = self.good()
        d["orders"][0].pop("rules_applied")
        d.pop("rules_applied")
        v = self.check(d)
        self.assertEqual(sum("rules_applied" in x for x in v), 2)

    def test_不動作也要寫理由(self):
        d = {**decision([]), "rationale": "", "rules_applied": [], "news_used": []}
        pk = {**PACKET, "discipline": {**PACKET["discipline"], "adjust_required_before_buy": False}}
        self.assertTrue(any("rationale" in x for x in journal.check_decision(d, pk, ENVELOPE)))


def _bars(closes):
    return [{"date": f"d{i}", "close": c} for i, c in enumerate(closes)]


class TestRelativeWeaknessGate(unittest.TestCase):
    """大盤在高點、個股自己跌深：個股桶買單不放行。門檻由 gates.json 給，沒設就不驗。"""
    RW = {"index_within": 0.03, "stock_below": 0.10}
    ENV = {**ENVELOPE,
           "tracks": {**ENVELOPE["tracks"],
                      "satellite": {**ENVELOPE["tracks"]["satellite"], "remaining": 100000.0}},
           "satellite": {**ENVELOPE["satellite"], "relative_weakness": RW}}

    def packet(self, index_now, stock_now, index_bars=None, stock_bars=None):
        return {**LOSS_PACKET, "market": {
            "quotes": {**LOSS_PACKET["market"]["quotes"],
                       "0050": {"close": index_now}, "6274": {"close": stock_now}},
            "recent_daily": {
                "0050": _bars([100.0] * 19 + [index_now]) if index_bars is None else index_bars,
                "6274": _bars([100.0] * 19 + [stock_now]) if stock_bars is None else stock_bars}}}

    def validate(self, packet, env=None, order=None):
        order = order or sat(buy(code="6274", qty=100, low=85.0, high=101.0))
        return journal.validate_orders([order], packet, env or self.ENV)

    def test_大盤近高且個股跌深被擋(self):
        v = self.validate(self.packet(98.0, 88.0))
        self.assertTrue(any("相對弱勢" in x and "6274" in x for x in v), v)

    def test_違規訊息帶出兩個距離(self):
        v = "".join(self.validate(self.packet(98.0, 88.0)))
        self.assertIn("2.0%", v)
        self.assertIn("12.0%", v)

    def test_大盤也在回檔時放行(self):
        self.assertEqual(self.validate(self.packet(96.0, 88.0)), [])

    def test_個股沒跌深時放行(self):
        self.assertEqual(self.validate(self.packet(98.0, 92.0)), [])

    def test_門檻邊界_大盤剛好3趴不擋_個股剛好10趴要擋(self):
        self.assertEqual(self.validate(self.packet(97.0, 88.0)), [])
        self.assertTrue(self.validate(self.packet(98.0, 90.0)))

    def test_只看近20根(self):
        """更早的高點不算：第 21 根以前的 130 不該讓個股被判成跌深"""
        stock = _bars([130.0] + [100.0] * 19 + [95.0])
        self.assertEqual(self.validate(self.packet(98.0, 95.0, stock_bars=stock)), [])

    def test_日線不足20根不擋(self):
        short = _bars([100.0] * 10 + [88.0])
        self.assertEqual(self.validate(self.packet(98.0, 88.0, stock_bars=short)), [])
        self.assertEqual(self.validate(self.packet(98.0, 88.0, index_bars=short)), [])

    def test_沒設門檻不驗(self):
        env = {**self.ENV, "satellite": {**self.ENV["satellite"], "relative_weakness": None}}
        self.assertEqual(self.validate(self.packet(98.0, 88.0), env), [])

    def test_賣單不擋(self):
        order = sat(sell(code="2330", qty=5, low=2370.0, high=2390.0))
        pk = self.packet(98.0, 88.0)
        pk["market"]["recent_daily"]["2330"] = _bars([3000.0] * 19 + [2380.0])
        self.assertEqual(self.validate(pk, order=order), [])

    def test_主軌買單不擋(self):
        pk = self.packet(98.0, 88.0)
        pk["market"]["recent_daily"]["00876"] = _bars([100.0] * 19 + [80.0])
        pk["market"]["quotes"]["00876"] = {"close": 80.0}
        v = journal.validate_orders([buy()], pk, self.ENV)
        self.assertFalse(any("相對弱勢" in x for x in v), v)
