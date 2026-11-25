"""每日流程稽核：決策包 → 執行邊界 → 決策 → 硬閘門 → 送單 → 結算 → 盤後同步，逐步核對有沒有做、做得對不對。

使用者 2026-11-25：複盤要順便審查每天的操作流程與決策單是否寫清楚。這裡只做
機械檢查（檔案在不在、欄位齊不齊、數字對不對得上），不判斷決策好壞——那是複盤層
的事。結果寫進複盤報告，複盤層必須逐條回應（daily.py 驗檢討記錄）。

純邏輯，不讀檔：呼叫端（review.py）把當日的決策包、執行邊界、journal 紀錄與日誌行
交進來。
"""
import journal

OK, FAIL, PENDING = "✅", "❌", "⏳"


def _step(name, status, detail=""):
    return {"step": name, "status": status, "detail": detail}


def _packet_step(packet):
    if not packet:
        return _step("決策包", FAIL, "當日決策包不存在")
    problems = []
    holdings = packet.get("ark", {}).get("holdings", {})
    declared = packet.get("ark", {}).get("declared_count")
    if declared is not None and len(holdings) < declared:
        problems.append(f"只讀到 {len(holdings)} 檔，App 宣告 {declared} 檔")
    disc = packet.get("discipline", {})
    if disc.get("adjust_required_before_buy"):
        if not any(h.get("suggest_qty") is not None for h in holdings.values()):
            problems.append(f"調節日（參考調節 {disc.get('adjust_amount', 0):,.0f}）沒讀到任何逐檔建議調節")
        if disc.get("sellable") and not disc.get("sell_priority"):
            problems.append("調節日有可賣部位，sell_priority 卻是空的")
    return _step("決策包", FAIL if problems else OK, "；".join(problems))


def _envelope_step(packet, envelope):
    if envelope is None:
        return _step("執行邊界", FAIL, "當日執行邊界不存在")
    if packet and envelope.get("packet_hash") != packet.get("hash"):
        return _step("執行邊界", FAIL, "執行邊界的 packet_hash 與決策包不符")
    return _step("執行邊界", OK)


def _decision_step(decision, missed, rejected):
    if decision is None:
        return _step("決策", FAIL, f"缺席：{missed}" if missed else "沒有鎖定的決策")
    problems = journal.documentation_violations(decision)
    if decision.get("violations"):
        problems.append(f"硬規則覆寫寫入 {len(decision['violations'])} 項")
    note = f"退回重想 {rejected} 次後通過" if rejected else ""
    detail = "；".join(problems + ([note] if note else []))
    return _step("決策", FAIL if problems else OK, detail)


def _gate_step(decision, packet, envelope):
    """用現行硬閘門重驗鎖定的決策：抓得到鎖定前沒擋、或閘門上線前的違規。"""
    if decision is None or not packet:
        return _step("硬閘門重驗", PENDING, "沒有決策或決策包可驗")
    v = journal.validate_orders(decision.get("orders", []), packet, envelope)
    return _step("硬閘門重驗", FAIL if v else OK, "；".join(v))


def _execution_step(decision, executions):
    orders = (decision or {}).get("orders", [])
    if not orders:
        return _step("送單", OK, "不動作")
    if not executions:
        return _step("送單", FAIL, f"{len(orders)} 筆單沒有送單紀錄")
    legs = [leg for e in executions for leg in e.get("legs", [])]
    bad = [f"{leg.get('action')} {leg.get('code')}" for leg in legs if not leg.get("ok")]
    sent = {(leg.get("action"), leg.get("code")) for leg in legs if leg.get("ok")}
    missing = [f"{o['action']} {o['code']}" for o in orders if (o["action"], o["code"]) not in sent]
    problems = ([f"送出失敗：{'、'.join(bad)}"] if bad else []) + \
               ([f"沒送出：{'、'.join(missing)}"] if missing else [])
    return _step("送單", FAIL if problems else OK, "；".join(problems) or f"{len(legs)} 腿")


def _fill_step(decision, fill, settle_due):
    if not (decision or {}).get("orders"):
        return _step("成交對回", OK, "不動作")
    if fill is None:
        return (_step("成交對回", FAIL, "已過結算時點仍沒有成交對回") if settle_due
                else _step("成交對回", PENDING, "下一交易日對回"))
    return _step("成交對回", OK, f"成交 {len(fill.get('fills', []))} 筆、"
                                f"未成交 {len(fill.get('unfilled', []))} 筆")


def _settle_step(date, log_lines):
    done = any(f"✅ {date} 盤後結算完成" in line for line in log_lines)
    return _step("盤後結算", OK if done else FAIL, "" if done else "日誌沒有「盤後結算完成」")


def audit_day(date, *, packet, envelope, decision, missed=None, executions=(), fill=None,
              rejected=0, log_lines=(), settle_due=True):
    """當日流程逐步的檢查結果（list of {step, status, detail}）。"""
    steps = [_packet_step(packet), _envelope_step(packet, envelope),
             _decision_step(decision, missed, rejected), _gate_step(decision, packet, envelope),
             _execution_step(decision, executions), _fill_step(decision, fill, settle_due),
             _settle_step(date, log_lines)]
    errors = [line.split("] ", 1)[-1] for line in log_lines if "🛑" in line]
    steps.append(_step("日誌錯誤", FAIL if errors else OK, "；".join(errors[:3])))
    return steps


def failures(steps):
    return [s for s in steps if s["status"] == FAIL]


def adjust_view(packet, envelope, decision):
    """調節日的選檔對照：可賣部位（報酬率）、順位、實際賣出、被跳過而能成單的檔。

    回答「賣了哪幾檔、為什麼是它們」——賣出側原本完全沒有這張表，賣小賺留大賺
    （2026-11-24、11-25）複盤看不出來。非調節日回 None。
    """
    disc = (packet or {}).get("discipline", {})
    if not disc.get("adjust_required_before_buy"):
        return None
    holdings = packet.get("ark", {}).get("holdings", {})
    quotes = packet.get("market", {}).get("quotes", {})
    positions = packet.get("account", {}).get("positions", {})
    min_value = ((envelope or {}).get("limits") or {}).get("min_trade_value") or 0.0
    sells = {}
    for o in (decision or {}).get("orders", []):
        if o["action"] == "sell":
            sells[o["code"]] = sells.get(o["code"], 0) + o["qty"]
    by_roi = sorted(disc.get("sellable", []), key=lambda c: -(holdings.get(c, {}).get("roi") or 0))
    rows, skipped = [], []
    for code in by_roi:
        price = (quotes.get(code) or {}).get("close")
        qty = (positions.get(code) or {}).get("qty", 0)
        sold = sells.get(code, 0)
        feasible = bool(price) and journal._can_form_order(qty, price, min_value)
        rows.append({"code": code, "roi": holdings.get(code, {}).get("roi"),
                     "suggest_qty": holdings.get(code, {}).get("suggest_qty"),
                     "qty": qty, "price": price, "sold": sold, "feasible": feasible})
        if not sold and feasible and any(sells.get(c) for c in by_roi[by_roi.index(code) + 1:]):
            skipped.append(code)
    covered = sum(q * ((quotes.get(c) or {}).get("close") or 0) for c, q in sells.items())
    return {"adjust_amount": disc.get("adjust_amount"), "sell_order": disc.get("sell_order", "app"),
            "sell_priority": disc.get("sell_priority", []), "rows": rows,
            "covered": covered, "skipped_higher_roi": skipped}


def funds_line(points, date):
    """當日資金：淨值、較前一點的變化、現金、自峰值回撤。points 為 equity.jsonl 全部點。"""
    points = sorted((p for p in points if p.get("date") and p.get("total") is not None),
                    key=lambda p: p["date"])
    today = next((p for p in points if p["date"] == date), None)
    if today is None:
        return None
    before = [p for p in points if p["date"] < date]
    peak = max([p["total"] for p in before] + [today["total"]])
    change = today["total"] - before[-1]["total"] if before else None
    return {"total": today["total"], "change": change, "cash": today.get("cash"),
            "drawdown": today["total"] / peak - 1 if peak else None}
