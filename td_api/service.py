"""把手册规则应用到 SQLite 里的账户和成交。"""

from __future__ import annotations

import json
import base64
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from td_core.actions import build_actions
from td_core.calendar import (
    add_trading_days,
    calendar_warning,
    closed_days,
    is_trading_day,
    latest_trading_week,
    previous_trading_day,
    trading_week,
    trading_weeks_between,
)
from td_core.handbook import HANDBOOK
from td_core.num import money, px, store_decimal
from td_core.quotes import QuoteError, normalize
from td_core.params import RuleParams, pct_text, ratio_text
from td_core.portfolio import Corp, Lot, Mark, PositionView, _factor, blocks_new_plan, build_position, carrying_cost, entitled_shares, forward_adjust
from td_core.rules import (
    ASSET_CAPS,
    ASSET_LABELS,
    REGIME_CAPS,
    REGIME_LABELS,
    Bucket,
    assess_account,
    chase_blocked,
    check_risk_budget,
    cooling_buy_blocked,
    correlated,
    entry_slices,
    exposure_problems,
    field_problems,
    is_high_vol,
    p0_lines,
    regime_multiplier,
    sizing_note,
    tier_prices,
    w_max_amount,
)
from td_core.stats import ClosedTrade, quarterly_report
from td_api.db import Database

ENTRY_LABELS = {
    "open": "可建仓",
    "blocked": "闸门不允许",
    "pause_down": "下跌暂停",
    "stop_up": "上涨暂停",
    "cancelled": "建仓已取消",
    "abandoned": "已放弃剩余额度",
    "done": "计划额度已完成",
    "capped": "已到闸门额度",
    "veto": "重大否决",
}

def band_label(band: str, params: RuleParams) -> str:
    if band == "cost":
        return f"未盈利 {pct_text(params.anchor_multiple - 1)}，按成本控制"
    if band == "protect":
        return "已切换到高水位"
    if band == "floor_30":
        return f"盈利达到 {pct_text(params.profit_floor_multiple - 1)}，保护价不低于成本"
    if band == "run_50":
        return f"盈利达到 {pct_text(params.run_multiple - 1)}，不机械清仓"
    return "尚未形成高水位"


def buy_state_message(state: str, params: RuleParams) -> str:
    if state == "cancelled":
        return f"相对 P0 下跌达到 {pct_text(1 - params.p0_cancel)}，本轮建仓已取消"
    if state == "pause_down":
        return f"建仓已暂停，需重新站上 {ratio_text(params.p0_reclaim)}×P0 并确认成交结构改善"
    if state == "stop_up":
        return f"相对 P0 上涨达到 {pct_text(params.p0_up - 1)}，停止剩余建仓"
    return BUY_STATE_BLOCK.get(state, "当前不能买入")

BUY_STATE_BLOCK = {
    "abandoned": "剩余建仓已放弃",
    "veto": "已登记重大否决，禁止买入",
    "cancelled": "相对 P0 下跌达到 10%，本轮建仓已取消",
    "pause_down": "建仓已暂停，需重新站上 0.95×P0 并确认成交结构改善",
    "stop_up": "相对 P0 上涨达到 20%，停止剩余建仓",
    "blocked": "防守状态原则上禁止新建仓",
    "capped": "已达到当前闸门允许的建仓额度",
    "done": "计划额度已经建完",
}


class ServiceError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def today_sh() -> date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def now_iso() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")


def _public_activity(row) -> dict:
    item = dict(row)
    action = item.get("action") or ""
    subject = item.get("subject") or ""
    summary = item.get("summary") or ""
    if not subject:
        if action in ("买入", "卖出"):
            subject = f"{action}单只股票"
            action = "记入"
        elif action == "记入":
            subject = "卖出单只股票" if "卖出" in summary else "买入单只股票"
        elif action == "撤回":
            subject = "卖出单只股票" if "卖出" in summary else "买入单只股票"
        elif action == "修改":
            if "总资产" in summary:
                subject = "修改总资产"
            elif "现金" in summary:
                subject = "修改现金"
            else:
                subject = "修改单只股票"
    item["action"] = action
    item["subject"] = subject
    return item


CAPITAL_KINDS = {"in": "出资", "out": "撤资"}
IMAGE_LIMIT = 4 * 1024 * 1024


def _decode_image(payload: str) -> bytes:
    text = (payload or "").strip()
    if "," in text and text.lower().startswith("data:"):
        text = text.split(",", 1)[1]
    try:
        raw = base64.b64decode(text, validate=True)
    except Exception as exc:
        raise ServiceError("图片内容读不出来") from exc
    if not raw:
        raise ServiceError("图片是空的")
    if len(raw) > IMAGE_LIMIT:
        raise ServiceError("单张图片不能超过 4MB")
    return raw


def _image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _image_name(value: str) -> str:
    name = (value or "image").strip().replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch.isalnum() or ch in "._- ")[:80].strip()
    return name or "image"


def parse_moment(value: str | None) -> str:
    text = (value or "").strip().replace(" ", "T")
    if len(text) == 10:
        text += "T00:00"
    if len(text) == 16:
        text += ":00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ServiceError("时间格式应为 YYYY-MM-DD HH:MM") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    return parsed.strftime("%Y-%m-%dT%H:%M:%S")


def parse_day(value: str | None, fallback: date | None = None) -> date:
    if not value:
        return fallback or today_sh()
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ServiceError("日期格式应为 YYYY-MM-DD") from exc


def dec(value: object, default: str = "0") -> Decimal:
    if value is None or value == "":
        return Decimal(default)
    return Decimal(str(value))


def num(value: Decimal | None, places: str = "0.0001") -> float | None:
    if value is None:
        return None
    quantized = Decimal(value).quantize(Decimal(places), rounding=ROUND_HALF_UP)
    return float(quantized)


def iso(day: date | None) -> str | None:
    return day.isoformat() if day else None


def _json_numbers(value):
    if isinstance(value, str):
        try:
            number = Decimal(value)
        except Exception:
            return value
        return float(number)
    if isinstance(value, list):
        return [_json_numbers(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_numbers(item) for key, item in value.items()}
    return value


def require_trading_day(day: date) -> None:
    if not is_trading_day(day):
        raise ServiceError("该日不是沪深交易日")


def position_code(value: str) -> str:
    text = (value or "").strip()
    try:
        return normalize(text)[0]
    except QuoteError:
        compact = text.upper().replace(" ", "")
        if compact and len(compact) <= 16:
            return compact
        raise ServiceError("请使用 6 位股票代码") from None


def held_shares(fills: list[dict]) -> Decimal:
    total = Decimal("0")
    for row in fills:
        qty = dec(row["shares"])
        total += qty if row["side"] == "buy" else -qty
    return total


class Service:
    def __init__(self, db: Database):
        self.db = db

    def snapshot(self, as_of: date | None = None) -> dict:
        day = as_of or today_sh()
        with self.db.session() as conn:
            self._split_round_trips(conn)
            self._merge_open_lots(conn)
            bundle = self._bundle(conn, day)
            weekly = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM weekly_reviews ORDER BY week_ending DESC, id DESC LIMIT 12"
                )
            ]
            notes = [dict(row) for row in conn.execute("SELECT * FROM rule_notes ORDER BY id")]
            nav_points = [
                (date.fromisoformat(row["as_of"]), dec(row["nav"]))
                for row in conn.execute("SELECT as_of, nav FROM nav_snapshots WHERE as_of <= ? ORDER BY as_of, id", (day.isoformat(),))
            ]
            capital = self._capital_public(conn)
        return self._public_snapshot(day, bundle, weekly, notes, nav_points, capital)

    def update_account(self, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        day = parse_day(data.get("as_of"))
        nav = money(dec(data.get("nav")))
        cash = money(dec(data.get("cash")))
        regime = data.get("regime_intent") or "neutral"
        if regime not in REGIME_CAPS:
            raise ServiceError("未知市场状态")
        with self.db.session() as conn:
            params = self._active_params(conn)
        budget = dec(data.get("risk_budget_pct", store_decimal(params.risk_budget_default)))
        budget_error = check_risk_budget(budget, params)
        if budget_error:
            raise ServiceError(budget_error)
        if nav < 0:
            raise ServiceError("净值不能为负")
        evidence = (data.get("regime_evidence") or "").strip()
        special_reason = (data.get("special_reason") or "").strip()
        special_exit = (data.get("special_exit") or "").strip()
        if regime == "special_aggressive" and (len(special_reason) < 2 or len(special_exit) < 2):
            raise ServiceError("特殊积极状态必须写明理由和退出条件")
        with self.db.session() as conn:
            current = dict(conn.execute("SELECT * FROM account WHERE id = 1").fetchone())
            peak = dec(current["nav_peak"])
            peak_date = current["peak_date"]
            if nav >= peak:
                peak = nav
                peak_date = day.isoformat()
            drawdown = (nav / peak - 1) if peak > 0 else None
            halt = current["halt_new_until"]
            if drawdown is not None and drawdown <= -params.account_dd_halt:
                proposed = add_trading_days(day, params.halt_days).isoformat()
                if halt is None or day > date.fromisoformat(halt):
                    halt = proposed
            started = current["special_started_on"]
            if regime == "special_aggressive" and (current["regime_intent"] != "special_aggressive" or not started):
                started = day.isoformat()
            conn.execute(
                """
                UPDATE account SET nav=?, cash=?, nav_peak=?, peak_date=?, regime_intent=?,
                  regime_evidence=?, special_reason=?, special_exit=?, special_started_on=?,
                  trend_weakened=?, assumption_failed=?, risk_budget_pct=?, halt_new_until=?
                WHERE id = 1
                """,
                (
                    store_decimal(nav),
                    store_decimal(cash),
                    store_decimal(peak),
                    peak_date,
                    regime,
                    evidence,
                    special_reason,
                    special_exit,
                    started,
                    1 if data.get("trend_weakened") else 0,
                    1 if data.get("assumption_failed") else 0,
                    store_decimal(budget),
                    halt,
                ),
            )
            old_nav = dec(current["nav"])
            old_cash = dec(current["cash"])
            if nav != old_nav or cash != old_cash:
                subject = "修改总资产" if nav != old_nav else "修改现金"
                self._log(
                    conn, actor, "修改", "", "资金盘",
                    f"总资产 {old_nav} 改为 {nav}，现金 {old_cash} 改为 {cash}",
                    subject=subject,
                )
            conn.execute(
                """
                INSERT INTO nav_snapshots (as_of, nav, cash, nav_peak, drawdown, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    day.isoformat(),
                    store_decimal(nav),
                    store_decimal(cash),
                    store_decimal(peak),
                    store_decimal(drawdown) if drawdown is not None else None,
                    now_iso(),
                ),
            )
        return self.snapshot(day)

    def create_instrument(self, data: dict) -> dict:
        code = (data.get("code") or "").strip()
        name = (data.get("name") or "").strip()
        asset = data.get("asset_type") or ""
        industry = (data.get("industry") or "").strip()
        theme = (data.get("theme") or "").strip()
        if not code or not name:
            raise ServiceError("代码和名称都不能空")
        if asset not in ASSET_CAPS:
            raise ServiceError("未知资产类型")
        if not industry and not theme:
            raise ServiceError("必须填写行业或主题")
        high = 1 if is_high_vol(asset, bool(data.get("high_vol"))) else 0
        with self.db.session() as conn:
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO instruments (code, name, asset_type, industry, theme, high_vol, liquidity_note)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (code, name, asset, industry, theme, high, (data.get("liquidity_note") or "").strip()),
                )
            except Exception as exc:
                if "UNIQUE" in str(exc).upper():
                    raise ServiceError("代码已存在") from exc
                raise
            return {"id": cursor.lastrowid}

    def list_watch(self) -> list[dict]:
        with self.db.session() as conn:
            rows = conn.execute("SELECT code, name, market FROM watchlist ORDER BY created_at, code")
            return [dict(row) for row in rows]

    def add_watch(self, data: dict) -> list[dict]:
        code = (data.get("code") or "").strip()
        name = (data.get("name") or "").strip() or code
        market = (data.get("market") or "").strip()
        if not code:
            raise ServiceError("代码不能空")
        with self.db.session() as conn:
            existing = conn.execute("SELECT code FROM watchlist WHERE code = ?", (code,)).fetchone()
            count = conn.execute("SELECT COUNT(*) AS n FROM watchlist").fetchone()["n"]
            if existing is None and count >= 30:
                raise ServiceError("自选最多 30 只")
            conn.execute(
                """
                INSERT INTO watchlist (code, name, market, created_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET name = excluded.name, market = excluded.market
                """,
                (code, name, market, now_iso()),
            )
        return self.list_watch()

    def remove_watch(self, code: str) -> list[dict]:
        with self.db.session() as conn:
            conn.execute("DELETE FROM watchlist WHERE code = ?", (code.strip(),))
        return self.list_watch()

    def preview_plan(self, data: dict) -> dict:
        day = parse_day(data.get("as_of"))
        with self.db.session() as conn:
            problems, info = self._plan_computation(conn, data, day)
        if info.get("instrument") is None:
            return {
                "w_max": None,
                "cap_amount": None,
                "risk_amount": None,
                "executable_now": None,
                "multiplier": None,
                "slices": [],
                "entry_lines": None,
                "tier_preview": [],
                "notes": [],
                "errors": problems,
            }
        return {
            "w_max": info["w_max_amount"],
            "cap_amount": info["cap_amount"],
            "risk_amount": info["risk_amount"],
            "executable_now": info["executable_now"],
            "multiplier": info["multiplier"],
            "slices": info["slices"],
            "entry_lines": info["entry_lines"],
            "tier_preview": info["tier_preview"],
            "notes": info["notes"],
            "errors": problems,
        }

    def create_plan(self, data: dict) -> dict:
        day = parse_day(data.get("as_of"))
        with self.db.session() as conn:
            problems, info = self._plan_computation(conn, data, day)
            if problems:
                raise ServiceError("；".join(problems))
            instrument = info["instrument"]
            prior = info["prior"]
            if prior is not None:
                self._reentry_gate(data, prior, info["market_price"])
            cursor = conn.execute(
                """
                INSERT INTO plans (
                  instrument_id, thesis, catalyst, risks_json, invalidation, horizon,
                  regime_snapshot, w_approved, w_max, entry_days, reference_price,
                  liquidity_ok, industry_ok, fundamental_ok, new_fact, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    instrument["id"],
                    data.get("thesis", "").strip(),
                    data.get("catalyst", "").strip(),
                    json.dumps([item.strip() for item in data.get("risks") or []], ensure_ascii=False),
                    data.get("invalidation", "").strip(),
                    data.get("horizon", "").strip(),
                    info["regime"],
                    store_decimal(info["w_approved"]),
                    store_decimal(info["w_max"]),
                    info["entry_days"],
                    store_decimal(info["reference"]) if info["reference"] is not None else None,
                    1,
                    1 if data.get("industry_ok") else 0,
                    1 if data.get("fundamental_ok") else 0,
                    (data.get("new_fact") or "").strip(),
                    now_iso(),
                ),
            )
            return {"id": cursor.lastrowid}

    def add_fill(self, plan_id: int, data: dict) -> dict:
        day = parse_day(data.get("trade_date"))
        require_trading_day(day)
        side = data.get("side")
        if side not in ("buy", "sell"):
            raise ServiceError("方向只能是买入或卖出")
        price = dec(data.get("price"))
        shares = dec(data.get("shares"))
        if price <= 0 or shares <= 0:
            raise ServiceError("价格和股数必须大于 0")
        amount = money(price * shares)
        vwap = dec(data["vwap"]) if data.get("vwap") not in (None, "") else None
        slippage = dec(data["slippage"]) if data.get("slippage") not in (None, "") else None
        breach = bool(data.get("record_breach"))
        reason = data.get("reason") or ("entry" if side == "buy" else "manual")
        note = (data.get("note") or "").strip()
        breach_reason = (data.get("off_rule_reason") or "").strip()
        session = data.get("session") or "am"
        if session not in ("am", "pm", "close", "intraday"):
            raise ServiceError("时段只能是上午、下午、收盘或盘中")
        if breach and len(breach_reason) < 2:
            raise ServiceError("规则外成交必须写明原因")
        with self.db.session() as conn:
            bundle = self._bundle(conn, day)
            found = self._find(bundle, plan_id)
            plan, instrument, view = found
            if side == "buy":
                self._guard_buy(bundle, plan, instrument, view, day, price, amount, vwap, reason, breach)
            else:
                self._guard_sell(view, plan, shares, reason, breach, bundle["params"])
            cash = dec(bundle["account"]["cash"])
            if side == "buy" and amount > cash + Decimal("0.01") and not breach:
                raise ServiceError("现金不足，禁止融资")
            cash = money(cash - amount if side == "buy" else cash + amount)
            cursor = conn.execute(
                """
                INSERT INTO fills (
                  plan_id, side, trade_date, session, price, shares, amount, vwap, reason,
                  slippage, off_rule, off_rule_reason, note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan_id,
                    side,
                    day.isoformat(),
                    session,
                    store_decimal(price),
                    store_decimal(shares),
                    store_decimal(amount),
                    store_decimal(vwap) if vwap is not None else None,
                    reason,
                    store_decimal(slippage) if slippage is not None else None,
                    1 if breach else 0,
                    breach_reason,
                    note,
                    now_iso(),
                ),
            )
            conn.execute("UPDATE account SET cash = ? WHERE id = 1", (store_decimal(cash),))
            return {"id": cursor.lastrowid}

    def _split_round_trips(self, conn, instrument_id: int | None = None) -> None:
        """清仓后再买入，拆成新的一笔仓位。同一笔里的加减仓仍留在原仓位。"""
        sql = "SELECT * FROM plans"
        params: tuple = ()
        if instrument_id is not None:
            sql += " WHERE instrument_id = ?"
            params = (instrument_id,)
        sql += " ORDER BY id"
        corps_by: dict[int, list[Corp]] = {}
        for row in conn.execute("SELECT * FROM corporate_actions"):
            corps_by.setdefault(row["instrument_id"], []).append(
                Corp(date.fromisoformat(row["action_date"]), dec(row["price_factor"]), dec(row["share_factor"]))
            )
        for plan in [dict(row) for row in conn.execute(sql, params)]:
            fills = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM fills WHERE plan_id = ? ORDER BY trade_date, id",
                    (plan["id"],),
                )
            ]
            if len(fills) < 2:
                continue
            corps = corps_by.get(plan["instrument_id"], [])
            groups: list[list[dict]] = []
            current: list[dict] = []
            held = Decimal("0")
            for row in fills:
                _price_factor, share_factor = _factor(date.fromisoformat(row["trade_date"]), corps)
                qty = dec(row["shares"]) * share_factor
                if row["side"] == "buy" and held <= Decimal("0.0001") and current:
                    groups.append(current)
                    current = []
                current.append(row)
                held = held + qty if row["side"] == "buy" else held - qty
                if held <= Decimal("0.0001"):
                    held = Decimal("0")
            if current:
                groups.append(current)
            if len(groups) < 2:
                continue
            plan_ids = [plan["id"]]
            for group in groups[1:]:
                cursor = conn.execute(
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
                    (plan["id"],),
                )
                new_id = cursor.lastrowid
                plan_ids.append(new_id)
                for fill in group:
                    conn.execute("UPDATE fills SET plan_id = ? WHERE id = ?", (new_id, fill["id"]))
            starts = [group[0]["trade_date"] for group in groups]
            for mark in conn.execute("SELECT id, trade_date FROM marks WHERE plan_id = ?", (plan["id"],)):
                owner = plan_ids[0]
                for index, start in enumerate(starts):
                    if mark["trade_date"] >= start:
                        owner = plan_ids[index]
                if owner != plan["id"]:
                    conn.execute("UPDATE marks SET plan_id = ? WHERE id = ?", (owner, mark["id"]))

    def _held_on_plan(self, conn, plan_id: int) -> Decimal:
        fills = [dict(row) for row in conn.execute("SELECT * FROM fills WHERE plan_id = ? ORDER BY trade_date, id", (plan_id,))]
        held = Decimal("0")
        for row in fills:
            qty = dec(row["shares"])
            held = held + qty if row["side"] == "buy" else held - qty
        return held

    def _merge_open_lots(self, conn, instrument_id: int | None = None) -> None:
        """同一只股票同时还有两笔未清仓时，并回最早的那一笔。清仓后再买的新仓位不并。"""
        sql = "SELECT id, instrument_id FROM plans"
        params: tuple = ()
        if instrument_id is not None:
            sql += " WHERE instrument_id = ?"
            params = (instrument_id,)
        sql += " ORDER BY id"
        grouped: dict[int, list[int]] = {}
        for row in conn.execute(sql, params):
            grouped.setdefault(row["instrument_id"], []).append(row["id"])
        for ids in grouped.values():
            open_ids = [plan_id for plan_id in ids if self._held_on_plan(conn, plan_id) > Decimal("0.0001")]
            if len(open_ids) < 2:
                continue
            keep, *extras = open_ids
            for extra in extras:
                conn.execute("UPDATE fills SET plan_id = ? WHERE plan_id = ?", (keep, extra))
                conn.execute("UPDATE marks SET plan_id = ? WHERE plan_id = ?", (keep, extra))
                conn.execute("DELETE FROM plans WHERE id = ?", (extra,))

    def record_position(self, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        """记仓位：股票类型、成交价格和数量，或只更新现价。不走计划、闸门和冷静期。"""
        code = position_code(data.get("code") or "")
        name = (data.get("name") or "").strip()
        asset = data.get("asset_type") or ""
        action = data.get("action") or "trade"
        if not code:
            raise ServiceError("代码不能空")
        if asset not in ASSET_CAPS:
            raise ServiceError("未知股票类型")
        if action not in ("trade", "price", "type"):
            raise ServiceError("只能记成交、现价或股票类型")
        day = parse_day(data.get("trade_date")) if action != "type" else None
        if day is not None:
            require_trading_day(day)
        price = dec(data.get("price")) if action != "type" else None
        shares = dec(data.get("shares")) if action == "trade" else None
        side = data.get("side") or "buy"
        if action != "type" and (price is None or price <= 0):
            raise ServiceError("价格必须大于 0")
        if action == "trade":
            if side not in ("buy", "sell"):
                raise ServiceError("方向只能是买入或卖出")
            if shares is None or shares <= 0:
                raise ServiceError("数量必须大于 0")
        with self.db.session() as conn:
            instrument = conn.execute("SELECT * FROM instruments WHERE code = ?", (code,)).fetchone()
            instrument = dict(instrument) if instrument else None
            if not name and instrument is not None:
                name = instrument["name"]
            if not name and (instrument is None or action == "trade"):
                if instrument is None:
                    raise ServiceError("行情里没有匹配到这只股票")
            if instrument is None:
                if action != "trade" or side != "buy":
                    raise ServiceError("先记一笔买入")
                cursor = conn.execute(
                    """
                    INSERT INTO instruments (code, name, asset_type, industry, theme, high_vol, liquidity_note)
                    VALUES (?, ?, ?, '', '', ?, '')
                    """,
                    (code, name or code, asset, 1 if is_high_vol(asset, False) else 0),
                )
                instrument = {"id": cursor.lastrowid, "code": code, "name": name or code}
            else:
                conn.execute(
                    "UPDATE instruments SET name = ?, asset_type = ?, high_vol = ? WHERE id = ?",
                    (
                        name or instrument["name"],
                        asset,
                        1 if is_high_vol(asset, bool(instrument["high_vol"])) else 0,
                        instrument["id"],
                    ),
                )
            if action == "type":
                return {"instrument_id": instrument["id"]}
            self._split_round_trips(conn, instrument["id"])
            self._merge_open_lots(conn, instrument["id"])
            bundle = self._bundle(conn, day)
            matched = [
                (plan, view)
                for plan, inst, view in bundle["built"]
                if inst["id"] == instrument["id"]
            ]
            held = [item for item in matched if item[1].shares > 0]
            requested = None
            if data.get("plan_id") not in (None, "", 0, "0"):
                wanted = int(data["plan_id"])
                requested = next((item for item in matched if item[0]["id"] == wanted), None)
                if requested is None:
                    raise ServiceError("找不到这笔仓位")
            if action == "price":
                chosen = requested if requested and requested[1].shares > 0 else (held[-1] if held else None)
            elif action == "trade" and side == "sell":
                if requested is not None and requested[1].shares <= 0:
                    raise ServiceError("这笔已经清仓，不能再卖")
                chosen = requested if requested and requested[1].shares > 0 else (held[-1] if held else None)
            elif data.get("new_lot"):
                chosen = None
            elif requested is not None and requested[1].shares > 0:
                chosen = requested
            else:
                chosen = held[-1] if held else None
            plan = chosen[0] if chosen else None
            view = chosen[1] if chosen else None
            if action == "price" and (view is None or view.shares <= 0):
                raise ServiceError("还没有持仓，不能记现价")
            if action == "trade" and side == "sell":
                if view is None or shares > view.shares + Decimal("0.01"):
                    raise ServiceError("不能卖出超过持仓的数量")
            if plan is None:
                account = bundle["account"]
                amount = money(price * shares)
                choices = bundle["params"].entry_days()
                entry_days = choices[0] if choices else 1
                cursor = conn.execute(
                    """
                    INSERT INTO plans (
                      instrument_id, thesis, catalyst, risks_json, invalidation, horizon,
                      regime_snapshot, w_approved, w_max, entry_days, reference_price,
                      liquidity_ok, industry_ok, fundamental_ok, new_fact, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        instrument["id"],
                        "仓位",
                        "",
                        "[]",
                        "按容受波动和回撤",
                        "",
                        account["regime_intent"] or "neutral",
                        store_decimal(amount),
                        store_decimal(amount),
                        entry_days,
                        store_decimal(price),
                        1,
                        1,
                        1,
                        "",
                        now_iso(),
                    ),
                )
                plan = {"id": cursor.lastrowid}
            shown = name or instrument["name"]
            backfill = bool(data.get("backfill"))
            if action == "trade":
                amount = money(price * shares)
                if not backfill:
                    cash = money(dec(bundle["account"]["cash"]) + (amount if side == "sell" else -amount))
                cursor = conn.execute(
                    """
                    INSERT INTO fills (
                      plan_id, side, trade_date, session, price, shares, amount, vwap, reason,
                      slippage, off_rule, off_rule_reason, note, created_at, backfill
                    ) VALUES (?, ?, ?, 'am', ?, ?, ?, NULL, ?, NULL, 0, '', ?, ?, ?)
                    """,
                    (
                        plan["id"],
                        side,
                        day.isoformat(),
                        store_decimal(price),
                        store_decimal(shares),
                        store_decimal(amount),
                        "entry" if side == "buy" else "manual",
                        "历史补记，不改当前现金" if backfill else "",
                        now_iso(),
                        1 if backfill else 0,
                    ),
                )
                if not backfill:
                    conn.execute("UPDATE account SET cash = ? WHERE id = 1", (store_decimal(cash),))
                verb = "买入" if side == "buy" else "卖出"
                prefix = "历史补记" if backfill else ""
                self._log(conn, actor, "记入", code, shown, f"{prefix}{verb} {shares} 股 @ {price}", cursor.lastrowid, subject=f"{verb}单只股票")
            conn.execute(
                """
                INSERT INTO marks (plan_id, trade_date, price, source, kind, note, created_at)
                VALUES (?, ?, ?, ?, 'close', '', ?)
                """,
                (plan["id"], day.isoformat(), store_decimal(price), "记账", now_iso()),
            )
            return {"plan_id": plan["id"], "instrument_id": instrument["id"]}

    def update_fill(self, fill_id: int, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        day = parse_day(data.get("trade_date"))
        require_trading_day(day)
        side = data.get("side")
        if side not in ("buy", "sell"):
            raise ServiceError("方向只能是买入或卖出")
        price = dec(data.get("price"))
        shares = dec(data.get("shares"))
        if price <= 0 or shares <= 0:
            raise ServiceError("价格和数量必须大于 0")
        amount = money(price * shares)
        with self.db.session() as conn:
            row, instrument, fills = self._fill_context(conn, fill_id)
            proposed = []
            for item in fills:
                if item["id"] == fill_id:
                    item = {**item, "side": side, "shares": shares}
                proposed.append(item)
            if held_shares(proposed) < -Decimal("0.01"):
                raise ServiceError("修改后卖出会超过持仓")
            if not row["backfill"]:
                self._cash_effect(conn, row["side"], dec(row["amount"]), reverse=True)
                self._cash_effect(conn, side, amount)
            conn.execute(
                """
                UPDATE fills
                SET side = ?, trade_date = ?, price = ?, shares = ?, amount = ?, reason = ?
                WHERE id = ?
                """,
                (
                    side,
                    day.isoformat(),
                    store_decimal(price),
                    store_decimal(shares),
                    store_decimal(amount),
                    "entry" if side == "buy" else "manual",
                    fill_id,
                ),
            )
            before = "买入" if row["side"] == "buy" else "卖出"
            after = "买入" if side == "buy" else "卖出"
            self._log(
                conn, actor, "修改", instrument["code"], instrument["name"],
                f"{before} {row['shares']} 股 @ {row['price']} 改为 {after} {shares} 股 @ {price}",
                fill_id,
                subject="修改单只股票",
            )
        return {"ok": True}

    def withdraw_fill(self, fill_id: int, actor: tuple[str, str] = ("", "")) -> dict:
        with self.db.session() as conn:
            row, instrument, fills = self._fill_context(conn, fill_id)
            remaining = [item for item in fills if item["id"] != fill_id]
            if held_shares(remaining) < -Decimal("0.01"):
                raise ServiceError("撤回后卖出会超过持仓")
            if not row["backfill"]:
                self._cash_effect(conn, row["side"], dec(row["amount"]), reverse=True)
            conn.execute("DELETE FROM fills WHERE id = ?", (fill_id,))
            verb = "买入" if row["side"] == "buy" else "卖出"
            self._log(
                conn, actor, "撤回", instrument["code"], instrument["name"],
                f"撤回{verb} {row['shares']} 股 @ {row['price']}",
                None,
                subject=f"{verb}单只股票",
            )
        return {"ok": True}

    def record_history(self, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        """补记录入系统前的成交。当前现金已经包含这些结果，所以不再改现金。"""
        fills = data.get("fills") or []
        if not fills:
            raise ServiceError("先填历史成交")
        ordered = sorted(fills, key=lambda item: (item.get("trade_date") or "", 0 if item.get("side") == "buy" else 1))
        plan_id = None
        for index, fill in enumerate(ordered):
            payload = {
                "code": data.get("code"),
                "name": data.get("name"),
                "asset_type": data.get("asset_type") or "large_cap",
                "action": "trade",
                "side": fill.get("side"),
                "trade_date": fill.get("trade_date"),
                "price": fill.get("price"),
                "shares": fill.get("shares"),
                "backfill": True,
                "new_lot": index == 0,
                "plan_id": plan_id,
            }
            plan_id = self.record_position(payload, actor)["plan_id"]
        return {"plan_id": plan_id}

    def record_history_pnl(self, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        day = parse_day(data.get("occurred_on"))
        amount = money(dec(data.get("amount")))
        if amount <= 0:
            raise ServiceError("金额要大于 0")
        kind = data.get("kind") or "loss"
        if kind not in ("profit", "loss"):
            raise ServiceError("历史盈亏只能是盈利或亏损")
        note = (data.get("note") or "").strip()
        if len(note) > 200:
            raise ServiceError("备注不超过 200 个字")
        delta = amount if kind == "profit" else -amount
        with self.db.session() as conn:
            conn.execute(
                "INSERT INTO history_adjustments (occurred_on, cash_delta, note, created_at) VALUES (?, ?, ?, ?)",
                (day.isoformat(), store_decimal(delta), note, now_iso()),
            )
            label = "历史盈利" if kind == "profit" else "历史亏损"
            self._log(conn, actor, "记入", "", "", f"{label} {amount}，{day.isoformat()}", subject="历史盈亏")
            return self._capital_public(conn)

    def withdraw_history_pnl(self, row_id: int, actor: tuple[str, str] = ("", "")) -> dict:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM history_adjustments WHERE id = ?", (row_id,)).fetchone()
            if row is None:
                raise ServiceError("找不到这笔历史盈亏")
            conn.execute("DELETE FROM history_adjustments WHERE id = ?", (row_id,))
            self._log(conn, actor, "撤回", "", "", f"撤回历史盈亏 {row['cash_delta']}，{row['occurred_on']}", subject="历史盈亏")
            return self._capital_public(conn)

    def set_stock_alert(self, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        code = position_code(data.get("code") or "")
        profit = (data.get("alert_profit") or "").strip()
        loss = (data.get("alert_loss") or "").strip()
        for label, text in (("盈利提示", profit), ("亏损提示", loss)):
            if text == "":
                continue
            value = dec(text)
            if value < 0 or value > Decimal("10"):
                raise ServiceError(f"{label}要在 0 到 1000% 之间")
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM instruments WHERE code = ?", (code,)).fetchone()
            if row is None:
                raise ServiceError("还没有这只股票")
            conn.execute(
                "UPDATE instruments SET alert_profit = ?, alert_loss = ? WHERE id = ?",
                (profit, loss, row["id"]),
            )
            self._log(conn, actor, "修改", code, row["name"], f"盈亏提示 盈利 {profit or '默认'}，亏损 {loss or '默认'}", subject="修改单只股票")
        return {"ok": True}

    def list_activity(self) -> list[dict]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM activity WHERE action != ? ORDER BY id DESC LIMIT 300",
                ("更新现价",),
            )
            return [_public_activity(row) for row in rows]

    def set_nav_report(self, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        """用托管报告净值对齐当前系统净值，得到之后一直沿用的修正系数。"""
        if data.get("clear"):
            with self.db.session() as conn:
                conn.execute(
                    "UPDATE account SET nav_factor = '1', reported_nav = NULL, reported_system_nav = NULL WHERE id = 1"
                )
                self._log(conn, actor, "修改", "", "", "清除净值修正，系数回到 1", subject="修正净值")
            return {"nav_factor": 1, "reported_nav": None, "reported_system_nav": None}
        system = px(dec(data.get("system_nav")))
        typed_factor = dec(data.get("nav_factor"))
        if typed_factor > 0:
            if system <= 0:
                raise ServiceError("系统净值要大于 0")
            factor = typed_factor.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
            reported = px(system * factor)
        else:
            reported = px(dec(data.get("reported_nav")))
            if reported <= 0 or system <= 0:
                raise ServiceError("报告净值和系统净值都要大于 0")
            factor = (reported / system).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
        with self.db.session() as conn:
            conn.execute(
                "UPDATE account SET nav_factor = ?, reported_nav = ?, reported_system_nav = ? WHERE id = 1",
                (store_decimal(factor), store_decimal(reported), store_decimal(system)),
            )
            self._log(
                conn, actor, "修改", "", "",
                f"报告净值 {reported}，当时系统净值 {system}，修正系数 {factor}",
                subject="修正净值",
            )
        return {
            "nav_factor": num(factor, "0.00000001"),
            "reported_nav": num(reported, "0.0001"),
            "reported_system_nav": num(system, "0.0001"),
        }

    def capital_view(self) -> dict:
        with self.db.session() as conn:
            return self._capital_public(conn)

    def record_capital(self, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        kind, contributor, occurred_at, amount, note = self._capital_fields(data)
        with self.db.session() as conn:
            self._move_cash(conn, amount if kind == "in" else -amount)
            conn.execute(
                """
                INSERT INTO capital_flows (kind, contributor, occurred_at, amount, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (kind, contributor, occurred_at, store_decimal(amount), note, now_iso()),
            )
            label = CAPITAL_KINDS[kind]
            self._log(
                conn, actor, "记入", "", contributor,
                f"{label} {amount}，{occurred_at[:16].replace('T', ' ')}",
                subject=label,
            )
            return self._capital_public(conn)

    def update_capital(self, flow_id: int, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        kind, contributor, occurred_at, amount, note = self._capital_fields(data)
        with self.db.session() as conn:
            row = self._capital_row(conn, flow_id)
            old_delta = dec(row["amount"]) if row["kind"] == "in" else -dec(row["amount"])
            new_delta = amount if kind == "in" else -amount
            self._move_cash(conn, new_delta - old_delta)
            conn.execute(
                """
                UPDATE capital_flows
                SET kind = ?, contributor = ?, occurred_at = ?, amount = ?, note = ?
                WHERE id = ?
                """,
                (kind, contributor, occurred_at, store_decimal(amount), note, flow_id),
            )
            label = CAPITAL_KINDS[kind]
            old_label = CAPITAL_KINDS.get(row["kind"], row["kind"])
            self._log(
                conn, actor, "修改", "", contributor,
                f"{old_label} {row['contributor']} {row['amount']} 改为 {label} {contributor} {amount}",
                subject=label,
            )
            return self._capital_public(conn)

    def withdraw_capital(self, flow_id: int, actor: tuple[str, str] = ("", "")) -> dict:
        with self.db.session() as conn:
            row = self._capital_row(conn, flow_id)
            delta = dec(row["amount"]) if row["kind"] == "in" else -dec(row["amount"])
            self._move_cash(conn, -delta)
            conn.execute("DELETE FROM capital_flows WHERE id = ?", (flow_id,))
            label = CAPITAL_KINDS.get(row["kind"], "出资")
            self._log(
                conn, actor, "撤回", "", row["contributor"],
                f"撤回{label} {row['contributor']} {row['amount']}",
                subject=label,
            )
            return self._capital_public(conn)

    def _capital_fields(self, data: dict) -> tuple[str, str, str, Decimal, str]:
        kind = data.get("kind") or "in"
        if kind not in CAPITAL_KINDS:
            raise ServiceError("只能记出资或撤资")
        contributor = (data.get("contributor") or "").strip()
        if not contributor or len(contributor) > 32:
            raise ServiceError("出资人要填写，且不超过 32 个字")
        occurred_at = parse_moment(data.get("occurred_at"))
        amount = money(dec(data.get("amount")))
        if amount <= 0:
            raise ServiceError("金额要大于 0")
        note = (data.get("note") or "").strip()
        if len(note) > 200:
            raise ServiceError("备注不超过 200 个字")
        return kind, contributor, occurred_at, amount, note

    def _capital_row(self, conn, flow_id: int) -> dict:
        row = conn.execute("SELECT * FROM capital_flows WHERE id = ?", (flow_id,)).fetchone()
        if row is None:
            raise ServiceError("找不到这笔出资记录")
        return dict(row)

    def _move_cash(self, conn, delta: Decimal) -> None:
        account = conn.execute("SELECT cash FROM account WHERE id = 1").fetchone()
        cash = money(dec(account["cash"]) + delta)
        if cash < -Decimal("0.01"):
            raise ServiceError("这样改完现金会变成负数")
        conn.execute("UPDATE account SET cash = ? WHERE id = 1", (store_decimal(cash),))

    def _fund_units(self, conn, opening: Decimal) -> Decimal:
        """实收资本。期初现金按 1.0000 计份额，之后的出资和撤资按当时单位净值折算。"""
        flows = [
            dict(row)
            for row in conn.execute("SELECT * FROM capital_flows ORDER BY occurred_at, id")
        ]
        fills = [
            dict(row)
            for row in conn.execute(
                """
                SELECT fills.*, plans.instrument_id AS instrument_id
                FROM fills JOIN plans ON plans.id = fills.plan_id
                """
            )
        ]
        marks = [
            dict(row)
            for row in conn.execute(
                """
                SELECT marks.*, plans.instrument_id AS instrument_id
                FROM marks JOIN plans ON plans.id = marks.plan_id
                """
            )
        ]
        corps: dict[int, list[Corp]] = {}
        for row in conn.execute("SELECT * FROM corporate_actions"):
            corps.setdefault(row["instrument_id"], []).append(
                Corp(date.fromisoformat(row["action_date"]), dec(row["price_factor"]), dec(row["share_factor"]))
            )
        dividends = [
            (row["action_date"] + "T09:00:00", dec(row["cash_amount"]))
            for row in conn.execute("SELECT action_date, cash_amount FROM corporate_actions")
        ]
        history = [
            (row["occurred_on"] + "T15:00:00", dec(row["cash_delta"]))
            for row in conn.execute("SELECT occurred_on, cash_delta FROM history_adjustments")
        ]

        def cash_moves(moment: str) -> Decimal:
            total = Decimal("0")
            for row in fills:
                if row["trade_date"] + "T15:00:00" > moment:
                    continue
                amount = dec(row["amount"])
                total += amount if row["side"] == "sell" else -amount
            for stamp, amount in dividends:
                if stamp <= moment:
                    total += amount
            for stamp, amount in history:
                if stamp <= moment:
                    total += amount
            return total

        def market_value(moment: str) -> Decimal:
            day = date.fromisoformat(moment[:10])
            grouped: dict[int, dict[str, list[Lot]]] = {}
            for row in fills:
                if row["trade_date"] + "T15:00:00" > moment:
                    continue
                bucket = grouped.setdefault(row["instrument_id"], {"buys": [], "sells": []})
                bucket["sells" if row["side"] == "sell" else "buys"].append(self._lot(row))
            prices: dict[int, tuple[str, int, Decimal]] = {}
            for row in marks:
                if row["trade_date"] > day.isoformat():
                    continue
                key = (row["trade_date"], row["id"])
                current = prices.get(row["instrument_id"])
                if current is None or key > (current[0], current[1]):
                    prices[row["instrument_id"]] = (row["trade_date"], row["id"], dec(row["price"]))
            total = Decimal("0")
            for instrument_id, lots in grouped.items():
                actions = [action for action in corps.get(instrument_id, []) if action.action_date.isoformat() + "T09:00:00" <= moment]
                held, cost_amt = carrying_cost(lots["buys"], lots["sells"], actions)
                if held <= Decimal("0.0001"):
                    continue
                marked = prices.get(instrument_id)
                price = marked[2] if marked is not None else cost_amt / held
                total += held * price
            return total

        units = opening if opening > 0 else Decimal("0")
        moved = Decimal("0")
        for row in flows:
            moment = row["occurred_at"]
            assets = opening + moved + cash_moves(moment) + market_value(moment)
            amount = dec(row["amount"])
            if units <= Decimal("0.0001"):
                if row["kind"] == "out":
                    raise ServiceError("还没有实收资本，不能撤资")
                delta = amount
            else:
                if assets <= 0:
                    raise ServiceError("单位净值不是正数，不能按这个时点折算份额")
                delta = money(amount / (assets / units))
                if row["kind"] == "out" and delta > units + Decimal("0.01"):
                    raise ServiceError("撤资折算的份额超过实收资本")
            units = money(units + delta if row["kind"] == "in" else units - delta)
            moved += amount if row["kind"] == "in" else -amount
        return units

    def _capital_public(self, conn) -> dict:
        flows = [dict(row) for row in conn.execute("SELECT * FROM capital_flows ORDER BY occurred_at DESC, id DESC")]
        contributed = Decimal("0")
        withdrawn = Decimal("0")
        people: dict[str, dict] = {}
        public = []
        for row in flows:
            amount = dec(row["amount"])
            bucket = people.setdefault(row["contributor"], {
                "name": row["contributor"],
                "contributed": Decimal("0"),
                "withdrawn": Decimal("0"),
                "last_at": row["occurred_at"],
            })
            if row["occurred_at"] > bucket["last_at"]:
                bucket["last_at"] = row["occurred_at"]
            if row["kind"] == "in":
                contributed += amount
                bucket["contributed"] += amount
            else:
                withdrawn += amount
                bucket["withdrawn"] += amount
            public.append({
                "id": row["id"],
                "kind": row["kind"],
                "kind_label": CAPITAL_KINDS.get(row["kind"], row["kind"]),
                "contributor": row["contributor"],
                "occurred_at": row["occurred_at"],
                "amount": num(amount, "0.01"),
                "note": row["note"],
            })
        cash = dec(conn.execute("SELECT cash FROM account WHERE id = 1").fetchone()["cash"])
        trade = Decimal("0")
        for row in conn.execute("SELECT side, amount FROM fills"):
            amount = dec(row["amount"])
            trade += amount if row["side"] == "sell" else -amount
        trade = money(trade)
        net = money(contributed - withdrawn)
        dividend = money(sum((dec(row["cash_amount"]) for row in conn.execute("SELECT cash_amount FROM corporate_actions")), Decimal("0")))
        history_rows = [dict(row) for row in conn.execute("SELECT * FROM history_adjustments ORDER BY occurred_on DESC, id DESC")]
        history = money(sum((dec(row["cash_delta"]) for row in history_rows), Decimal("0")))
        opening = money(cash - net - trade - dividend - history)
        principal = money(opening + net)
        units = self._fund_units(conn, opening)
        contributors = [
            {
                "name": item["name"],
                "contributed": num(money(item["contributed"]), "0.01"),
                "withdrawn": num(money(item["withdrawn"]), "0.01"),
                "net": num(money(item["contributed"] - item["withdrawn"]), "0.01"),
                "last_at": item["last_at"],
            }
            for item in people.values()
        ]
        contributors.sort(key=lambda item: (-Decimal(str(item["net"])), item["name"]))
        return {
            "cash": num(cash, "0.01"),
            "contributed": num(money(contributed), "0.01"),
            "withdrawn": num(money(withdrawn), "0.01"),
            "net": num(net, "0.01"),
            "trade_cash": num(trade, "0.01"),
            "dividend": num(dividend, "0.01"),
            "history_pnl": num(history, "0.01"),
            "opening": num(opening, "0.01"),
            "principal": num(principal, "0.01"),
            "units": num(units, "0.01"),
            "contributors": contributors,
            "flows": public,
            "history": [
                {
                    "id": row["id"],
                    "occurred_on": row["occurred_on"],
                    "cash_delta": num(dec(row["cash_delta"]), "0.01"),
                    "kind": "profit" if dec(row["cash_delta"]) > 0 else "loss",
                    "kind_label": "历史盈利" if dec(row["cash_delta"]) > 0 else "历史亏损",
                    "amount": num(abs(dec(row["cash_delta"])), "0.01"),
                    "note": row["note"],
                }
                for row in history_rows
            ],
        }

    def _fill_context(self, conn, fill_id: int) -> tuple[dict, dict, list[dict]]:
        row = conn.execute("SELECT * FROM fills WHERE id = ?", (fill_id,)).fetchone()
        if row is None:
            raise ServiceError("找不到这笔成交")
        row = dict(row)
        instrument = conn.execute(
            """
            SELECT instruments.* FROM plans
            JOIN instruments ON instruments.id = plans.instrument_id
            WHERE plans.id = ?
            """,
            (row["plan_id"],),
        ).fetchone()
        if instrument is None:
            raise ServiceError("找不到这笔成交")
        fills = [
            dict(item)
            for item in conn.execute("SELECT * FROM fills WHERE plan_id = ? ORDER BY trade_date, id", (row["plan_id"],))
        ]
        return row, dict(instrument), fills

    def _cash_effect(self, conn, side: str, amount: Decimal, reverse: bool = False) -> None:
        account = conn.execute("SELECT cash FROM account WHERE id = 1").fetchone()
        cash = dec(account["cash"])
        delta = amount if side == "sell" else -amount
        if reverse:
            delta = -delta
        conn.execute("UPDATE account SET cash = ? WHERE id = 1", (store_decimal(money(cash + delta)),))

    def _log(
        self, conn, actor: tuple[str, str], action: str, code: str, name: str, summary: str,
        fill_id: int | None = None, subject: str = "",
    ) -> None:
        conn.execute(
            """
            INSERT INTO activity (at, actor_id, actor_name, action, subject, code, name, summary, fill_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (now_iso(), actor[0] or "", actor[1] or "用户", action, subject, code, name, summary, fill_id),
        )

    def add_mark(self, plan_id: int, data: dict) -> dict:
        day = parse_day(data.get("trade_date"))
        require_trading_day(day)
        price = dec(data.get("price"))
        if price <= 0:
            raise ServiceError("价格必须大于 0")
        kind = data.get("kind") or "close"
        if kind not in ("close", "intraday"):
            raise ServiceError("价格类型只能是收盘或盘中")
        source = (data.get("source") or "").strip()
        if len(source) < 1:
            raise ServiceError("必须注明价格来源和时点")
        with self.db.session() as conn:
            self._plan_row(conn, plan_id)
            cursor = conn.execute(
                """
                INSERT INTO marks (plan_id, trade_date, price, source, kind, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (plan_id, day.isoformat(), store_decimal(price), source, kind, (data.get("note") or "").strip(), now_iso()),
            )
            return {"id": cursor.lastrowid}

    def set_flags(self, plan_id: int, data: dict) -> dict:
        fields = []
        values: list[object] = []
        for key in ("structure_ok", "up_review_ok", "industry_ok", "fundamental_ok"):
            if key in data:
                fields.append(f"{key} = ?")
                values.append(1 if data[key] else 0)
        if not fields:
            raise ServiceError("没有要更新的复核项")
        values.append(plan_id)
        with self.db.session() as conn:
            self._plan_row(conn, plan_id)
            conn.execute(f"UPDATE plans SET {', '.join(fields)} WHERE id = ?", values)
        return {"ok": True}

    def abandon(self, plan_id: int) -> dict:
        with self.db.session() as conn:
            self._plan_row(conn, plan_id)
            conn.execute("UPDATE plans SET abandoned = 1 WHERE id = ?", (plan_id,))
        return {"ok": True}

    def veto(self, plan_id: int, data: dict) -> dict:
        note = (data.get("note") or "").strip()
        if len(note) < 2:
            raise ServiceError("重大否决要写明事实")
        with self.db.session() as conn:
            self._plan_row(conn, plan_id)
            conn.execute(
                "UPDATE plans SET fundamental_veto = 1, veto_note = ? WHERE id = ?",
                (note, plan_id),
            )
        return {"ok": True}

    def approve_reentry(self, plan_id: int, data: dict) -> dict:
        day = parse_day(data.get("as_of"))
        amount = money(dec(data.get("w_approved")))
        if amount <= 0:
            raise ServiceError("重新准入的金额必须大于 0")
        if not data.get("industry_ok") or not data.get("fundamental_ok"):
            raise ServiceError("重新准入需要确认行业没有继续恶化，并且基本面复核通过")
        with self.db.session() as conn:
            bundle = self._bundle(conn, day)
            plan, instrument, view = self._find(bundle, plan_id)
            if plan["fundamental_veto"] or view.p0_cancelled:
                raise ServiceError("P0 取消或重大否决之后，不能在原计划里买回")
            if view.cooling_until is None or cooling_buy_blocked(day, view.cooling_until):
                raise ServiceError("冷静期尚未结束")
            if bundle["assessed"]["halt_active"] or bundle["assessed"]["effective"] == "defensive":
                raise ServiceError("当前闸门不允许重新买入")
            if view.tier >= 1 or (view.breakdown and (view.last_price is None or view.last_price < view.breakdown)):
                raise ServiceError("价格尚未重新站上前次破位位")
            problems = exposure_problems(
                nav=dec(bundle["account"]["nav"]),
                regime=bundle["assessed"]["effective"],
                asset_type=instrument["asset_type"],
                industry=instrument["industry"],
                theme=instrument["theme"],
                high_vol=is_high_vol(instrument["asset_type"], bool(instrument["high_vol"])),
                instrument_id=instrument["id"],
                w_approved=amount,
                held=self._buckets(bundle),
            )
            if problems:
                raise ServiceError("；".join(problems))
            conn.execute(
                "UPDATE plans SET reentry_w = ?, industry_ok = 1, fundamental_ok = 1 WHERE id = ?",
                (store_decimal(amount), plan_id),
            )
        return {"ok": True}

    def set_missed(self, plan_id: int, data: dict) -> dict:
        if data.get("missed_rebound") in (None, ""):
            raise ServiceError("要填写错失收益")
        missed = dec(data.get("missed_rebound"))
        with self.db.session() as conn:
            self._plan_row(conn, plan_id)
            conn.execute(
                "UPDATE plans SET missed_rebound = ? WHERE id = ?",
                (store_decimal(missed), plan_id),
            )
        return {"ok": True}

    def add_corporate_action(self, data: dict) -> dict:
        kind = data.get("kind") or ""
        if kind not in ("dividend", "split", "reverse_split", "rights", "bonus"):
            raise ServiceError("未知公司行为")
        price_factor = dec(data.get("price_factor"))
        share_factor = dec(data.get("share_factor"))
        if price_factor <= 0 or share_factor <= 0:
            raise ServiceError("复权因子必须大于 0")
        day = parse_day(data.get("action_date"))
        with self.db.session() as conn:
            instrument = conn.execute("SELECT id FROM instruments WHERE id = ?", (data.get("instrument_id"),)).fetchone()
            if instrument is None:
                raise ServiceError("找不到标的")
            cursor = conn.execute(
                """
                INSERT INTO corporate_actions (instrument_id, action_date, kind, price_factor, share_factor, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["instrument_id"],
                    day.isoformat(),
                    kind,
                    store_decimal(price_factor),
                    store_decimal(share_factor),
                    (data.get("note") or "").strip(),
                    now_iso(),
                ),
            )
            return {"id": cursor.lastrowid}

    def record_dividend(self, plan_id: int, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        parsed = self._dividend_input(data)
        with self.db.session() as conn:
            plan = self._plan_row(conn, plan_id)
            instrument = self._instrument_of_plan(conn, plan)
            self._guard_dividend_day(conn, instrument["id"], parsed["day"], None)
            booked = self._price_dividend(conn, plan["id"], instrument["id"], parsed, None)
            self._insert_dividend(conn, instrument["id"], parsed, booked)
            self._move_cash(conn, booked["cash"])
            self._log(
                conn, actor, "记入", instrument["code"], instrument["name"],
                self._dividend_summary(parsed, booked),
                subject="分红送转",
            )
            return {"ok": True}

    def update_dividend(self, action_id: int, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        parsed = self._dividend_input(data)
        with self.db.session() as conn:
            row = self._dividend_row(conn, action_id)
            instrument = dict(conn.execute("SELECT * FROM instruments WHERE id = ?", (row["instrument_id"],)).fetchone())
            plan = conn.execute("SELECT id FROM plans WHERE instrument_id = ?", (instrument["id"],)).fetchone()
            if plan is None:
                raise ServiceError("找不到这只股票的仓位")
            self._guard_dividend_day(conn, instrument["id"], parsed["day"], action_id)
            booked = self._price_dividend(conn, plan["id"], instrument["id"], parsed, action_id)
            self._move_cash(conn, booked["cash"] - dec(row["cash_amount"]))
            conn.execute(
                """
                UPDATE corporate_actions
                SET action_date = ?, kind = ?, price_factor = ?, share_factor = ?, note = ?,
                    prev_close = ?, cash_per_share = ?, bonus_per_share = ?, cash_amount = ?, entitled_shares = ?
                WHERE id = ?
                """,
                (*self._dividend_values(parsed, booked), action_id),
            )
            self._log(
                conn, actor, "修改", instrument["code"], instrument["name"],
                f"{row['note'] or row['action_date']} 改为 {self._dividend_summary(parsed, booked)}",
                subject="分红送转",
            )
            return {"ok": True}

    def withdraw_dividend(self, action_id: int, actor: tuple[str, str] = ("", "")) -> dict:
        with self.db.session() as conn:
            row = self._dividend_row(conn, action_id)
            instrument = dict(conn.execute("SELECT * FROM instruments WHERE id = ?", (row["instrument_id"],)).fetchone())
            later = conn.execute(
                "SELECT id FROM corporate_actions WHERE instrument_id = ? AND action_date > ? AND id != ?",
                (instrument["id"], row["action_date"], action_id),
            ).fetchone()
            if later is not None:
                raise ServiceError("先撤回更晚的分红送转")
            self._move_cash(conn, -dec(row["cash_amount"]))
            conn.execute("DELETE FROM corporate_actions WHERE id = ?", (action_id,))
            self._log(
                conn, actor, "撤回", instrument["code"], instrument["name"],
                f"撤回{row['note'] or '分红送转'}，除权日 {row['action_date']}，到账 {row['cash_amount']}",
                subject="分红送转",
            )
            return {"ok": True}

    def _dividend_input(self, data: dict) -> dict:
        day = parse_day(data.get("action_date"))
        require_trading_day(day)
        prev = px(dec(data.get("prev_close")))
        if prev <= 0:
            raise ServiceError("除权前收盘要大于 0")
        cash_ten = dec(data.get("cash_per_ten") or 0)
        bonus_ten = dec(data.get("bonus_per_ten") or 0)
        if cash_ten < 0 or bonus_ten < 0:
            raise ServiceError("派息和送转不能为负")
        cash_per = px(cash_ten / Decimal("10"))
        bonus_per = px(bonus_ten / Decimal("10"))
        if cash_per <= 0 and bonus_per <= 0:
            raise ServiceError("要填写每10股派息或每10股送转")
        if cash_per >= prev:
            raise ServiceError("每股派息不能大于或等于除权前收盘")
        price_factor, share_factor = forward_adjust(prev, cash_per, bonus_per)
        if price_factor <= 0 or share_factor <= 0:
            raise ServiceError("这样调整后价格或股数会变成 0")
        return {
            "day": day,
            "prev": prev,
            "cash_per": cash_per,
            "bonus_per": bonus_per,
            "price_factor": price_factor,
            "share_factor": share_factor,
            "kind": "bonus" if cash_per <= 0 else "dividend",
            "note": self._scheme_text(cash_per, bonus_per),
        }

    def _scheme_text(self, cash_per: Decimal, bonus_per: Decimal) -> str:
        parts = ["10"]
        if cash_per > 0:
            parts.append(f"派{self._plain(cash_per * 10)}")
        if bonus_per > 0:
            parts.append(f"送转{self._plain(bonus_per * 10)}")
        return "".join(parts)

    def _plain(self, value: Decimal) -> str:
        text = format(value, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text

    def _dividend_summary(self, parsed: dict, booked: dict) -> str:
        return (
            f"除权 {parsed['day'].isoformat()}，{parsed['note']}，除权前收盘 {self._plain(parsed['prev'])}，"
            f"登记 {self._plain(booked['shares'])} 股，到账 {booked['cash']}"
        )

    def _guard_dividend_day(self, conn, instrument_id: int, day: date, skip_id: int | None) -> None:
        rows = conn.execute(
            "SELECT id, action_date FROM corporate_actions WHERE instrument_id = ?",
            (instrument_id,),
        ).fetchall()
        for row in rows:
            if skip_id is not None and row["id"] == skip_id:
                continue
            if row["action_date"] == day.isoformat():
                raise ServiceError("这一天已经记过分红送转")
            if row["action_date"] > day.isoformat():
                raise ServiceError("先撤回更晚的分红送转")

    def _price_dividend(self, conn, plan_id: int, instrument_id: int, parsed: dict, skip_id: int | None) -> dict:
        fills = [
            dict(item)
            for item in conn.execute("SELECT * FROM fills WHERE plan_id = ? ORDER BY trade_date, id", (plan_id,))
        ]
        corps = []
        for row in conn.execute("SELECT * FROM corporate_actions WHERE instrument_id = ?", (instrument_id,)):
            if skip_id is not None and row["id"] == skip_id:
                continue
            corps.append(Corp(date.fromisoformat(row["action_date"]), dec(row["price_factor"]), dec(row["share_factor"])))
        buys = [self._lot(row) for row in fills if row["side"] == "buy"]
        sells = [self._lot(row) for row in fills if row["side"] == "sell"]
        shares = entitled_shares(buys, sells, corps, parsed["day"])
        if shares <= Decimal("0.0001"):
            raise ServiceError("除权日之前没有持仓，这笔分红送转没有可调整的成交")
        return {"shares": shares, "cash": money(shares * parsed["cash_per"])}

    def _dividend_values(self, parsed: dict, booked: dict) -> tuple:
        return (
            parsed["day"].isoformat(),
            parsed["kind"],
            store_decimal(parsed["price_factor"]),
            store_decimal(parsed["share_factor"]),
            parsed["note"],
            store_decimal(parsed["prev"]),
            store_decimal(parsed["cash_per"]),
            store_decimal(parsed["bonus_per"]),
            store_decimal(booked["cash"]),
            store_decimal(booked["shares"]),
        )

    def _insert_dividend(self, conn, instrument_id: int, parsed: dict, booked: dict) -> None:
        conn.execute(
            """
            INSERT INTO corporate_actions (
              instrument_id, action_date, kind, price_factor, share_factor, note, created_at,
              prev_close, cash_per_share, bonus_per_share, cash_amount, entitled_shares
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (instrument_id, *self._dividend_values(parsed, booked)[:5], now_iso(), *self._dividend_values(parsed, booked)[5:]),
        )

    def _dividend_row(self, conn, action_id: int) -> dict:
        row = conn.execute("SELECT * FROM corporate_actions WHERE id = ?", (action_id,)).fetchone()
        if row is None:
            raise ServiceError("找不到这笔分红送转")
        return dict(row)

    def _instrument_of_plan(self, conn, plan: dict) -> dict:
        instrument = conn.execute("SELECT * FROM instruments WHERE id = ?", (plan["instrument_id"],)).fetchone()
        if instrument is None:
            raise ServiceError("找不到标的")
        return dict(instrument)

    def add_weekly(self, data: dict) -> dict:
        day = parse_day(data.get("week_ending"))
        decision = (data.get("decision") or "").strip()
        if len(decision) < 2:
            raise ServiceError("周度决策不能空")
        with self.db.session() as conn:
            bundle = self._bundle(conn, day)
            cursor = conn.execute(
                """
                INSERT INTO weekly_reviews (week_ending, regime, exposure_note, correlation_note, decision, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    day.isoformat(),
                    bundle["assessed"]["effective"],
                    (data.get("exposure_note") or "").strip(),
                    (data.get("correlation_note") or "").strip(),
                    decision,
                    now_iso(),
                ),
            )
            return {"id": cursor.lastrowid}

    def add_rule_note(self, data: dict) -> dict:
        note = (data.get("note") or "").strip()
        if len(note) < 2:
            raise ServiceError("纪要不能空")
        with self.db.session() as conn:
            cursor = conn.execute(
                "INSERT INTO rule_notes (version, note, created_at) VALUES (?, ?, ?)",
                (self._active_rule_row(conn)["name"], note, now_iso()),
            )
            return {"id": cursor.lastrowid}

    def handbook(self) -> dict:
        with self.db.session() as conn:
            row = self._active_rule_row(conn)
            params = RuleParams.from_dict(json.loads(row["params_json"]))
        return {
            "version": row["name"],
            "effective_on": row["created_at"][:10],
            "priority": HANDBOOK["priority"],
            "disclaimer": HANDBOOK["disclaimer"],
            "sections": params.sections(),
        }

    def rule_catalog(self) -> dict:
        with self.db.session() as conn:
            rows = [dict(row) for row in conn.execute("SELECT * FROM rule_versions ORDER BY id")]
        versions = [self._version_public(row) for row in rows]
        return {"versions": versions, "active_id": next(item["id"] for item in versions if item["active"])}

    def save_rule_version(self, data: dict) -> dict:
        name = (data.get("name") or "").strip()
        if not name:
            raise ServiceError("请给这一版规则起个名字")
        note = (data.get("note") or "").strip()
        try:
            params = RuleParams.from_dict(data.get("params") or {})
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise ServiceError("规则参数无法读取") from exc
        problems = params.validate()
        if problems:
            raise ServiceError("；".join(problems))
        with self.db.session() as conn:
            conn.execute("UPDATE rule_versions SET active = 0")
            cursor = conn.execute(
                """
                INSERT INTO rule_versions (name, note, params_json, active, created_at)
                VALUES (?, ?, ?, 1, ?)
                """,
                (name, note, json.dumps(params.to_dict(), ensure_ascii=False), now_iso()),
            )
            row = dict(conn.execute("SELECT * FROM rule_versions WHERE id = ?", (cursor.lastrowid,)).fetchone())
        return self._version_public(row)

    def activate_rule_version(self, version_id: int) -> dict:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM rule_versions WHERE id = ?", (version_id,)).fetchone()
            if row is None:
                raise ServiceError("找不到这一版规则")
            row = dict(row)
            RuleParams.from_dict(json.loads(row["params_json"]))
            conn.execute("UPDATE rule_versions SET active = 0")
            conn.execute("UPDATE rule_versions SET active = 1 WHERE id = ?", (version_id,))
            row["active"] = 1
        return self._version_public(row)

    def _version_public(self, row: dict) -> dict:
        params = RuleParams.from_dict(json.loads(row["params_json"]))
        public = self._public_rule(row, params)
        public["sections"] = params.sections()
        return public

    def _public_rule(self, row: dict, params: RuleParams) -> dict:
        return {
            "id": row["id"],
            "name": row["name"],
            "note": row["note"],
            "created_at": row["created_at"],
            "active": bool(row["active"]),
            "params": _json_numbers(params.to_dict()),
            "schedules": [
                {"days": len(weights), "label": params.schedule_label(weights)} for weights in params.schedules
            ],
            "path_loss": float(params.path_loss),
            "risk_budget_default": float(params.risk_budget_default),
            "risk_budget_max": float(params.risk_budget_max),
            "cooling_reduction_days": params.cooling_reduction_days,
            "cooling_exit_days": params.cooling_exit_days,
            "off_rule_limit": float(params.off_rule_limit),
            "p0_cancel": float(params.p0_cancel),
        }

    def _plan_computation(self, conn, data: dict, day: date) -> tuple[list[str], dict]:
        bundle = self._bundle(conn, day)
        params = bundle["params"]
        account = bundle["account"]
        assessed = bundle["assessed"]
        nav = dec(account["nav"])
        regime = assessed["effective"]
        problems: list[str] = []
        instrument = conn.execute("SELECT * FROM instruments WHERE id = ?", (data.get("instrument_id"),)).fetchone()
        if instrument is None:
            return ["找不到标的"], {"instrument": None}
        instrument = dict(instrument)
        w_value = data.get("w_approved")
        w_approved = money(dec(w_value)) if w_value not in (None, "") else Decimal("0")
        entry_days = int(data.get("entry_days") or 0)
        reference = dec(data["reference_price"]) if data.get("reference_price") not in (None, "") else None
        budget = dec(account["risk_budget_pct"])
        w_max = w_max_amount(nav, instrument["asset_type"], budget, regime, params) if nav > 0 else Decimal("0")
        cap_amount = money(nav * params.asset_cap(instrument["asset_type"])) if nav > 0 else Decimal("0")
        risk_amount = money(nav * budget / params.path_loss) if nav > 0 and params.path_loss > 0 else Decimal("0")
        try:
            slices = entry_slices(w_approved, entry_days, params) if w_approved > 0 and params.schedule(entry_days) else []
        except ValueError as exc:
            slices = []
            problems.append(str(exc))
        problems.extend(
            field_problems(
                thesis=data.get("thesis") or "",
                catalyst=data.get("catalyst") or "",
                risks=list(data.get("risks") or []),
                invalidation=data.get("invalidation") or "",
                horizon=data.get("horizon") or "",
                entry_days=entry_days,
                liquidity_ok=bool(data.get("liquidity_ok")),
                params=params,
            )
        )
        if assessed["halt_active"]:
            problems.append("新交易已停止")
        if regime == "defensive":
            problems.append("防守状态原则上禁止新建仓")
        if nav > 0 and w_approved > w_max + Decimal("0.01"):
            problems.append(f"批准仓位超过风险预算允许的 W_max（{w_max}）")
        if regime != "defensive":
            problems.extend(
                exposure_problems(
                    nav=nav,
                    regime=regime,
                    asset_type=instrument["asset_type"],
                    industry=instrument["industry"],
                    theme=instrument["theme"],
                    high_vol=is_high_vol(instrument["asset_type"], bool(instrument["high_vol"])),
                    instrument_id=instrument["id"],
                    w_approved=w_approved,
                    held=self._buckets(bundle),
                    params=params,
                )
            )
        prior = None
        for plan, inst, view in bundle["built"]:
            if inst["id"] != instrument["id"]:
                continue
            if blocks_new_plan(view):
                problems.append("该标的已有未完成计划或仍有持仓")
            if view.cooling_active:
                problems.append("冷静期内禁止买入")
            if view.original_shares > 0 and (prior is None or plan["id"] > prior[0]["id"]):
                prior = (plan, view)
        notes = []
        special = sizing_note(instrument["asset_type"], regime, params)
        if special:
            notes.append(special)
        if regime == "neutral":
            notes.append(f"中性状态只执行计划 W 的 {pct_text(params.neutral_executable)}。")
        lines = None
        tier_preview = []
        fractions = params.tier_fractions
        if reference and reference > 0:
            lines = {key: num(value, "0.0001") for key, value in p0_lines(reference, params).items()}
            levels = tier_prices(reference, reference, None, params)
            for tier, fraction in enumerate(fractions, start=1):
                tier_preview.append(
                    {
                        "tier": tier,
                        "sell_fraction": float(fraction),
                        "price": num(levels[tier], "0.0001"),
                    }
                )
        else:
            for tier, fraction in enumerate(fractions, start=1):
                tier_preview.append({"tier": tier, "sell_fraction": float(fraction), "price": None})
        multiplier = regime_multiplier(regime, params) if regime in REGIME_CAPS else Decimal("0")
        info = {
            "instrument": instrument,
            "regime": regime,
            "w_approved": w_approved,
            "w_max": w_max,
            "entry_days": entry_days,
            "reference": reference,
            "prior": prior[1] if prior else None,
            "market_price": dec(data["market_price"]) if data.get("market_price") not in (None, "") else None,
            "w_max_amount": num(w_max, "0.01"),
            "cap_amount": num(cap_amount, "0.01"),
            "risk_amount": num(risk_amount, "0.01"),
            "executable_now": num(money(w_approved * multiplier), "0.01"),
            "multiplier": num(multiplier, "0.01"),
            "slices": [num(part, "0.01") for part in slices],
            "entry_lines": lines,
            "tier_preview": tier_preview,
            "notes": notes,
        }
        return problems, info

    def _reentry_gate(self, data: dict, prior: PositionView, market_price: Decimal | None) -> None:
        if prior.cooling_kind == "fundamental" and len((data.get("new_fact") or "").strip()) < 8:
            raise ServiceError("基本面证伪之后，必须写下新的可核验事实，仅价格上涨不算")
        if not data.get("industry_ok") or not data.get("fundamental_ok"):
            raise ServiceError("重新准入需要确认行业没有继续恶化，并且基本面复核通过")
        if prior.breakdown is not None and (market_price is None or market_price < prior.breakdown):
            raise ServiceError("价格尚未重新站上前次破位位")

    def _guard_buy(self, bundle, plan, instrument, view: PositionView, day, price, amount, vwap, reason, breach) -> None:
        if breach:
            return
        assessed = bundle["assessed"]
        if assessed["halt_active"]:
            raise ServiceError("新交易已停止")
        if assessed["effective"] == "defensive":
            raise ServiceError("防守状态原则上禁止新建仓")
        if cooling_buy_blocked(day, view.cooling_until):
            raise ServiceError("冷静期内禁止买入")
        params = bundle["params"]
        if chase_blocked(price, vwap, params):
            raise ServiceError(f"价格偏离当日 VWAP 超过 {pct_text(params.chase_multiple - 1)}，不追单")
        for other_plan, other_inst, _other_view in bundle["built"]:
            if other_inst["id"] == instrument["id"]:
                continue
            bought = any(
                row["plan_id"] == other_plan["id"] and row["side"] == "buy" and row["trade_date"] == day.isoformat()
                for row in bundle["fills"]
            )
            if bought and correlated(instrument["industry"], instrument["theme"], other_inst["industry"], other_inst["theme"]):
                raise ServiceError("同一日不能同时扩大多个高度相关标的的仓位")
        if reason == "reentry":
            if plan["fundamental_veto"] or view.p0_cancelled:
                raise ServiceError("P0 取消或重大否决之后，不能在原计划里买回")
            if view.cooling_until is None or cooling_buy_blocked(day, view.cooling_until):
                raise ServiceError("冷静期尚未结束")
            if not plan["industry_ok"] or not plan["fundamental_ok"]:
                raise ServiceError("重新准入需要确认行业没有继续恶化，并且基本面复核通过")
            if view.tier >= 1 or (view.breakdown and (view.last_price is None or view.last_price < view.breakdown)):
                raise ServiceError("价格尚未重新站上前次破位位")
            room = dec(plan["reentry_w"]) - view.reentry_spent
            if amount > room + Decimal("0.05"):
                raise ServiceError("超过重新准入批准的金额")
            return
        if reason != "entry":
            raise ServiceError("买入原因只能是计划建仓或重新准入")
        if view.tier >= 1:
            raise ServiceError("已触发减仓，不能加仓")
        if view.entry_state != "open":
            raise ServiceError(buy_state_message(view.entry_state, params))
        if amount > view.next_buy_amount + Decimal("0.05"):
            raise ServiceError("超过当日计划额度")
        schedule_days = sorted(
            {
                date.fromisoformat(row["trade_date"])
                for row in bundle["fills"]
                if row["plan_id"] == plan["id"] and row["side"] == "buy" and row["reason"] != "reentry"
            }
        )
        if view.p0 is not None and schedule_days and day != schedule_days[0]:
            if price >= view.p0 * params.p0_up:
                raise ServiceError(f"相对 P0 上涨达到 {pct_text(params.p0_up - 1)}，停止剩余建仓")
            if price <= view.p0 * params.p0_cancel:
                raise ServiceError(f"相对 P0 下跌达到 {pct_text(1 - params.p0_cancel)}，取消未完成建仓")
            if price <= view.p0 * params.p0_pause:
                raise ServiceError(f"相对 P0 收盘下跌达到 {pct_text(1 - params.p0_pause)}，暂停剩余建仓")

    def _guard_sell(self, view: PositionView, plan, shares: Decimal, reason: str, breach: bool, params: RuleParams) -> None:
        if shares > view.shares + Decimal("0.01"):
            raise ServiceError("不能卖出超过持仓的股数")
        if breach:
            return
        tolerance = max(params.sell_tolerance_shares, view.original_shares * params.sell_tolerance_pct)
        if reason == "rebalance":
            if view.overweight_shares <= 0:
                raise ServiceError("当前没有超过资产上限，不能按再平衡卖出")
            if shares > view.overweight_shares + tolerance:
                raise ServiceError("再平衡卖出超过超限股数")
            return
        if reason == "veto":
            if not plan["fundamental_veto"]:
                raise ServiceError("请先登记重大否决")
            return
        wanted = {"tier1": 1, "tier2": 2, "tier3": 3}.get(reason)
        if wanted is None:
            raise ServiceError("规则外卖出必须明确记为规则外")
        if view.tier <= 0:
            raise ServiceError("当前回撤没有触发卖出档位")
        if wanted != view.tier:
            raise ServiceError("跳空越过多档时，应按实际触及的最高档一次卖出")
        if shares > view.sell_need + tolerance:
            raise ServiceError("卖出股数超过本档应卖数量")

    def _active_rule_row(self, conn) -> dict:
        row = conn.execute(
            "SELECT * FROM rule_versions WHERE active = 1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            row = conn.execute("SELECT * FROM rule_versions ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            raise ServiceError("还没有规则版本")
        return dict(row)

    def _active_params(self, conn) -> RuleParams:
        row = self._active_rule_row(conn)
        return RuleParams.from_dict(json.loads(row["params_json"]))

    def _bundle(self, conn, day: date) -> dict:
        params = self._active_params(conn)
        rule_row = self._active_rule_row(conn)
        account = dict(conn.execute("SELECT * FROM account WHERE id = 1").fetchone())
        assessed = assess_account(
            intent=account["regime_intent"],
            nav=dec(account["nav"]),
            peak=dec(account["nav_peak"]),
            halt_until=date.fromisoformat(account["halt_new_until"]) if account["halt_new_until"] else None,
            as_of=day,
            trend_weakened=bool(account["trend_weakened"]),
            assumption_failed=bool(account["assumption_failed"]),
            special_started=date.fromisoformat(account["special_started_on"]) if account["special_started_on"] else None,
            params=params,
        )
        instruments = {row["id"]: dict(row) for row in conn.execute("SELECT * FROM instruments")}
        plans = [dict(row) for row in conn.execute("SELECT * FROM plans ORDER BY id")]
        fills = [dict(row) for row in conn.execute("SELECT * FROM fills ORDER BY id")]
        marks = [dict(row) for row in conn.execute("SELECT * FROM marks ORDER BY id")]
        corps = [dict(row) for row in conn.execute("SELECT * FROM corporate_actions ORDER BY id")]
        built = []
        for plan in plans:
            instrument = instruments[plan["instrument_id"]]
            view = build_position(
                buys=[self._lot(row) for row in fills if row["plan_id"] == plan["id"] and row["side"] == "buy"],
                sells=[self._lot(row) for row in fills if row["plan_id"] == plan["id"] and row["side"] == "sell"],
                marks=[
                    Mark(date.fromisoformat(row["trade_date"]), dec(row["price"]), row["kind"], row["id"])
                    for row in marks
                    if row["plan_id"] == plan["id"]
                ],
                corps=[
                    Corp(date.fromisoformat(row["action_date"]), dec(row["price_factor"]), dec(row["share_factor"]))
                    for row in corps
                    if row["instrument_id"] == instrument["id"]
                ],
                as_of=day,
                w_approved=dec(plan["w_approved"]),
                entry_days=int(plan["entry_days"]),
                regime=assessed["effective"],
                nav=dec(account["nav"]),
                asset_cap=params.asset_cap(instrument["asset_type"]),
                abandoned=bool(plan["abandoned"]),
                structure_ok=bool(plan["structure_ok"]),
                up_review_ok=bool(plan["up_review_ok"]),
                fundamental_veto=bool(plan["fundamental_veto"]),
                reference_price=dec(plan["reference_price"]) if plan["reference_price"] else None,
                params=params,
            )
            built.append((plan, instrument, view))
        return {
            "account": account,
            "assessed": assessed,
            "instruments": instruments,
            "fills": fills,
            "marks": marks,
            "corps": corps,
            "built": built,
            "as_of": day,
            "params": params,
            "rule": rule_row,
        }

    def _public_snapshot(self, day: date, bundle: dict, weekly: list[dict], notes: list[dict], nav_points, capital: dict) -> dict:
        account = bundle["account"]
        assessed = bundle["assessed"]
        nav = dec(account["nav"])
        plans_public = []
        action_input = []
        trades: list[ClosedTrade] = []
        slippages: list[Decimal] = []
        off_rule = 0
        fill_count = 0
        gross = Decimal("0")
        for plan, instrument, view in bundle["built"]:
            plan_fills = [row for row in bundle["fills"] if row["plan_id"] == plan["id"] and row["trade_date"] <= day.isoformat()]
            plan_marks = [row for row in bundle["marks"] if row["plan_id"] == plan["id"] and row["trade_date"] <= day.isoformat()]
            fill_count += len(plan_fills)
            off_rule += sum(1 for row in plan_fills if row["off_rule"])
            for row in plan_fills:
                if row["slippage"] not in (None, ""):
                    slippages.append(dec(row["slippage"]))
            gross += view.market_value
            high = is_high_vol(instrument["asset_type"], bool(instrument["high_vol"]))
            meta = {
                "id": plan["id"],
                "code": instrument["code"],
                "name": instrument["name"],
                "industry": instrument["industry"],
                "theme": instrument["theme"],
                "high_vol": high,
                "asset_type": instrument["asset_type"],
                "fundamental_veto": bool(plan["fundamental_veto"]),
            }
            action_input.append((meta, view))
            if view.flat_date is not None and view.realized_pnl is not None:
                trades.append(
                    ClosedTrade(
                        plan_id=plan["id"],
                        code=instrument["code"],
                        name=instrument["name"],
                        pnl=view.realized_pnl,
                        flat_date=view.flat_date,
                        missed=dec(plan["missed_rebound"]) if plan["missed_rebound"] not in (None, "") else None,
                        off_rule_fills=sum(1 for row in plan_fills if row["off_rule"]),
                    )
                )
            plans_public.append(self._public_plan(plan, instrument, view, plan_fills, plan_marks, nav, high, bundle["params"], bundle["corps"]))
        warning_days = [day]
        for _meta, view in action_input:
            if view.cooling_until:
                warning_days.append(view.cooling_until)
        account_public = {
            "nav": num(nav, "0.01"),
            "cash": num(dec(account["cash"]), "0.01"),
            "nav_peak": num(dec(account["nav_peak"]), "0.01"),
            "peak_date": account["peak_date"],
            "drawdown": num(assessed["drawdown"], "0.000001"),
            "regime_intent": account["regime_intent"],
            "regime_intent_label": REGIME_LABELS[account["regime_intent"]],
            "effective_regime": assessed["effective"],
            "effective_regime_label": REGIME_LABELS[assessed["effective"]],
            "regime_cap": num(assessed["cap"], "0.01"),
            "regime_evidence": account["regime_evidence"],
            "special_reason": account["special_reason"],
            "special_exit": account["special_exit"],
            "special_started_on": account["special_started_on"],
            "special_last_day": iso(assessed["special_last"]),
            "trend_weakened": bool(account["trend_weakened"]),
            "assumption_failed": bool(account["assumption_failed"]),
            "risk_budget_pct": num(dec(account["risk_budget_pct"]), "0.000001"),
            "halt_new_until": account["halt_new_until"],
            "halt_active": assessed["halt_active"],
            "regime_reasons": assessed["reasons"],
            "suggested_nav": num(money(dec(account["cash"]) + gross), "0.01"),
            "principal": capital["principal"],
            "units": capital["units"],
            "nav_factor": num(dec(account["nav_factor"]) if account["nav_factor"] not in (None, "") else Decimal("1"), "0.00000001"),
            "reported_nav": num(dec(account["reported_nav"]), "0.0001") if account["reported_nav"] not in (None, "") else None,
            "reported_system_nav": num(dec(account["reported_system_nav"]), "0.0001") if account["reported_system_nav"] not in (None, "") else None,
            "calendar_warning": calendar_warning(warning_days),
            "trading_day": is_trading_day(day),
            "last_trading_day": previous_trading_day(day).isoformat(),
            "closed_days": closed_days(),
        }
        params = bundle["params"]
        report = quarterly_report(
            trades,
            off_rule_fills=off_rule,
            total_fills=fill_count,
            nav_points=nav_points,
            slippages=slippages,
            params=params,
        )
        recent = []
        for plan, instrument, _view in reversed(bundle["built"]):
            for row in reversed([item for item in bundle["fills"] if item["plan_id"] == plan["id"]]):
                if row["trade_date"] <= day.isoformat():
                    recent.append(self._public_fill(row, instrument))
        recent = recent[:30]
        return {
            "as_of": day.isoformat(),
            "version": bundle["rule"]["name"],
            "effective_on": bundle["rule"]["created_at"][:10],
            "priority": " > ".join(HANDBOOK["priority"]),
            "disclaimer": HANDBOOK["disclaimer"],
            "account": account_public,
            "portfolio": self._portfolio(nav, plans_public),
            "actions": build_actions(
                day,
                {
                    "nav": nav,
                    "cash": dec(account["cash"]),
                    "effective": assessed["effective"],
                    "intent": account["regime_intent"],
                    "cap": assessed["cap"],
                    "halt_active": assessed["halt_active"],
                    "halt_until": date.fromisoformat(account["halt_new_until"]) if account["halt_new_until"] else None,
                    "reasons": assessed["reasons"],
                    "drawdown": assessed["drawdown"],
                    "calendar_warning": account_public["calendar_warning"],
                },
                action_input,
                params,
            ),
            "plans": plans_public,
            "instruments": [
                self._public_instrument(row, params) for row in bundle["instruments"].values()
            ],
            "rule": self._public_rule(bundle["rule"], params),
            "recent_fills": recent,
            "weekly": [
                {
                    "id": row["id"],
                    "week_ending": row["week_ending"],
                    "regime": row["regime"],
                    "regime_label": REGIME_LABELS.get(row["regime"], row["regime"]),
                    "exposure_note": row["exposure_note"],
                    "correlation_note": row["correlation_note"],
                    "decision": row["decision"],
                    "created_at": row["created_at"],
                }
                for row in weekly
            ],
            "quarterly": self._public_quarterly(report),
            "rule_notes": notes,
        }

    def _portfolio(self, nav: Decimal, plans: list[dict]) -> dict:
        industry: dict[str, Decimal] = {}
        theme: dict[str, Decimal] = {}
        high = Decimal("0")
        gross = Decimal("0")
        for plan in plans:
            value = dec(plan["view"]["market_value"])
            gross += value
            if value <= 0:
                continue
            if plan["industry"]:
                industry[plan["industry"]] = industry.get(plan["industry"], Decimal("0")) + value
            if plan["theme"]:
                theme[plan["theme"]] = theme.get(plan["theme"], Decimal("0")) + value
            if plan["high_vol"]:
                high += value

        def groups(source: dict[str, Decimal]) -> list[dict]:
            return [
                {
                    "name": name,
                    "value": num(value, "0.01"),
                    "weight": num(value / nav, "0.000001") if nav > 0 else None,
                }
                for name, value in sorted(source.items(), key=lambda item: item[1], reverse=True)
            ]

        return {
            "gross_value": num(gross, "0.01"),
            "gross_weight": num(gross / nav, "0.000001") if nav > 0 else None,
            "industries": groups(industry),
            "themes": groups(theme),
            "high_vol_value": num(high, "0.01"),
            "high_vol_weight": num(high / nav, "0.000001") if nav > 0 else None,
            "industry_cap": 0.35,
            "high_vol_cap": 0.2,
        }

    def _public_action(self, row) -> dict:
        prev = row["prev_close"] if "prev_close" in row.keys() else ""
        return {
            "id": row["id"],
            "action_date": row["action_date"],
            "kind": row["kind"],
            "prev_close": num(dec(prev), "0.0001") if prev else None,
            "cash_per_share": num(dec(row["cash_per_share"] if "cash_per_share" in row.keys() else 0), "0.0001"),
            "bonus_per_share": num(dec(row["bonus_per_share"] if "bonus_per_share" in row.keys() else 0), "0.0001"),
            "price_factor": float(dec(row["price_factor"])),
            "share_factor": float(dec(row["share_factor"])),
            "cash_amount": num(dec(row["cash_amount"] if "cash_amount" in row.keys() else 0), "0.01"),
            "entitled_shares": num(dec(row["entitled_shares"] if "entitled_shares" in row.keys() else 0), "0.0001"),
            "note": row["note"],
        }

    def _alert_ratio(self, text, fallback: Decimal) -> Decimal:
        if text in (None, ""):
            return fallback
        return dec(text)

    def _public_plan(self, plan, instrument, view: PositionView, fills, marks, nav: Decimal, high: bool, params: RuleParams, corps=None) -> dict:
        opened_on = fills[0]["trade_date"] if fills else None
        closed_on = iso(view.flat_date) if view.shares <= 0 else None
        return {
            "id": plan["id"],
            "instrument_id": instrument["id"],
            "code": instrument["code"],
            "name": instrument["name"],
            "asset_type": instrument["asset_type"],
            "asset_label": ASSET_LABELS[instrument["asset_type"]],
            "industry": instrument["industry"],
            "theme": instrument["theme"],
            "high_vol": high,
            "asset_cap": float(params.asset_cap(instrument["asset_type"])),
            "thesis": plan["thesis"],
            "catalyst": plan["catalyst"],
            "risks": json.loads(plan["risks_json"]),
            "invalidation": plan["invalidation"],
            "horizon": plan["horizon"],
            "regime_snapshot": plan["regime_snapshot"],
            "w_approved": num(dec(plan["w_approved"]), "0.01"),
            "w_max": num(dec(plan["w_max"]), "0.01"),
            "entry_days": plan["entry_days"],
            "reference_price": num(dec(plan["reference_price"]), "0.0001") if plan["reference_price"] else None,
            "abandoned": bool(plan["abandoned"]),
            "structure_ok": bool(plan["structure_ok"]),
            "up_review_ok": bool(plan["up_review_ok"]),
            "fundamental_veto": bool(plan["fundamental_veto"]),
            "veto_note": plan["veto_note"],
            "industry_ok": bool(plan["industry_ok"]),
            "fundamental_ok": bool(plan["fundamental_ok"]),
            "reentry_w": num(dec(plan["reentry_w"]), "0.01"),
            "new_fact": plan["new_fact"],
            "missed_rebound": num(dec(plan["missed_rebound"]), "0.01") if plan["missed_rebound"] not in (None, "") else None,
            "created_at": plan["created_at"],
            "opened_on": opened_on,
            "closed_on": closed_on,
            "alert_profit": num(self._alert_ratio(instrument["alert_profit"] if "alert_profit" in instrument.keys() else "", params.pnl_alert_profit), "0.000001"),
            "alert_loss": num(self._alert_ratio(instrument["alert_loss"] if "alert_loss" in instrument.keys() else "", params.pnl_alert_loss), "0.000001"),
            "alert_profit_own": instrument["alert_profit"] if "alert_profit" in instrument.keys() else "",
            "alert_loss_own": instrument["alert_loss"] if "alert_loss" in instrument.keys() else "",
            "weight": num(view.market_value / nav, "0.000001") if nav > 0 else None,
            "view": self._public_view(view, params),
            "fills": [self._public_fill(row, instrument) for row in fills],
            "actions": [self._public_action(row) for row in (corps or []) if row["instrument_id"] == instrument["id"]],
            "marks": [
                {
                    "id": row["id"],
                    "trade_date": row["trade_date"],
                    "price": num(dec(row["price"]), "0.0001"),
                    "source": row["source"],
                    "kind": row["kind"],
                    "note": row["note"],
                }
                for row in marks
            ],
        }

    def _public_view(self, view: PositionView, params: RuleParams) -> dict:
        return {
            "entry_state": view.entry_state,
            "entry_label": ENTRY_LABELS.get(view.entry_state, view.entry_state),
            "next_buy_amount": num(view.next_buy_amount, "0.01"),
            "slices": [num(part, "0.01") for part in view.slices],
            "slice_index": view.slice_index,
            "slice_in_progress": view.slice_in_progress,
            "allowed_total": num(view.allowed_total, "0.01"),
            "filled_amount": num(view.filled_amount, "0.01"),
            "shares": num(view.shares, "0.0001"),
            "original_shares": num(view.original_shares, "0.0001"),
            "sold_shares": num(view.sold_shares, "0.0001"),
            "p0": num(view.p0, "0.0001"),
            "c": num(view.c, "0.0001"),
            "h": num(view.h, "0.0001"),
            "r": num(view.r, "0.0001"),
            "last_price": num(view.last_price, "0.0001"),
            "last_date": iso(view.last_date),
            "last_kind": view.last_kind,
            "close_price": num(view.close_price, "0.0001"),
            "drawdown": num(view.drawdown, "0.000001"),
            "tier": view.tier,
            "tier_prices": {
                "d10": num(view.tier_prices.get(1), "0.0001"),
                "d15": num(view.tier_prices.get(2), "0.0001"),
                "d20": num(view.tier_prices.get(3), "0.0001"),
            },
            "sell_need": num(view.sell_need, "0.0001"),
            "lines": {key: num(value, "0.0001") for key, value in view.lines.items()} if view.lines else None,
            "lines_preview": view.lines_preview,
            "cooling_kind": view.cooling_kind,
            "cooling_start": iso(view.cooling_start),
            "cooling_until": iso(view.cooling_until),
            "cooling_active": view.cooling_active,
            "breakdown": num(view.breakdown, "0.0001"),
            "p0_cancelled": view.p0_cancelled,
            "market_value": num(view.market_value, "0.01"),
            "profit_band": view.profit_band,
            "profit_label": band_label(view.profit_band, params),
            "protection_floor": num(view.protection_floor, "0.0001"),
            "overweight_shares": num(view.overweight_shares, "0.0001"),
            "rebalance_due": iso(view.rebalance_due),
            "rebalance_overdue": view.rebalance_overdue,
            "realized_pnl": num(view.realized_pnl, "0.01"),
            "flat_date": iso(view.flat_date),
            "unrealized_pnl": num(view.unrealized_pnl, "0.01"),
            "reentry_spent": num(view.reentry_spent, "0.01"),
            "await_close": view.await_close,
            "warnings": view.warnings,
        }

    def _public_fill(self, row, instrument) -> dict:
        return {
            "id": row["id"],
            "plan_id": row["plan_id"],
            "code": instrument["code"],
            "name": instrument["name"],
            "side": row["side"],
            "trade_date": row["trade_date"],
            "session": row["session"],
            "price": num(dec(row["price"]), "0.0001"),
            "shares": num(dec(row["shares"]), "0.0001"),
            "amount": num(dec(row["amount"]), "0.01"),
            "vwap": num(dec(row["vwap"]), "0.0001") if row["vwap"] not in (None, "") else None,
            "reason": row["reason"],
            "slippage": num(dec(row["slippage"]), "0.0001") if row["slippage"] not in (None, "") else None,
            "off_rule": bool(row["off_rule"]),
            "off_rule_reason": row["off_rule_reason"],
            "note": row["note"],
            "backfill": bool(row["backfill"]) if "backfill" in row.keys() else False,
        }

    def _public_instrument(self, row, params: RuleParams) -> dict:
        return {
            "id": row["id"],
            "code": row["code"],
            "name": row["name"],
            "asset_type": row["asset_type"],
            "asset_label": ASSET_LABELS[row["asset_type"]],
            "industry": row["industry"],
            "theme": row["theme"],
            "high_vol": is_high_vol(row["asset_type"], bool(row["high_vol"])),
            "asset_cap": float(params.asset_cap(row["asset_type"])),
            "liquidity_note": row["liquidity_note"],
            "alert_profit": row["alert_profit"] if "alert_profit" in row.keys() else "",
            "alert_loss": row["alert_loss"] if "alert_loss" in row.keys() else "",
        }

    def _public_quarterly(self, report: dict) -> dict:
        stats = report["stats"]
        public_stats = None
        if stats is not None:
            public_stats = {
                "win_rate": num(stats["win_rate"], "0.000001"),
                "avg_win": num(stats["avg_win"], "0.01"),
                "avg_loss": num(stats["avg_loss"], "0.01"),
                "payoff": num(stats["payoff"], "0.0001") if stats["payoff"] is not None else None,
                "expectancy": num(stats["expectancy"], "0.01"),
                "max_consecutive_losses": stats["max_consecutive_losses"],
                "max_account_drawdown": num(stats["max_account_drawdown"], "0.000001")
                if stats["max_account_drawdown"] is not None
                else None,
                "missed_rebound": num(stats["missed_rebound"], "0.01") if stats["missed_rebound"] is not None else None,
                "missed_coverage": stats["missed_coverage"],
                "avg_slippage": num(stats["avg_slippage"], "0.0001") if stats["avg_slippage"] is not None else None,
                "off_rule_ratio": num(stats["off_rule_ratio"], "0.000001"),
                "expectancy_positive": stats["expectancy_positive"],
                "off_rule_below_5pct": stats["off_rule_below_5pct"],
            }
        return {
            "evaluation_ready": report["evaluation_ready"],
            "progress": report["progress"],
            "required": report["required"],
            "off_rule_count": report["off_rule_count"],
            "fill_count": report["fill_count"],
            "reminder": report["reminder"],
            "stats": public_stats,
            "closed_trades": [
                {
                    "plan_id": trade["plan_id"],
                    "code": trade["code"],
                    "name": trade["name"],
                    "pnl": num(trade["pnl"], "0.01"),
                    "flat_date": trade["flat_date"].isoformat(),
                    "missed": num(trade["missed"], "0.01") if trade["missed"] is not None else None,
                    "off_rule_fills": trade["off_rule_fills"],
                }
                for trade in report["closed_trades"]
            ],
        }

    def _buckets(self, bundle) -> list[Bucket]:
        buckets = []
        for _plan, instrument, view in bundle["built"]:
            if view.market_value <= 0:
                continue
            buckets.append(
                Bucket(
                    instrument_id=instrument["id"],
                    market_value=view.market_value,
                    industry=instrument["industry"],
                    theme=instrument["theme"],
                    high_vol=is_high_vol(instrument["asset_type"], bool(instrument["high_vol"])),
                    asset_type=instrument["asset_type"],
                )
            )
        return buckets

    def _find(self, bundle, plan_id: int):
        for item in bundle["built"]:
            if item[0]["id"] == plan_id:
                return item
        raise ServiceError("找不到交易计划")

    def _plan_row(self, conn, plan_id: int) -> dict:
        row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
        if row is None:
            raise ServiceError("找不到交易计划")
        return dict(row)

    def _lot(self, row) -> Lot:
        return Lot(
            date.fromisoformat(row["trade_date"]),
            dec(row["price"]),
            dec(row["shares"]),
            dec(row["amount"]),
            row["reason"],
            row["id"],
        )

    def list_weekly_conclusions(self, as_of: date | None = None) -> dict:
        day = as_of or today_sh()
        current = latest_trading_week(day)
        start = date(day.year - 1, 1, 1)
        weeks = {
            item["week_start"]: {**item, "filled": False, "updated_at": None, "preview": "", "image_count": 0}
            for item in trading_weeks_between(start, day)
        }
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT c.week_start, c.first_day, c.last_day, c.body, c.updated_at,
                       (SELECT COUNT(*) FROM weekly_images i WHERE i.conclusion_id = c.id) AS image_count
                FROM weekly_conclusions c
                ORDER BY c.week_start DESC
                """
            ).fetchall()
        for row in rows:
            item = weeks.get(row["week_start"]) or {
                "week_start": row["week_start"],
                "first_day": row["first_day"],
                "last_day": row["last_day"],
            }
            body = (row["body"] or "").strip()
            item.update({
                "filled": bool(body) or int(row["image_count"] or 0) > 0,
                "updated_at": row["updated_at"],
                "preview": body[:80],
                "image_count": int(row["image_count"] or 0),
            })
            weeks[row["week_start"]] = item
        ordered = sorted(weeks.values(), key=lambda item: item["week_start"], reverse=True)
        return {"current": current, "weeks": ordered}

    def get_weekly_conclusion(self, week_start: str) -> dict:
        week = self._week_of(week_start)
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM weekly_conclusions WHERE week_start = ?", (week["week_start"],)).fetchone()
            images = []
            if row is not None:
                images = [
                    {"id": item["id"], "filename": item["filename"], "mime": item["mime"], "size": len(item["data"])}
                    for item in conn.execute(
                        "SELECT id, filename, mime, data FROM weekly_images WHERE conclusion_id = ? ORDER BY id",
                        (row["id"],),
                    )
                ]
        return {
            **week,
            "body": "" if row is None else row["body"],
            "updated_at": None if row is None else row["updated_at"],
            "images": images,
        }

    def save_weekly_conclusion(self, week_start: str, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        week = self._week_of(week_start)
        body = (data.get("body") or "").strip()
        if len(body) > 20000:
            raise ServiceError("周结论最多 20000 字")
        stamp = now_iso()
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM weekly_conclusions WHERE week_start = ?", (week["week_start"],)).fetchone()
            image_count = 0 if row is None else conn.execute(
                "SELECT COUNT(*) AS n FROM weekly_images WHERE conclusion_id = ?", (row["id"],)
            ).fetchone()["n"]
            if not body and image_count == 0:
                if row is not None:
                    conn.execute("DELETE FROM weekly_conclusions WHERE id = ?", (row["id"],))
                    self._log(conn, actor, "撤回", "", "", f"撤回 {week['first_day']} 至 {week['last_day']} 的周结论", subject="周结论")
                return self.get_weekly_conclusion(week["week_start"])
            if row is None:
                conn.execute(
                    """
                    INSERT INTO weekly_conclusions (week_start, first_day, last_day, body, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (week["week_start"], week["first_day"], week["last_day"], body, stamp, stamp),
                )
                self._log(conn, actor, "记入", "", "", f"记下 {week['first_day']} 至 {week['last_day']} 的周结论", subject="周结论")
            else:
                conn.execute(
                    "UPDATE weekly_conclusions SET body = ?, first_day = ?, last_day = ?, updated_at = ? WHERE id = ?",
                    (body, week["first_day"], week["last_day"], stamp, row["id"]),
                )
                self._log(conn, actor, "修改", "", "", f"修改 {week['first_day']} 至 {week['last_day']} 的周结论", subject="周结论")
        return self.get_weekly_conclusion(week["week_start"])

    def add_weekly_image(self, week_start: str, data: dict, actor: tuple[str, str] = ("", "")) -> dict:
        week = self._week_of(week_start)
        raw = _decode_image(data.get("data") or "")
        mime = _image_mime(raw)
        if mime is None:
            raise ServiceError("图片只能是 JPEG、PNG、WEBP 或 GIF")
        if len(raw) > 4 * 1024 * 1024:
            raise ServiceError("单张图片不能超过 4MB")
        filename = _image_name(data.get("filename") or "image")
        stamp = now_iso()
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM weekly_conclusions WHERE week_start = ?", (week["week_start"],)).fetchone()
            if row is None:
                cursor = conn.execute(
                    """
                    INSERT INTO weekly_conclusions (week_start, first_day, last_day, body, created_at, updated_at)
                    VALUES (?, ?, ?, '', ?, ?)
                    """,
                    (week["week_start"], week["first_day"], week["last_day"], stamp, stamp),
                )
                conclusion_id = cursor.lastrowid
                action = "记入"
            else:
                conclusion_id = row["id"]
                action = "修改"
                count = conn.execute(
                    "SELECT COUNT(*) AS n FROM weekly_images WHERE conclusion_id = ?", (conclusion_id,)
                ).fetchone()["n"]
                if count >= 8:
                    raise ServiceError("一周最多 8 张图片")
            conn.execute(
                """
                INSERT INTO weekly_images (conclusion_id, filename, mime, data, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (conclusion_id, filename, mime, raw, stamp),
            )
            conn.execute("UPDATE weekly_conclusions SET updated_at = ? WHERE id = ?", (stamp, conclusion_id))
            self._log(conn, actor, action, "", "", f"{week['first_day']} 至 {week['last_day']} 的周结论加上图片", subject="周结论")
        return self.get_weekly_conclusion(week["week_start"])

    def weekly_image(self, image_id: int) -> tuple[str, bytes]:
        with self.db.session() as conn:
            row = conn.execute("SELECT mime, data FROM weekly_images WHERE id = ?", (image_id,)).fetchone()
        if row is None:
            raise ServiceError("找不到这张图片")
        return row["mime"], bytes(row["data"])

    def delete_weekly_image(self, image_id: int, actor: tuple[str, str] = ("", "")) -> dict:
        with self.db.session() as conn:
            row = conn.execute(
                """
                SELECT i.id, i.conclusion_id, c.week_start, c.first_day, c.last_day, c.body
                FROM weekly_images i JOIN weekly_conclusions c ON c.id = i.conclusion_id
                WHERE i.id = ?
                """,
                (image_id,),
            ).fetchone()
            if row is None:
                raise ServiceError("找不到这张图片")
            conn.execute("DELETE FROM weekly_images WHERE id = ?", (image_id,))
            left = conn.execute(
                "SELECT COUNT(*) AS n FROM weekly_images WHERE conclusion_id = ?", (row["conclusion_id"],)
            ).fetchone()["n"]
            if left == 0 and not (row["body"] or "").strip():
                conn.execute("DELETE FROM weekly_conclusions WHERE id = ?", (row["conclusion_id"],))
                self._log(conn, actor, "撤回", "", "", f"撤回 {row['first_day']} 至 {row['last_day']} 的周结论", subject="周结论")
            else:
                conn.execute(
                    "UPDATE weekly_conclusions SET updated_at = ? WHERE id = ?",
                    (now_iso(), row["conclusion_id"]),
                )
                self._log(conn, actor, "修改", "", "", f"删掉 {row['first_day']} 至 {row['last_day']} 周结论里的一张图", subject="周结论")
            week_start = row["week_start"]
        return self.get_weekly_conclusion(week_start)

    def clear_weekly_conclusion(self, week_start: str, actor: tuple[str, str] = ("", "")) -> dict:
        week = self._week_of(week_start)
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM weekly_conclusions WHERE week_start = ?", (week["week_start"],)).fetchone()
            if row is None:
                return self.get_weekly_conclusion(week["week_start"])
            conn.execute("DELETE FROM weekly_images WHERE conclusion_id = ?", (row["id"],))
            conn.execute("DELETE FROM weekly_conclusions WHERE id = ?", (row["id"],))
            self._log(conn, actor, "撤回", "", "", f"撤回 {week['first_day']} 至 {week['last_day']} 的周结论", subject="周结论")
        return self.get_weekly_conclusion(week["week_start"])

    def _week_of(self, value: str) -> dict:
        day = parse_day(value)
        week = trading_week(day)
        if week is None:
            raise ServiceError("这一周没有交易日")
        return week
