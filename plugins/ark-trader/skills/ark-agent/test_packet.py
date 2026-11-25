"""ark-agent 決策包純邏輯測試（不需要 ARK 或 Shioaji，任何平台可跑）"""
import os
import tempfile
import unittest
import unittest.mock
from types import SimpleNamespace

import packet
from ark import Holding, Layout, LayoutView, Posture


def H(code, qty, price, value, pnl=0.0, tiers=(), sug_qty=None, sug_amt=None):
    return Holding(code=code, qty=qty, price=price, cost=qty * price, value=value,
                   pnl=pnl, roi=0.0, today_pnl=0.0, tiers=tiers,
                   suggest_amount=sug_amt, suggest_qty=sug_qty)


def L(code, tiers, price=100.0, tier_qty=0, risk_qty=0):
    return Layout(code=code, tiers=tiers, price=price, change="▼1(-1%)", nav=price,
                  premium=0.1, tier_qty=tier_qty, tier_amount=tier_qty * price,
                  risk_qty=risk_qty, risk_amount=risk_qty * price)


HOLDINGS = {
    "2330": H("2330", 50, 2062.38, 119000.0, pnl=15881.0, tiers=("價值",),
              sug_qty=35, sug_amt=83300.0),
    "0057": H("0057", 100, 309.05, 30755.0, pnl=-150.0, tiers=("價值", "升溫")),
    "0050": H("0050", 17, 96.76, 1756.0, pnl=111.0, tiers=("價值",),
              sug_qty=13, sug_amt=1343.0),
    "2308": H("2308", 30, 1822.57, 49500.0, pnl=5000.0, tiers=("升溫",),
              sug_qty=40, sug_amt=72900.0),
}
POSTURE = Posture(suggested_ratio=66.5, stock_value=176664.0, cash=20000.0,
                  suggested_value=130782.0, suggested_cash=65882.0, adjust_amount=45882.0)
LAYOUT = LayoutView("0501ETF", {
    "00876": L("00876", ("價值",), tier_qty=3, risk_qty=268),
    "00893": L("00893", ("升溫",), risk_qty=10),
})


class TestComputeMaxNames(unittest.TestCase):
    def test_檔數公式十萬一檔(self):
        self.assertEqual(packet.compute_max_names(176664.0, 20000.0), 1)
        self.assertEqual(packet.compute_max_names(250000.0, 60000.0), 3)

    def test_九十萬以上封頂九檔(self):
        self.assertEqual(packet.compute_max_names(850000.0, 50000.0), 9)
        self.assertEqual(packet.compute_max_names(5000000.0, 0.0), 9)

    def test_資金不足十萬至少一檔(self):
        self.assertEqual(packet.compute_max_names(50000.0, 0.0), 1)

    def test_檔數下限可設定但不壓低公式也不破九檔封頂(self):
        self.assertEqual(packet.compute_max_names(176664.0, 20000.0, floor=3), 3)
        self.assertEqual(packet.compute_max_names(250000.0, 60000.0, floor=1), 3)
        self.assertEqual(packet.compute_max_names(50000.0, 0.0, floor=12), 9)

    def test_檔數下限預設一檔_由ARK_NAMES_FLOOR設定(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ARK_NAMES_FLOOR", None)
            self.assertEqual(packet.names_floor(), 1)
        with unittest.mock.patch.dict(os.environ, {"ARK_NAMES_FLOOR": "3"}):
            self.assertEqual(packet.names_floor(), 3)

    def test_檔數上限預設硬規則_由ARK_NAMES_CAP設定(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ARK_NAMES_CAP", None)
            self.assertEqual(packet.names_cap(), "hard")
        with unittest.mock.patch.dict(os.environ, {"ARK_NAMES_CAP": "advisory"}):
            self.assertEqual(packet.names_cap(), "advisory")
        with unittest.mock.patch.dict(os.environ, {"ARK_NAMES_CAP": "loose"}):
            with self.assertRaises(ValueError):
                packet.names_cap()


class TestBuildDiscipline(unittest.TestCase):
    def disc(self, posture=POSTURE):
        return packet.build_discipline(posture, HOLDINGS, LAYOUT)

    def test_參考調節為正時標記先調節才可買(self):
        self.assertTrue(self.disc()["adjust_required_before_buy"])
        zero = POSTURE._replace(adjust_amount=0.0)
        self.assertFalse(self.disc(zero)["adjust_required_before_buy"])

    def test_只有獲利持股列入可調節(self):
        """官方語意：獲利才調節（虧損賣出侵蝕本金，App 紀律不做）"""
        self.assertEqual(self.disc()["sellable"], ["0050", "2308", "2330"])
        self.assertNotIn("0057", self.disc()["sellable"])          # 虧損中

    def test_升溫區排在調節優先序前面(self):
        priority = self.disc()["sell_priority"]
        self.assertEqual(priority[0], "2308")                      # 升溫且獲利
        self.assertNotIn("0057", priority)                         # 升溫但虧損
        self.assertIn("2330", priority)                            # 有建議調節且獲利

    def test_布局候選只含價值區(self):
        self.assertEqual(self.disc()["buy_candidates"], ["00876"])
        self.assertNotIn("00893", self.disc()["buy_candidates"])   # 純升溫不買

    def test_紀律邊界套用檔數下限並記錄來源(self):
        with unittest.mock.patch.dict(os.environ, {"ARK_NAMES_FLOOR": "3"}):
            d = self.disc()
        self.assertEqual(d["max_names"], 3)                        # 公式算 1，下限抬到 3
        self.assertEqual(d["names_floor"], 3)

    def test_紀律邊界記錄檔數上限是硬規則還是建議(self):
        with unittest.mock.patch.dict(os.environ, {"ARK_NAMES_CAP": "advisory"}):
            self.assertEqual(self.disc()["names_cap"], "advisory")

    def test_無posture時以持倉市值推檔數(self):
        d = packet.build_discipline(None, HOLDINGS, LAYOUT)
        self.assertEqual(d["max_names"], 2)                        # 201,011 // 100,000
        self.assertFalse(d["adjust_required_before_buy"])


class TestNewsScope(unittest.TestCase):
    def test_涵蓋持倉與布局與基準(self):
        codes = packet.news_scope_codes(HOLDINGS, LAYOUT)
        for c in ("2330", "0057", "00876", "00893", "0050"):
            self.assertIn(c, codes)

    def test_排序且不重複(self):
        codes = packet.news_scope_codes(HOLDINGS, LAYOUT)
        self.assertEqual(codes, sorted(set(codes)))

    def test_無layout時仍含基準(self):
        codes = packet.news_scope_codes(HOLDINGS, None)
        self.assertIn("0050", codes)


class TestBuildPacket(unittest.TestCase):
    def build(self):
        return packet.build_packet(
            date="2026-08-10", generated_at="2026-08-10T08:31:02",
            holdings=HOLDINGS, declared=4, posture=POSTURE, layout=LAYOUT,
            positions={"2330": {"qty": 50, "avg_price": 2062.38,
                                "last_price": 2380.0, "pnl": 15881.0}},
            balance=20000.0, settlements={"today": 0.0, "t1": -35000.0, "t2": 0.0},
            quotes={"2330": {"close": 2380.0}},
            recent_daily={"2330": [{"date": "2026-08-08", "close": 2380.0}]},
            sync_ok=True, diff=[])

    def test_build_packet不需AX與API(self):
        pk = self.build()
        self.assertEqual(pk["date"], "2026-08-10")
        self.assertEqual(pk["ark"]["holdings"]["2330"]["suggest_qty"], 35)
        self.assertEqual(pk["ark"]["posture"]["adjust_amount"], 45882.0)
        self.assertEqual(pk["discipline"]["max_names"], 1)
        self.assertIn("0050", pk["news_scope"]["codes"])
        self.assertTrue(pk["hash"].startswith("sha256:"))

    def test_holdings保留成本與今日損益(self):
        """build_snapshot 丟掉的 cost/today_pnl/suggest_amount，決策包必須保留"""
        h = self.build()["ark"]["holdings"]["2330"]
        self.assertIn("cost", h)
        self.assertIn("today_pnl", h)
        self.assertEqual(h["suggest_amount"], 83300.0)

    def test_packet雜湊對內容敏感(self):
        a, b = self.build(), self.build()
        self.assertEqual(a["hash"], b["hash"])                     # 決定性
        b["account"]["balance"] = 99999.0
        self.assertNotEqual(a["hash"], packet.packet_hash(b))

    def test_雜湊不含hash欄自身(self):
        pk = self.build()
        self.assertEqual(packet.packet_hash(pk), pk["hash"])       # 事後重算一致


class TestPositionsDiff(unittest.TestCase):
    def test_一致時為空(self):
        positions = {c: {"qty": h.qty, "avg_price": h.price} for c, h in HOLDINGS.items()}
        self.assertEqual(packet.positions_diff(HOLDINGS, positions), [])

    def test_股數不同列入(self):
        positions = {c: {"qty": h.qty, "avg_price": h.price} for c, h in HOLDINGS.items()}
        positions["2330"]["qty"] = 40
        self.assertEqual(packet.positions_diff(HOLDINGS, positions), ["2330"])

    def test_單邊缺少列入(self):
        positions = {c: {"qty": h.qty, "avg_price": h.price} for c, h in HOLDINGS.items()}
        del positions["0050"]
        positions["9999"] = {"qty": 1, "avg_price": 1.0}
        self.assertEqual(packet.positions_diff(HOLDINGS, positions), ["0050", "9999"])


class TestRuleIds(unittest.TestCase):
    """決策層要在 rules_applied 引用準則編號——先抽成清單，比讓它自己
    從一大段 markdown 裡認可靠。"""

    TEXT = ("# 決策準則\n\n## 生效中\n\n"
            "### R-001 主軌滿檔且持股掛升溫時優先評估換股\n"
            "- 來源：2026-08-13\n\n"
            "### R-002 跨檔比較看位階金額，不看 tier_qty\n"
            "- 來源：2026-08-13\n\n"
            "## 已淘汰\n\n"
            "### R-000 這條被損益推翻了\n")

    def test_依序抽出全部編號(self):
        self.assertEqual(packet.rule_ids(self.TEXT), ["R-001", "R-002", "R-000"])

    def test_只認標題行的編號(self):
        """內文提到 R-001 不算宣告一條新準則，否則引用一次就多一條"""
        self.assertEqual(
            packet.rule_ids("### R-001 標題\n- 這條取代了 R-999 的做法\n"),
            ["R-001"])

    def test_空文字回空清單(self):
        self.assertEqual(packet.rule_ids(""), [])


class TestLoadRules(unittest.TestCase):
    """準則檔是後加的功能，它故障不該讓當天完全不交易——讀不到就當作沒有準則，
    決策照常走硬邊界。"""

    def test_讀得到就帶原文與編號(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "rules.md")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("### R-001 測試準則\n內容\n")
            rules = packet.load_rules(path)
        self.assertEqual(rules["ids"], ["R-001"])
        self.assertIn("測試準則", rules["text"])
        self.assertEqual(rules["source"], path)

    def test_檔案不存在回空但不拋(self):
        rules = packet.load_rules("/nonexistent/decision-rules.md")
        self.assertEqual(rules["ids"], [])
        self.assertEqual(rules["text"], "")

    def test_路徑是目錄也不拋(self):
        rules = packet.load_rules("/tmp")
        self.assertEqual(rules["ids"], [])


class TestPacketCarriesRules(unittest.TestCase):
    """準則要進 packet_hash：journal 每筆決策都綁 hash，等於鎖住「當天用的是
    哪一版準則」。少了這條，事後複盤無法把損益歸因到準則——準則檔早就被改過了。"""

    def build(self, rules=None):
        return packet.build_packet(
            date="2026-08-10", generated_at="2026-08-10T08:31:02",
            holdings=HOLDINGS, declared=4, posture=POSTURE, layout=LAYOUT,
            positions={}, balance=20000.0,
            settlements={"today": 0.0, "t1": 0.0, "t2": 0.0},
            quotes={}, recent_daily={}, sync_ok=True, diff=[], rules=rules)

    def test_預設帶空準則不崩(self):
        pk = self.build()
        self.assertEqual(pk["rules"]["ids"], [])

    def test_準則內容進入決策包(self):
        pk = self.build({"source": "x.md", "text": "### R-001 甲\n", "ids": ["R-001"]})
        self.assertEqual(pk["rules"]["ids"], ["R-001"])

    def test_準則不同則_hash_不同(self):
        a = self.build({"source": "x.md", "text": "### R-001 甲\n", "ids": ["R-001"]})
        b = self.build({"source": "x.md", "text": "### R-001 乙\n", "ids": ["R-001"]})
        self.assertNotEqual(a["hash"], b["hash"])

    def test_準則相同則_hash_相同(self):
        r = {"source": "x.md", "text": "### R-001 甲\n", "ids": ["R-001"]}
        self.assertEqual(self.build(r)["hash"], self.build(r)["hash"])


class TestBrokerPositions(unittest.TestCase):
    """對帳兩邊的均價口徑必須相同：ARK 以含手續費均價同步後，拿券商原值來比
    會天天判「不一致」，risk.py 隨即全面阻擋（2026-08-26 實例）。
    分錄 fixture 與 lib/test_source.py 相同：原值 55.47，含手續費 55.67。"""

    LOT = [SimpleNamespace(price=264.0, fee=1.0, ex_dividends=18),
           SimpleNamespace(price=279.0, fee=1.0, ex_dividends=18),
           SimpleNamespace(price=289.0, fee=1.0, ex_dividends=17)]
    FEES = {"include_dividends": False, "include_fees": True}
    RAW = {"include_dividends": False, "include_fees": False}

    class Api:
        stock_account = "ACC"

        def __init__(self, lot):
            self.lot = lot

        def list_positions(self, account, unit=None):
            return [SimpleNamespace(id=4, code="00911", quantity=15, price=55.47,
                                    last_price=52.0, pnl=-52.0)]

        def list_position_detail(self, account, detail_id=0):
            return self.lot

    def test_含手續費口徑的均價換算後才拿去比(self):
        got = packet.broker_positions(self.Api(self.LOT), self.FEES)
        self.assertEqual(got["00911"],
                         {"qty": 15, "avg_price": 55.67, "raw_avg_price": 55.47,
                          "last_price": 52.0, "pnl": -52.0})

    def test_券商原值口徑不換算(self):
        got = packet.broker_positions(self.Api(self.LOT), self.RAW)
        self.assertEqual(got["00911"]["avg_price"], 55.47)

    def test_持倉同時保留券商原值均價供對回用(self):
        """成交對回拿事後的券商原值均價反推買價，事前若只有換算過的 ARK 口徑，
        兩邊口徑不同，差額會被舊持股數放大（2026-09-04 實例：0052 反推價低於當日最低價）"""
        got = packet.broker_positions(self.Api(self.LOT), self.FEES)
        self.assertEqual(got["00911"]["avg_price"], 55.67)
        self.assertEqual(got["00911"]["raw_avg_price"], 55.47)

    def test_換算後與含費的ARK均價對帳一致(self):
        holdings = {"00911": H("00911", 15, 55.67, 780.0)}
        got = packet.broker_positions(self.Api(self.LOT), self.FEES)
        self.assertEqual(packet.positions_diff(holdings, got), [])


ZONE_VALUE = {"6274": {"name": "台燿", "sector": "PCB-製造", "rev_yoy": 132.48, "k9": 21.2},
              "2330": {"name": "台積電", "sector": "半導體", "rev_yoy": 30.0, "k9": 25.0}}
ZONE_HEAT = {"6274": {"name": "台燿", "sector": "PCB-製造", "rev_yoy": 132.48, "k9": 91.0},
             "3374": {"name": "精材", "sector": "IC-封測", "rev_yoy": 30.9, "k9": 93.2}}


class TestBuildIndustry(unittest.TestCase):
    def test_價值區為候選_同掛升溫者標記(self):
        ind = packet.build_industry(ZONE_VALUE, ZONE_HEAT, known_sectors={}, source="api/st/10")
        self.assertEqual(set(ind["candidates"]), {"6274", "2330"})
        self.assertTrue(ind["candidates"]["6274"]["heating"])
        self.assertFalse(ind["candidates"]["2330"]["heating"])
        self.assertEqual(ind["candidates"]["2330"]["sector"], "半導體")
        self.assertEqual(ind["source"], "api/st/10")
        self.assertIsNone(ind["error"])

    def test_產業別累積_已知的不被清掉(self):
        ind = packet.build_industry(ZONE_VALUE, ZONE_HEAT,
                                    known_sectors={"2308": "電子零組件"}, source="api/st/10")
        self.assertEqual(ind["sectors"]["2308"], "電子零組件")
        self.assertEqual(ind["sectors"]["3374"], "IC-封測")     # 升溫區的也記，之後持有時用得到

    def test_API失敗時無候選但保留已知產業別(self):
        ind = packet.build_industry(None, None, known_sectors={"2330": "半導體"},
                                    source=None, error="連不上")
        self.assertEqual(ind["candidates"], {})
        self.assertEqual(ind["sectors"], {"2330": "半導體"})
        self.assertEqual(ind["error"], "連不上")


class TestNewsScopeWithIndustry(unittest.TestCase):
    def test_候選進資訊邊界(self):
        ind = packet.build_industry(ZONE_VALUE, {}, known_sectors={}, source="api/st/10")
        codes = packet.news_scope_codes(HOLDINGS, LAYOUT, industry=ind)
        self.assertIn("6274", codes)
        self.assertIn("0050", codes)


class TestPacketCarriesIndustry(unittest.TestCase):
    def test_industry進packet並影響hash(self):
        ind = packet.build_industry(ZONE_VALUE, {}, known_sectors={}, source="api/st/10")
        a = packet.build_packet(
            date="2026-08-10", generated_at="t", holdings=HOLDINGS, declared=4,
            posture=POSTURE, layout=LAYOUT, positions={}, balance=0.0, settlements={},
            quotes={}, recent_daily={}, sync_ok=True, diff=[], industry=ind)
        b = packet.build_packet(
            date="2026-08-10", generated_at="t", holdings=HOLDINGS, declared=4,
            posture=POSTURE, layout=LAYOUT, positions={}, balance=0.0, settlements={},
            quotes={}, recent_daily={}, sync_ok=True, diff=[])
        self.assertEqual(a["industry"]["candidates"]["2330"]["sector"], "半導體")
        self.assertEqual(b["industry"]["candidates"], {})
        self.assertNotEqual(a["hash"], b["hash"])


class TestSectorsFile(unittest.TestCase):
    def test_存取往返(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sectors.json")
            self.assertEqual(packet.load_sectors(p), {})
            packet.save_sectors({"2330": "半導體"}, p)
            self.assertEqual(packet.load_sectors(p), {"2330": "半導體"})


if __name__ == "__main__":
    unittest.main()


class TestIndustryKeepsZoneLists(unittest.TestCase):
    """燈號判定要兩份名單都完整：讀不到是 None（未知），讀到但沒有才是 []。"""

    def test_讀取成功時保存整份價值區與升溫區代號(self):
        ind = packet.build_industry(ZONE_VALUE, ZONE_HEAT, known_sectors={}, source="api/st/10")
        self.assertEqual(ind["value_codes"], ["2330", "6274"])
        self.assertEqual(ind["heating_codes"], ["3374", "6274"])

    def test_升溫區讀到但為空_是空清單不是未知(self):
        ind = packet.build_industry(ZONE_VALUE, {}, known_sectors={}, source="api/st/10")
        self.assertEqual(ind["heating_codes"], [])

    def test_API失敗時兩份名單皆為未知(self):
        ind = packet.build_industry(None, None, known_sectors={}, source=None, error="連不上")
        self.assertIsNone(ind["value_codes"])
        self.assertIsNone(ind["heating_codes"])


class TestMarketOpen(unittest.TestCase):
    """休市日（國定假日）不產生決策包：快照與日K都停在前一個交易日。"""

    def test_休市日_日K與快照都停在前一交易日(self):
        bars = [{"date": "2026-10-07", "close": 116.0}, {"date": "2026-10-08", "close": 115.5}]
        quote = {"close": 115.5, "ts": "2026-10-08T13:30:00"}
        self.assertFalse(packet.market_open("2026-10-09", bars, quote))

    def test_交易日_當日已有日K(self):
        bars = [{"date": "2026-10-08", "close": 115.5}, {"date": "2026-10-12", "close": 116.2}]
        self.assertTrue(packet.market_open("2026-10-12", bars, None))

    def test_開盤初期尚無日K但快照是今天(self):
        quote = {"close": 116.0, "ts": "2026-10-12T09:00:05"}
        self.assertTrue(packet.market_open("2026-10-12", [], quote))

    def test_完全沒有資料視為未開盤(self):
        self.assertFalse(packet.market_open("2026-10-12", [], None))


class TestSyncAndReread(unittest.TestCase):
    """2026-10-22：自動同步走 API 寫入後會重啟 App，pid 換新；
    packet 拿舊 pid 重讀 → ArkNotRunning，整天沒有決策。"""

    def test_同步重啟App後以新pid重讀(self):
        calls = []
        fake_ax = SimpleNamespace(ensure_ready=lambda: 222)
        read = lambda ax, pid: calls.append(pid) or ("holdings", "declared", "posture")
        with unittest.mock.patch.object(packet.ark, "ensure_responsive",
                                        side_effect=lambda ax, pid: pid):
            pid, result = packet.sync_and_reread(fake_ax, sync=lambda: True, read=read)
        self.assertEqual(pid, 222)
        self.assertEqual(calls, [222])
        self.assertEqual(result, ("holdings", "declared", "posture"))

    def test_先同步再取pid(self):
        order = []
        fake_ax = SimpleNamespace(ensure_ready=lambda: order.append("ready") or 222)
        with unittest.mock.patch.object(packet.ark, "ensure_responsive",
                                        side_effect=lambda ax, pid: pid):
            packet.sync_and_reread(fake_ax, sync=lambda: order.append("sync"),
                                   read=lambda ax, pid: None)
        self.assertEqual(order, ["sync", "ready"])


class TestReadArk(unittest.TestCase):
    """2026-11-24：調節日（參考調節 2,734）庫存頁 24 檔的建議調節欄全空，
    稍後重讀 App 其實逐檔都有。決策層沒有逐檔錨，自己湊出 00960×126（App 建議 58）。"""

    def _read(self, holdings, adjust):
        order = []
        posture = Posture(85.4, 121230.0, 17524.0, 118495.0, 20258.0, adjust)
        mock = unittest.mock.patch.multiple(
            packet.ark,
            read_posture=lambda ax, pid: order.append("posture") or posture,
            read_holdings=lambda ax, pid: order.append("holdings") or holdings,
            read_declared_count=lambda ax, pid: len(holdings))
        with mock:
            return order, packet.read_ark(None, 1)

    def test_先跑運算頁再讀庫存(self):
        order, _ = self._read({"0050": H("0050", 17, 96.76, 1756.0, sug_qty=13)}, 2734.0)
        self.assertEqual(order, ["posture", "holdings"])

    def test_調節日建議調節欄全空視為讀取失敗(self):
        with self.assertRaises(packet.ark.ParseFailed):
            self._read({"0050": H("0050", 17, 96.76, 1756.0)}, 2734.0)

    def test_買進日建議調節欄全空是常態(self):
        _, (holdings, _declared, posture) = self._read(
            {"0050": H("0050", 17, 96.76, 1756.0)}, 0.0)
        self.assertEqual(list(holdings), ["0050"])
        self.assertEqual(posture.adjust_amount, 0.0)


def R(code, roi, tiers=(), sug=1):
    return Holding(code=code, qty=10, price=100.0, cost=1000.0, value=1000.0 * (1 + roi / 100),
                   pnl=10.0 * roi, roi=roi, today_pnl=0.0, tiers=tiers,
                   suggest_amount=100.0, suggest_qty=sug)


class TestAdjustSettings(unittest.TestCase):
    """使用者 2026-11-25：調節要賺的先賣（ARK_ADJUST_ORDER=profit）；調節日不買（ARK_ADJUST_DAY_BUY=off）。
    兩者都寫進 discipline，journal 照決策包驗，不另讀環境變數。"""

    # 2026-11-24 的可調節名單（ROI％）；App 順位是庫存列順序
    HOLDINGS = {"00960": R("00960", 1.49), "1513": R("1513", 3.32), "2027": R("2027", 7.47),
                "2330": R("2330", 0.72), "3044": R("3044", 17.62), "8464": R("8464", 0.8),
                "0050": R("0050", -12.75)}

    def disc(self, env):
        with unittest.mock.patch.dict(os.environ, env):
            for k in ("ARK_ADJUST_ORDER", "ARK_ADJUST_DAY_BUY"):
                if k not in env:
                    os.environ.pop(k, None)
            return packet.build_discipline(POSTURE, self.HOLDINGS, LAYOUT)

    def test_預設照App順位_調節日可買(self):
        d = self.disc({})
        self.assertEqual(d["sell_order"], "app")
        self.assertEqual(d["sell_priority"], ["00960", "1513", "2027", "2330", "3044", "8464"])
        self.assertTrue(d["adjust_day_buy"])

    def test_profit依報酬率由高到低(self):
        d = self.disc({"ARK_ADJUST_ORDER": "profit"})
        self.assertEqual(d["sell_order"], "profit")
        self.assertEqual(d["sell_priority"], ["3044", "2027", "1513", "00960", "8464", "2330"])

    def test_profit仍是升溫優先(self):
        h = {**self.HOLDINGS, "00960": R("00960", 1.49, tiers=("升溫",))}
        with unittest.mock.patch.dict(os.environ, {"ARK_ADJUST_ORDER": "profit"}):
            d = packet.build_discipline(POSTURE, h, LAYOUT)
        self.assertEqual(d["sell_priority"][:2], ["00960", "3044"])

    def test_調節日不買開關(self):
        self.assertFalse(self.disc({"ARK_ADJUST_DAY_BUY": "off"})["adjust_day_buy"])

    def test_不認得的順位值報錯(self):
        with self.assertRaises(ValueError):
            self.disc({"ARK_ADJUST_ORDER": "roi"})
