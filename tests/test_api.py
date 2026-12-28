import pytest

from tests.conftest import add_instrument, plan_body, put_account


def plan_of(snapshot, plan_id):
    return next(item for item in snapshot["plans"] if item["id"] == plan_id)


def test_chapter12_flow_and_cooling_rejection(client):
    put_account(client)
    instrument_id = add_instrument(client)
    preview = client.post("/api/plans/preview", json=plan_body(instrument_id)).json()
    assert preview["errors"] == []
    assert preview["w_max"] == pytest.approx(109090.91, abs=0.001)
    assert preview["slices"] == [20000, 20000, 20000, 20000, 20000]
    assert preview["entry_lines"]["up"] == 120
    assert preview["entry_lines"]["pause"] == 92
    assert preview["entry_lines"]["cancel"] == 90

    missing = client.post("/api/plans", json=plan_body(instrument_id, invalidation=""))
    assert missing.status_code == 400
    assert "失效条件" in missing.json()["detail"]
    too_big = client.post("/api/plans", json=plan_body(instrument_id, w_approved=110000))
    assert too_big.status_code == 400
    assert "W_max" in too_big.json()["detail"]

    created = client.post("/api/plans", json=plan_body(instrument_id))
    assert created.status_code == 200, created.text
    plan_id = created.json()["id"]
    bought = client.post(
        f"/api/plans/{plan_id}/fills",
        json={
            "side": "buy",
            "trade_date": "2026-11-23",
            "session": "am",
            "price": 100,
            "shares": 200,
            "vwap": 100,
            "reason": "entry",
        },
    )
    assert bought.status_code == 200, bought.text
    chased = client.post(
        f"/api/plans/{plan_id}/fills",
        json={
            "side": "buy",
            "trade_date": "2026-11-24",
            "session": "am",
            "price": 104,
            "shares": 100,
            "vwap": 100,
            "reason": "entry",
        },
    )
    assert chased.status_code == 400
    assert "3%" in chased.json()["detail"]

    for day, price in (("2026-11-24", 130), ("2026-11-25", 117)):
        marked = client.post(
            f"/api/plans/{plan_id}/marks",
            json={"trade_date": day, "price": price, "source": "手工收盘", "kind": "close"},
        )
        assert marked.status_code == 200, marked.text

    snapshot = client.get("/api/snapshot", params={"as_of": "2026-11-25"}).json()
    view = plan_of(snapshot, plan_id)["view"]
    assert view["p0"] == 100
    assert view["h"] == 130
    assert view["r"] == 130
    assert view["tier_prices"]["d10"] == 117
    assert view["tier_prices"]["d15"] == 110.5
    assert view["tier_prices"]["d20"] == 104
    assert view["sell_need"] == 100
    assert any("原始持仓的 50%" in item["detail"] for item in snapshot["actions"])
    assert snapshot["quarterly"]["evaluation_ready"] is False

    sold = client.post(
        f"/api/plans/{plan_id}/fills",
        json={
            "side": "sell",
            "trade_date": "2026-11-25",
            "session": "pm",
            "price": 117,
            "shares": 100,
            "reason": "tier1",
        },
    )
    assert sold.status_code == 200, sold.text
    after = client.get("/api/snapshot", params={"as_of": "2026-11-25"}).json()
    cooled = plan_of(after, plan_id)["view"]
    assert cooled["cooling_active"] is True
    assert cooled["cooling_until"] == "2026-12-09"
    assert cooled["shares"] == 100

    rejected = client.post(
        f"/api/plans/{plan_id}/fills",
        json={
            "side": "buy",
            "trade_date": "2026-11-26",
            "session": "am",
            "price": 110,
            "shares": 100,
            "vwap": 110,
            "reason": "entry",
        },
    )
    assert rejected.status_code == 400
    assert "冷静期" in rejected.json()["detail"]
    breach = client.post(
        f"/api/plans/{plan_id}/fills",
        json={
            "side": "buy",
            "trade_date": "2026-11-26",
            "session": "am",
            "price": 110,
            "shares": 100,
            "vwap": 110,
            "reason": "entry",
            "record_breach": True,
            "off_rule_reason": "情绪买回",
        },
    )
    assert breach.status_code == 200, breach.text
    flagged = client.get("/api/snapshot", params={"as_of": "2026-11-26"}).json()
    assert flagged["quarterly"]["off_rule_count"] == 1
    assert flagged["quarterly"]["stats"] is None


def test_defensive_neutral_and_correlation(client):
    put_account(client, regime_intent="defensive")
    instrument_id = add_instrument(client)
    blocked = client.post("/api/plans", json=plan_body(instrument_id))
    assert blocked.status_code == 400
    assert "防守" in blocked.json()["detail"]

    put_account(client, regime_intent="neutral")
    preview = client.post("/api/plans/preview", json=plan_body(instrument_id)).json()
    assert preview["executable_now"] == 50000
    assert any("50%" in note for note in preview["notes"])

    put_account(client, regime_intent="aggressive")
    first = client.post("/api/plans", json=plan_body(instrument_id))
    assert first.status_code == 200, first.text
    second_id = add_instrument(client, code="DEMO2", name="同类股份", theme="另一个主题")
    second = client.post("/api/plans", json=plan_body(second_id))
    assert second.status_code == 200, second.text
    buy = client.post(
        f"/api/plans/{first.json()['id']}/fills",
        json={"side": "buy", "trade_date": "2026-11-23", "price": 100, "shares": 100, "vwap": 100, "reason": "entry"},
    )
    assert buy.status_code == 200, buy.text
    crowded = client.post(
        f"/api/plans/{second.json()['id']}/fills",
        json={"side": "buy", "trade_date": "2026-11-23", "price": 100, "shares": 100, "vwap": 100, "reason": "entry"},
    )
    assert crowded.status_code == 400
    assert "高度相关" in crowded.json()["detail"]
    weekend = client.post(
        f"/api/plans/{second.json()['id']}/fills",
        json={"side": "buy", "trade_date": "2026-11-28", "price": 100, "shares": 100, "vwap": 100, "reason": "entry"},
    )
    assert weekend.status_code == 400
    assert "交易日" in weekend.json()["detail"]


def test_position_book_keeps_cost_price_and_size(client):
    opened = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-24",
        "price": 100,
        "shares": 200,
    })
    assert opened.status_code == 200, opened.text
    added = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "growth",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-25",
        "price": 110,
        "shares": 100,
    })
    assert added.status_code == 200, added.text
    marked = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "growth",
        "action": "price",
        "trade_date": "2026-11-26",
        "price": 90,
    })
    assert marked.status_code == 200, marked.text
    snapshot = client.get("/api/snapshot", params={"as_of": "2026-11-26"}).json()
    plan = snapshot["plans"][0]
    assert plan["code"] == "600519"
    assert plan["asset_type"] == "growth"
    assert plan["view"]["shares"] == 300
    assert plan["view"]["c"] == pytest.approx(103.3333, abs=0.0001)
    assert plan["view"]["last_price"] == 90
    logged = client.get("/api/activity").json()
    assert [(item["action"], item["subject"]) for item in logged["items"]] == [
        ("记入", "买入单只股票"),
        ("记入", "买入单只股票"),
    ]
    assert [(row["side"], row["price"], row["shares"]) for row in plan["fills"]] == [
        ("buy", 100, 200),
        ("buy", 110, 100),
    ]
    too_many = client.post("/api/positions", json={
        "code": "600519",
        "asset_type": "growth",
        "action": "trade",
        "side": "sell",
        "trade_date": "2026-11-26",
        "price": 90,
        "shares": 301,
    })
    assert too_many.status_code == 400
    assert "超过持仓" in too_many.json()["detail"]


def test_rebuy_after_flat_opens_a_new_position(client):
    first = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-24",
        "price": 10,
        "shares": 100,
    })
    assert first.status_code == 200, first.text
    sold = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "sell",
        "trade_date": "2026-11-25",
        "price": 12,
        "shares": 100,
    })
    assert sold.status_code == 200, sold.text
    again = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-26",
        "price": 20,
        "shares": 100,
    })
    assert again.status_code == 200, again.text
    assert again.json()["plan_id"] != first.json()["plan_id"]
    snapshot = client.get("/api/snapshot", params={"as_of": "2026-11-26"}).json()
    plans = [item for item in snapshot["plans"] if item["code"] == "600519"]
    assert len(plans) == 2
    closed = next(item for item in plans if item["view"]["shares"] == 0)
    opened = next(item for item in plans if item["view"]["shares"] == 100)
    assert closed["opened_on"] == "2026-11-24"
    assert closed["closed_on"] == "2026-11-25"
    assert closed["view"]["realized_pnl"] == pytest.approx(200)
    assert opened["opened_on"] == "2026-11-26"
    assert opened["closed_on"] is None
    assert opened["view"]["c"] == pytest.approx(20)
    assert [(row["side"], row["price"], row["shares"]) for row in closed["fills"]] == [
        ("buy", 10, 100),
        ("sell", 12, 100),
    ]
    assert [(row["side"], row["price"], row["shares"]) for row in opened["fills"]] == [
        ("buy", 20, 100),
    ]


def test_partial_sale_keeps_unit_cost_and_new_buy_weights_remaining_shares(client):
    client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-24",
        "price": 100,
        "shares": 200,
    })
    client.post("/api/positions", json={
        "code": "600519",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "sell",
        "trade_date": "2026-11-25",
        "price": 110,
        "shares": 100,
    })
    added = client.post("/api/positions", json={
        "code": "600519",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-26",
        "price": 120,
        "shares": 10,
    })
    assert added.status_code == 200, added.text
    view = client.get("/api/snapshot", params={"as_of": "2026-11-26"}).json()["plans"][0]["view"]
    assert view["shares"] == 110
    assert view["c"] == pytest.approx(101.8182, abs=0.0001)


def test_reported_nav_becomes_a_factor_on_the_system_nav(client):
    put_account(client, cash=1_000_000, nav=1_000_000)
    saved = client.post("/api/account/nav-report", json={"reported_nav": 0.78, "system_nav": 0.8})
    assert saved.status_code == 200, saved.text
    assert saved.json()["nav_factor"] == pytest.approx(0.975)
    assert saved.json()["reported_nav"] == pytest.approx(0.78)
    assert saved.json()["reported_system_nav"] == pytest.approx(0.8)
    account = client.get("/api/snapshot", params={"as_of": "2026-11-27"}).json()["account"]
    assert account["nav_factor"] == pytest.approx(0.975)
    logged = client.get("/api/activity").json()["items"]
    assert logged[0]["subject"] == "修正净值"
    direct = client.post("/api/account/nav-report", json={"nav_factor": 0.975, "system_nav": 0.8})
    assert direct.status_code == 200, direct.text
    assert direct.json()["nav_factor"] == pytest.approx(0.975)
    assert direct.json()["reported_nav"] == pytest.approx(0.78)
    cleared = client.post("/api/account/nav-report", json={"clear": True})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["nav_factor"] == 1
    again = client.get("/api/snapshot", params={"as_of": "2026-11-27"}).json()["account"]
    assert again["nav_factor"] == 1
    assert again["reported_nav"] is None


def test_subscription_after_a_loss_keeps_unit_nav(client):
    put_account(client, cash=1_000_000, nav=1_000_000)
    bought = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-24",
        "price": 100,
        "shares": 100,
    })
    assert bought.status_code == 200, bought.text
    marked = client.post("/api/positions", json={
        "code": "600519",
        "asset_type": "large_cap",
        "action": "price",
        "trade_date": "2026-11-26",
        "price": 80,
    })
    assert marked.status_code == 200, marked.text
    added = client.post("/api/capital", json={
        "contributor": "张三",
        "occurred_at": "2026-11-26T16:00",
        "kind": "in",
        "amount": 9980,
    })
    assert added.status_code == 200, added.text
    assert added.json()["units"] == 1_010_000
    account = client.get("/api/snapshot", params={"as_of": "2026-11-26"}).json()["account"]
    assert account["units"] == 1_010_000
    assert account["cash"] == 999_980


def test_already_split_plans_collapse_when_the_book_is_read(client, tmp_path):
    import sqlite3

    opened = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-24",
        "price": 10,
        "shares": 100,
    })
    assert opened.status_code == 200, opened.text
    plan_id = opened.json()["plan_id"]
    db = sqlite3.connect(tmp_path / "users" / "1.db")
    db.execute(
        """
        INSERT INTO plans (
          instrument_id, thesis, catalyst, risks_json, invalidation, horizon,
          regime_snapshot, w_approved, w_max, entry_days, reference_price,
          liquidity_ok, industry_ok, fundamental_ok, new_fact, created_at
        )
        SELECT instrument_id, thesis, catalyst, risks_json, invalidation, horizon,
               regime_snapshot, w_approved, w_max, entry_days, reference_price,
               liquidity_ok, industry_ok, fundamental_ok, new_fact, created_at
        FROM plans WHERE id = ?
        """,
        (plan_id,),
    )
    extra = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.execute(
        """
        INSERT INTO fills (
          plan_id, side, trade_date, session, price, shares, amount, vwap, reason,
          slippage, off_rule, off_rule_reason, note, created_at
        ) VALUES (?, 'buy', '2026-11-26', 'am', '20', '40', '800', NULL, 'entry', NULL, 0, '', '', '2026-11-26T00:00:00')
        """,
        (extra,),
    )
    db.commit()
    db.close()
    snapshot = client.get("/api/snapshot", params={"as_of": "2026-11-26"}).json()
    plans = [item for item in snapshot["plans"] if item["code"] == "600519"]
    assert len(plans) == 1
    assert plans[0]["id"] == plan_id
    assert plans[0]["view"]["shares"] == 140
    assert plans[0]["view"]["c"] == pytest.approx(12.8571, abs=0.0001)


def test_fill_edits_stay_with_the_owner_unless_admin(client):
    opened = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-24",
        "price": 100,
        "shares": 10,
    })
    assert opened.status_code == 200, opened.text
    snap = client.get("/api/snapshot", params={"as_of": "2026-11-24"}).json()
    fill_id = snap["plans"][0]["fills"][0]["id"]
    edited = client.patch(f"/api/positions/fills/{fill_id}", json={
        "side": "buy",
        "trade_date": "2026-11-24",
        "price": 120,
        "shares": 10,
    })
    assert edited.status_code == 200, edited.text
    again = client.get("/api/snapshot", params={"as_of": "2026-11-24"}).json()
    assert again["plans"][0]["view"]["c"] == 120
    log = client.get("/api/activity").json()
    assert log["admin"] is True
    assert any(item["action"] == "修改" and item["subject"] == "修改单只股票" and item["code"] == "600519" for item in log["items"])

    other = client.raw.post("/api/auth/register", json={"username": "other2", "password": "secret2"})
    assert other.status_code == 200, other.text
    token = other.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    denied = client.raw.post(
        f"/api/positions/fills/{fill_id}/withdraw",
        params={"owner_id": "1"},
        headers=headers,
    )
    assert denied.status_code == 403
    created = client.raw.post("/api/positions", headers=headers, json={
        "code": "000001",
        "name": "平安银行",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-24",
        "price": 10,
        "shares": 100,
    })
    assert created.status_code == 200, created.text
    foreign = client.raw.get("/api/snapshot", params={"as_of": "2026-11-24"}, headers=headers).json()
    foreign_id = foreign["plans"][0]["fills"][0]["id"]
    withdrawn = client.post(f"/api/positions/fills/{foreign_id}/withdraw", params={"owner_id": other.json()["user"]["id"]})
    assert withdrawn.status_code == 200, withdrawn.text
    combined = client.get("/api/activity").json()
    assert any(item["owner_name"] == "other2" and item["action"] == "撤回" and item["subject"] == "买入单只股票" for item in combined["items"])
    hidden = client.raw.get("/api/activity", headers=headers).json()
    assert hidden["admin"] is False
    assert all(item["owner_name"] == "other2" for item in hidden["items"])


def test_capital_flows_move_cash_without_typing_assets(client):
    put_account(client, cash=1_000_000, nav=1_000_000)
    opened = client.post("/api/capital", json={
        "contributor": "张三",
        "occurred_at": "2026-11-27T09:30",
        "kind": "in",
        "amount": 200000,
        "note": "首笔",
    })
    assert opened.status_code == 200, opened.text
    book = opened.json()
    assert book["cash"] == 1_200_000
    assert book["contributed"] == 200000
    assert book["opening"] == 1_000_000
    assert book["principal"] == 1_200_000
    assert book["units"] == 1_200_000
    snap = client.get("/api/snapshot", params={"as_of": "2026-11-27"}).json()["account"]
    assert snap["principal"] == 1_200_000
    assert snap["units"] == 1_200_000
    assert book["contributors"][0]["name"] == "张三"
    assert book["flows"][0]["kind_label"] == "出资"
    bought = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-24",
        "price": 100,
        "shares": 100,
    })
    assert bought.status_code == 200, bought.text
    after_trade = client.get("/api/capital").json()
    assert after_trade["cash"] == 1_190_000
    assert after_trade["trade_cash"] == -10000
    assert after_trade["opening"] == 1_000_000
    flow_id = book["flows"][0]["id"]
    edited = client.patch(f"/api/capital/{flow_id}", json={
        "contributor": "李四",
        "occurred_at": "2026-11-27T10:00",
        "kind": "in",
        "amount": 150000,
    })
    assert edited.status_code == 200, edited.text
    assert edited.json()["cash"] == 1_140_000
    assert edited.json()["contributors"][0]["name"] == "李四"
    too_much = client.post("/api/capital", json={
        "contributor": "张三",
        "occurred_at": "2026-11-27T11:00",
        "kind": "out",
        "amount": 2_000_000,
    })
    assert too_much.status_code == 400
    assert "负数" in too_much.json()["detail"]
    withdrawn = client.post(f"/api/capital/{flow_id}/withdraw")
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["cash"] == 990_000
    assert withdrawn.json()["flows"] == []
    logged = client.get("/api/activity").json()
    pairs = [(item["action"], item["subject"]) for item in logged["items"]]
    assert ("记入", "出资") in pairs
    assert ("修改", "出资") in pairs
    assert ("撤回", "出资") in pairs
    other = client.raw.post("/api/auth/register", json={"username": "cashother", "password": "secret2"})
    denied = client.raw.post("/api/capital", headers={"Authorization": f"Bearer {other.json()['token']}"}, json={
        "contributor": "外人",
        "occurred_at": "2026-11-27T12:00",
        "kind": "in",
        "amount": 1,
        "owner_id": "1",
    })
    assert denied.status_code == 403


def test_dividend_and_bonus_adjust_cost_without_changing_opening_cash(client):
    put_account(client, cash=1_000_000, nav=1_000_000)
    bought = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-24",
        "price": 10,
        "shares": 100,
    })
    assert bought.status_code == 200, bought.text
    plan_id = client.get("/api/snapshot", params={"as_of": "2026-11-25"}).json()["plans"][0]["id"]
    booked = client.post(f"/api/positions/{plan_id}/actions", json={
        "action_date": "2026-11-25",
        "prev_close": 10,
        "cash_per_ten": 5,
        "bonus_per_ten": 10,
    })
    assert booked.status_code == 200, booked.text
    after = client.get("/api/snapshot", params={"as_of": "2026-11-25"}).json()["plans"][0]
    assert after["view"]["shares"] == pytest.approx(200)
    assert after["view"]["c"] == pytest.approx(4.75)
    action = after["actions"][0]
    assert action["note"] == "10派5送转10"
    assert action["cash_amount"] == 50
    assert action["entitled_shares"] == 100
    book = client.get("/api/capital").json()
    assert book["cash"] == 999_050
    assert book["dividend"] == 50
    assert book["trade_cash"] == -1000
    assert book["opening"] == 1_000_000
    prior = client.get("/api/snapshot", params={"as_of": "2026-11-24"}).json()["plans"][0]["view"]
    assert prior["shares"] == pytest.approx(100)
    assert prior["c"] == pytest.approx(10)
    logged = [(item["action"], item["subject"]) for item in client.get("/api/activity").json()["items"]]
    assert ("记入", "分红送转") in logged
    edited = client.patch(f"/api/positions/actions/{action['id']}", json={
        "action_date": "2026-11-25",
        "prev_close": 10,
        "cash_per_ten": 5,
        "bonus_per_ten": 0,
    })
    assert edited.status_code == 200, edited.text
    cash_only = client.get("/api/snapshot", params={"as_of": "2026-11-25"}).json()["plans"][0]["view"]
    assert cash_only["shares"] == pytest.approx(100)
    assert cash_only["c"] == pytest.approx(9.5)
    blocked = client.post(f"/api/positions/{plan_id}/actions", json={
        "action_date": "2026-11-24",
        "prev_close": 10,
        "cash_per_ten": 1,
    })
    assert blocked.status_code == 400
    assert "更晚" in blocked.json()["detail"]
    withdrawn = client.post(f"/api/positions/actions/{action['id']}/withdraw")
    assert withdrawn.status_code == 200, withdrawn.text
    restored = client.get("/api/snapshot", params={"as_of": "2026-11-25"}).json()["plans"][0]
    assert restored["actions"] == []
    assert restored["view"]["c"] == pytest.approx(10)
    assert restored["view"]["shares"] == pytest.approx(100)
    finished = client.get("/api/capital").json()
    assert finished["cash"] == 999_000
    assert finished["dividend"] == 0
    assert finished["opening"] == 1_000_000
    same_day = client.post(f"/api/positions/{plan_id}/actions", json={
        "action_date": "2026-11-24",
        "prev_close": 10,
        "cash_per_ten": 1,
    })
    assert same_day.status_code == 400
    assert "没有持仓" in same_day.json()["detail"]


def test_rule_version_changes_sizing_and_can_return_to_v2(client):
    catalog = client.get("/api/rules")
    assert catalog.status_code == 200, catalog.text
    original = catalog.json()
    assert original["versions"][0]["name"] == "V2.0"
    params = original["versions"][0]["params"]
    params["asset_caps"]["large_cap"] = 0.08
    saved = client.post("/api/rules", json={"name": "更紧的大盘上限", "note": "验收可配置", "params": params})
    assert saved.status_code == 200, saved.text
    assert saved.json()["active"] is True
    put_account(client)
    instrument_id = add_instrument(client)
    preview = client.post("/api/plans/preview", json=plan_body(instrument_id)).json()
    assert preview["w_max"] == pytest.approx(80000, abs=0.001)
    restored = client.post(f"/api/rules/{original['active_id']}/activate")
    assert restored.status_code == 200, restored.text
    again = client.post("/api/plans/preview", json=plan_body(instrument_id)).json()
    assert again["w_max"] == pytest.approx(109090.91, abs=0.001)
    listed = client.get("/api/rules").json()
    assert [item["name"] for item in listed["versions"]] == ["V2.0", "更紧的大盘上限"]
    assert listed["versions"][0]["active"] is True


def test_only_admin_can_backup_and_restore(client, monkeypatch):
    key = "td-backups/20261130T010000000000+0800.tar.gz"
    calls = {}

    def fake_list():
        return [key]

    def fake_backup():
        calls["backup"] = True
        return {
            "key": "td-backups/20261130T120000000000+0800.tar.gz",
            "created_at": "2026-11-30T12:00:00+08:00",
            "files": 1,
            "redis_keys": 2,
            "removed": [],
        }

    def fake_restore(chosen="", file="", latest=False, force=False):
        calls["restore"] = (chosen, force)
        return {"created_at": "2026-11-30T01:00:00+08:00", "files": ["a"], "redis_keys": 3, "saved": ["old"], "key": chosen}

    monkeypatch.setattr("td_api.backup.list_from_env", fake_list)
    monkeypatch.setattr("td_api.backup.backup_from_env", fake_backup)
    monkeypatch.setattr("td_api.backup.restore_from_env", fake_restore)

    other = client.raw.post("/api/auth/register", json={"username": "backupother", "password": "secret2"})
    assert other.status_code == 200, other.text
    headers = {"Authorization": f"Bearer {other.json()['token']}"}
    denied = client.raw.get("/api/backups", headers=headers)
    assert denied.status_code == 403
    denied_run = client.raw.post("/api/backups", headers=headers)
    assert denied_run.status_code == 403

    listed = client.get("/api/backups")
    assert listed.status_code == 200, listed.text
    assert listed.json()["keys"] == [key]
    made = client.post("/api/backups")
    assert made.status_code == 200, made.text
    assert calls["backup"] is True
    assert client.get("/api/backups").json()["last_key"].endswith("120000000000+0800.tar.gz")
    missing = client.post("/api/backups/restore", json={"key": "td-backups/missing.tar.gz"})
    assert missing.status_code == 400
    assert "找不到" in missing.json()["detail"]
    assert "restore" not in calls
    restored = client.post("/api/backups/restore", json={"key": key})
    assert restored.status_code == 200, restored.text
    assert calls["restore"] == (key, True)
    assert restored.json()["files"] == 1


def test_history_backfill_keeps_cash_and_rebuilds_nav(client):
    put_account(client, cash=8_000_000, nav=8_000_000)
    recorded = client.post("/api/capital/history", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "fills": [
            {"side": "buy", "trade_date": "2026-11-24", "price": 50, "shares": 200000},
            {"side": "sell", "trade_date": "2026-11-25", "price": 40, "shares": 200000},
        ],
    })
    assert recorded.status_code == 200, recorded.text
    book = client.get("/api/capital").json()
    assert book["cash"] == 8_000_000
    assert book["trade_cash"] == -2_000_000
    assert book["opening"] == 10_000_000
    assert book["units"] == 10_000_000
    snap = client.get("/api/snapshot", params={"as_of": "2026-11-26"}).json()
    assets = snap["account"]["cash"]
    assert assets / snap["account"]["units"] == pytest.approx(0.8)
    closed = [item for item in snap["plans"] if item["code"] == "600519"]
    assert len(closed) == 1
    assert closed[0]["view"]["shares"] == 0
    assert closed[0]["view"]["realized_pnl"] == pytest.approx(-2_000_000)
    assert closed[0]["fills"][0]["backfill"] is True


def test_history_cash_loss_rebuilds_opening_without_moving_cash(client):
    put_account(client, cash=8_000_000, nav=8_000_000)
    recorded = client.post("/api/capital/history-pnl", json={
        "occurred_on": "2026-11-24",
        "kind": "loss",
        "amount": 2_000_000,
        "note": "录入前亏损",
    })
    assert recorded.status_code == 200, recorded.text
    book = recorded.json()
    assert book["cash"] == 8_000_000
    assert book["history_pnl"] == -2_000_000
    assert book["opening"] == 10_000_000
    assert book["units"] == 10_000_000
    snap = client.get("/api/snapshot", params={"as_of": "2026-11-26"}).json()["account"]
    assert snap["cash"] / snap["units"] == pytest.approx(0.8)


def test_sell_on_a_closed_day_is_rejected_and_open_lot_can_sell(client):
    put_account(client)
    bought = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-24",
        "price": 10,
        "shares": 100,
    })
    assert bought.status_code == 200, bought.text
    weekend = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "sell",
        "trade_date": "2026-12-27",
        "price": 12,
        "shares": 10,
        "plan_id": bought.json()["plan_id"],
    })
    assert weekend.status_code == 400
    assert "不是沪深交易日" in weekend.json()["detail"]
    sold = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "sell",
        "trade_date": "2026-12-25",
        "price": 12,
        "shares": 10,
        "plan_id": bought.json()["plan_id"],
    })
    assert sold.status_code == 200, sold.text
    snap = client.get("/api/snapshot", params={"as_of": "2026-12-25"}).json()
    plan = next(item for item in snap["plans"] if item["id"] == bought.json()["plan_id"])
    assert plan["view"]["shares"] == 90
    assert snap["account"]["last_trading_day"] == "2026-12-25"


PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def test_trading_week_uses_the_first_and_last_session():
    from datetime import date
    from td_core.calendar import latest_trading_week, trading_week

    week = trading_week(date(2026, 12, 28))
    assert week == {"week_start": "2026-12-28", "first_day": "2026-12-28", "last_day": "2026-12-31"}
    holiday = trading_week(date(2026, 10, 1))
    assert holiday == {"week_start": "2026-09-28", "first_day": "2026-09-28", "last_day": "2026-09-30"}
    assert latest_trading_week(date(2026, 10, 1))["week_start"] == "2026-09-28"
    assert latest_trading_week(date(2026, 12, 27))["week_start"] == "2026-12-21"


def test_weekly_conclusion_keeps_text_and_image(client):
    listed = client.get("/api/weekly", params={"as_of": "2026-12-28"}).json()
    assert listed["current"]["week_start"] == "2026-12-28"
    starts = [item["week_start"] for item in listed["weeks"]]
    assert "2026-12-28" in starts
    assert "2026-01-05" in starts
    assert "2025-12-29" in starts
    saved = client.put("/api/weekly/2026-12-30", json={"body": "这周先看消费，仓位不加。"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["week_start"] == "2026-12-28"
    assert saved.json()["body"] == "这周先看消费，仓位不加。"
    pictured = client.post("/api/weekly/2026-12-28/images", json={"filename": "note.png", "data": PNG})
    assert pictured.status_code == 200, pictured.text
    image_id = pictured.json()["images"][0]["id"]
    raw = client.get(f"/api/weekly/images/{image_id}")
    assert raw.status_code == 200
    assert raw.headers["content-type"].startswith("image/png")
    assert raw.content.startswith(b"\x89PNG")
    again = client.get("/api/weekly/2026-12-28").json()
    assert again["images"][0]["filename"] == "note.png"
    cleared = client.delete("/api/weekly/2026-12-28")
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["body"] == ""
    assert cleared.json()["images"] == []
    activity = client.get("/api/activity").json()["items"]
    assert any(item["subject"] == "周结论" and item["action"] == "记入" for item in activity)


def test_stock_pnl_alert_can_be_saved(client):
    put_account(client)
    bought = client.post("/api/positions", json={
        "code": "600519",
        "name": "贵州茅台",
        "asset_type": "large_cap",
        "action": "trade",
        "side": "buy",
        "trade_date": "2026-11-24",
        "price": 10,
        "shares": 100,
    })
    assert bought.status_code == 200, bought.text
    saved = client.post("/api/positions/alert", json={
        "code": "600519",
        "alert_profit": "0.1",
        "alert_loss": "0.05",
    })
    assert saved.status_code == 200, saved.text
    plan = client.get("/api/snapshot", params={"as_of": "2026-11-24"}).json()["plans"][0]
    assert plan["alert_profit"] == pytest.approx(0.1)
    assert plan["alert_loss"] == pytest.approx(0.05)
