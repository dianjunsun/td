"""本地交易纪律台。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from td_api import backup as backup_mod
from td_api.auth import AuthError, AuthStore
from td_api.books import Books
from td_api.service import Service, ServiceError, parse_day, position_code
from td_core.quotes import QuoteError, build_router

DIST = Path(__file__).resolve().parents[1] / "web" / "dist"


class AccountIn(BaseModel):
    nav: float
    cash: float
    regime_intent: str
    regime_evidence: str = ""
    special_reason: str = ""
    special_exit: str = ""
    trend_weakened: bool = False
    assumption_failed: bool = False
    risk_budget_pct: float = 0.015
    as_of: str | None = None
    owner_id: str = ""


class InstrumentIn(BaseModel):
    code: str
    name: str
    asset_type: str
    industry: str = ""
    theme: str = ""
    high_vol: bool = False
    liquidity_note: str = ""


class PlanIn(BaseModel):
    instrument_id: int
    thesis: str = ""
    catalyst: str = ""
    risks: list[str] = Field(default_factory=list)
    invalidation: str = ""
    horizon: str = ""
    w_approved: float
    entry_days: int
    reference_price: float | None = None
    liquidity_ok: bool = False
    industry_ok: bool = False
    fundamental_ok: bool = False
    new_fact: str = ""
    market_price: float | None = None
    as_of: str | None = None


class FillIn(BaseModel):
    side: str
    trade_date: str
    session: str = "am"
    price: float
    shares: float
    vwap: float | None = None
    reason: str | None = None
    slippage: float | None = None
    note: str = ""
    record_breach: bool = False
    off_rule_reason: str = ""


class MarkIn(BaseModel):
    trade_date: str
    price: float
    source: str
    kind: str = "close"
    note: str = ""


class FlagIn(BaseModel):
    structure_ok: bool | None = None
    up_review_ok: bool | None = None
    industry_ok: bool | None = None
    fundamental_ok: bool | None = None


class BackupRestoreIn(BaseModel):
    key: str


class NoteIn(BaseModel):
    note: str


class RuleIn(BaseModel):
    name: str
    note: str = ""
    params: dict


class ReentryIn(BaseModel):
    w_approved: float
    industry_ok: bool = False
    fundamental_ok: bool = False
    as_of: str | None = None


class MissedIn(BaseModel):
    missed_rebound: float


class CorporateIn(BaseModel):
    instrument_id: int
    action_date: str
    kind: str
    price_factor: float
    share_factor: float
    note: str = ""


class WeeklyIn(BaseModel):
    week_ending: str
    exposure_note: str = ""
    correlation_note: str = ""
    decision: str


class WeeklyConclusionIn(BaseModel):
    body: str = ""
    owner_id: str = ""


class WeeklyImageIn(BaseModel):
    filename: str = "image"
    mime: str = ""
    data: str
    owner_id: str = ""


class AuthIn(BaseModel):
    username: str
    password: str


class PasswordIn(BaseModel):
    old_password: str
    new_password: str


class UsernameIn(BaseModel):
    username: str
    password: str


class UserPatch(BaseModel):
    username: str = ""
    password: str = ""


class PositionIn(BaseModel):
    code: str
    name: str = ""
    asset_type: str
    action: str = "trade"
    side: str = "buy"
    trade_date: str = ""
    price: float | None = None
    shares: float | None = None
    source: str = ""
    owner_id: str = ""
    plan_id: int | None = None


class HistoryFillIn(BaseModel):
    side: str
    trade_date: str
    price: float
    shares: float


class HistoryIn(BaseModel):
    code: str
    name: str = ""
    asset_type: str = "large_cap"
    source: str = ""
    owner_id: str = ""
    fills: list[HistoryFillIn] = Field(default_factory=list)


class HistoryPnlIn(BaseModel):
    occurred_on: str
    kind: str = "loss"
    amount: float
    note: str = ""
    owner_id: str = ""


class StockAlertIn(BaseModel):
    code: str
    alert_profit: str = ""
    alert_loss: str = ""
    owner_id: str = ""


class FillEdit(BaseModel):
    side: str
    trade_date: str
    price: float
    shares: float
    owner_id: str = ""


class DividendIn(BaseModel):
    action_date: str
    prev_close: float
    cash_per_ten: float = 0
    bonus_per_ten: float = 0
    owner_id: str = ""


class WatchIn(BaseModel):
    code: str
    name: str = ""
    market: str = ""


class QuotesIn(BaseModel):
    source: str = ""
    codes: list[str] = Field(default_factory=list)


class NavReportIn(BaseModel):
    reported_nav: float = 0
    system_nav: float = 0
    nav_factor: float = 0
    clear: bool = False
    owner_id: str = ""


class CapitalIn(BaseModel):
    contributor: str
    occurred_at: str
    kind: str = "in"
    amount: float
    note: str = ""
    owner_id: str = ""


def open_book(request: Request, owner_id: str = ""):
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    user = request.app.state.auth.user_for_token(token)
    if user is None:
        raise AuthError("请先登录")
    owner = owner_id or user.id
    if owner != user.id and not user.admin:
        raise AuthError("只能操作自己的记录", 403)
    return user, request.app.state.books.service_for(owner)


def bind_symbol(request: Request, code: str, submitted: str, source: str) -> tuple[str, str]:
    raw = position_code(code)
    if not raw.isdigit():
        name = submitted.strip()
        if not name:
            raise ServiceError("行情里没有匹配到这只股票")
        return raw, name
    live = ""
    if source:
        try:
            live = request.app.state.quotes.quote(raw, source).name or ""
        except QuoteError:
            live = ""
    cache_key = f"td:symbol:{raw}"
    redis = request.app.state.auth.redis
    if live:
        redis.set(cache_key, live)
        return raw, live
    cached = redis.get(cache_key) or ""
    if cached:
        return raw, cached
    if submitted.strip() and not source:
        return raw, submitted.strip()
    return raw, ""


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        import threading

        from td_api.backup import configured_interval, serve_forever

        auth = AuthStore.connect(os.environ.get("TD_REDIS", "redis://127.0.0.1:6379/0"))
        auth.ping()
        app.state.auth = auth
        app.state.books = Books(os.environ.get("TD_DATA_DIR", "data/users"))
        app.state.quotes = build_router()
        app.state.backup = {"enabled": False, "interval": 0, "last_at": None, "last_key": None, "last_error": None}
        stop_backup = threading.Event()
        backup_thread = None
        if configured_interval() > 0:
            backup_thread = threading.Thread(
                target=serve_forever, args=(stop_backup, app.state.backup), name="td-oss-backup", daemon=True,
            )
            backup_thread.start()
        yield
        stop_backup.set()
        if backup_thread is not None:
            backup_thread.join(timeout=2)

    app = FastAPI(title="个人交易纪律台", version="2.0.0", lifespan=lifespan)

    @app.exception_handler(ServiceError)
    async def _service_error(_request: Request, exc: ServiceError):
        return JSONResponse(status_code=400, content={"detail": exc.message})

    @app.exception_handler(AuthError)
    async def _auth_error(_request: Request, exc: AuthError):
        return JSONResponse(status_code=exc.status, content={"detail": exc.message})

    @app.exception_handler(QuoteError)
    async def _quote_error(_request: Request, exc: QuoteError):
        return JSONResponse(status_code=400, content={"detail": exc.message})

    @app.exception_handler(backup_mod.BackupError)
    async def _backup_error(_request: Request, exc: backup_mod.BackupError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    def current_user(request: Request):
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        user = request.app.state.auth.user_for_token(token)
        if user is None:
            raise AuthError("请先登录")
        request.state.token = token
        return user

    def svc(request: Request) -> Service:
        user = current_user(request)
        return request.app.state.books.service_for(user.id)

    @app.get("/api/health")
    def health(request: Request):
        return {
            "ok": True,
            "version": "V2.0",
            "redis": True,
            "quotes": request.app.state.quotes.describe(),
            "backup": getattr(request.app.state, "backup", None),
        }

    @app.post("/api/auth/register")
    def register(request: Request, body: AuthIn):
        user, token = request.app.state.auth.register(body.username, body.password)
        return {"token": token, "user": {"id": user.id, "username": user.username, "admin": user.admin}}

    @app.post("/api/auth/login")
    def login(request: Request, body: AuthIn):
        user, token = request.app.state.auth.login(body.username, body.password)
        return {"token": token, "user": {"id": user.id, "username": user.username, "admin": user.admin}}

    @app.post("/api/auth/logout")
    def logout(request: Request):
        current_user(request)
        request.app.state.auth.logout(request.state.token)
        return {"ok": True}

    @app.get("/api/auth/me")
    def me(request: Request):
        user = current_user(request)
        return {"id": user.id, "username": user.username, "admin": user.admin}

    @app.post("/api/auth/password")
    def change_password(request: Request, body: PasswordIn):
        user = current_user(request)
        request.app.state.auth.change_password(user.id, body.old_password, body.new_password, request.state.token)
        return {"ok": True}

    @app.post("/api/auth/username")
    def change_username(request: Request, body: UsernameIn):
        user = current_user(request)
        auth = request.app.state.auth
        auth.confirm_password(user.id, body.password)
        updated = auth.rename(user.id, body.username)
        return {"id": updated.id, "username": updated.username, "admin": updated.admin}

    @app.get("/api/users")
    def users(request: Request):
        user = current_user(request)
        if not user.admin:
            raise AuthError("只有管理员可以查看所有人", 403)
        return [{"id": item.id, "username": item.username, "admin": item.admin} for item in request.app.state.auth.list_users()]

    @app.patch("/api/users/{user_id}")
    def update_user(request: Request, user_id: str, body: UserPatch):
        actor = current_user(request)
        if not actor.admin:
            raise AuthError("只有管理员可以管理用户", 403)
        username = body.username.strip()
        password = body.password
        if not username and not password:
            raise AuthError("要填写新用户名或新密码", 400)
        auth = request.app.state.auth
        if username:
            auth.rename(user_id, username)
        if password:
            if actor.id == user_id:
                raise AuthError("修改自己的密码要填写当前密码", 400)
            auth.set_password(user_id, password)
        updated = next((item for item in auth.list_users() if item.id == user_id), None)
        if updated is None:
            raise AuthError("找不到这个用户", 404)
        return {"id": updated.id, "username": updated.username, "admin": updated.admin}

    def require_admin(request: Request):
        user = current_user(request)
        if not user.admin:
            raise AuthError("只有管理员可以备份和恢复", 403)
        return user

    def backup_status(request: Request) -> dict:
        status = getattr(request.app.state, "backup", None) or {}
        return {
            "enabled": bool(status.get("enabled")),
            "interval": int(status.get("interval") or 0),
            "last_at": status.get("last_at") or "",
            "last_key": status.get("last_key") or "",
            "last_error": status.get("last_error") or "",
        }

    @app.get("/api/backups")
    def list_backups(request: Request):
        require_admin(request)
        keys = list(reversed(backup_mod.list_from_env()))
        return {**backup_status(request), "keys": keys}

    @app.post("/api/backups")
    def run_backup(request: Request):
        require_admin(request)
        try:
            result = backup_mod.backup_from_env()
        except backup_mod.BackupError as exc:
            request.app.state.backup["last_error"] = str(exc)
            raise
        request.app.state.backup["last_at"] = result["created_at"]
        request.app.state.backup["last_key"] = result["key"]
        request.app.state.backup["last_error"] = ""
        return result

    @app.post("/api/backups/restore")
    def restore_backup(request: Request, body: BackupRestoreIn):
        require_admin(request)
        key = body.key.strip()
        known = backup_mod.list_from_env()
        if key not in known:
            raise backup_mod.BackupError("找不到这份备份")
        result = backup_mod.restore_from_env(key, force=True)
        request.app.state.books.reset()
        return {
            "key": key,
            "created_at": result.get("created_at") or "",
            "files": len(result.get("files") or []),
            "redis_keys": result.get("redis_keys") or 0,
            "saved": len(result.get("saved") or []),
        }

    @app.get("/api/quote-sources")
    def quote_sources(request: Request):
        current_user(request)
        return request.app.state.quotes.describe()

    @app.get("/api/quotes/{code}")
    def quote(request: Request, code: str, source: str = ""):
        current_user(request)
        return request.app.state.quotes.quote(code, source).to_dict()

    @app.get("/api/market/search")
    def market_search(request: Request, q: str = "", source: str = ""):
        current_user(request)
        return [item.to_dict() for item in request.app.state.quotes.search(q, source)]

    @app.get("/api/market/chart")
    def market_chart(request: Request, code: str, source: str = "", period: str = "day"):
        current_user(request)
        return request.app.state.quotes.chart(source, code, period).to_dict()

    @app.get("/api/market/daily")
    def market_daily(request: Request, code: str, source: str = ""):
        current_user(request)
        series = request.app.state.quotes.daily(source, code)
        return {"adjust": series.adjust, "bars": [bar.to_dict() for bar in series.bars]}

    @app.get("/api/market/board")
    def market_board(request: Request, source: str = "", sort: str = "gainers"):
        current_user(request)
        return [item.to_dict() for item in request.app.state.quotes.board(source, sort)]

    @app.post("/api/market/quotes")
    def market_quotes(request: Request, body: QuotesIn):
        current_user(request)
        return [item.to_dict() for item in request.app.state.quotes.quotes(body.source, body.codes[:30])]

    @app.get("/api/watchlist")
    def watchlist(request: Request):
        return svc(request).list_watch()

    @app.post("/api/watchlist")
    def add_watch(request: Request, body: WatchIn):
        return svc(request).add_watch(body.model_dump())

    @app.delete("/api/watchlist/{code}")
    def remove_watch(request: Request, code: str):
        return svc(request).remove_watch(code)

    @app.get("/api/handbook")
    def handbook(request: Request):
        return svc(request).handbook()

    @app.get("/api/rules")
    def rules(request: Request):
        return svc(request).rule_catalog()

    @app.post("/api/rules")
    def save_rules(request: Request, body: RuleIn):
        return svc(request).save_rule_version(body.model_dump())

    @app.post("/api/rules/{version_id}/activate")
    def activate_rules(request: Request, version_id: int):
        return svc(request).activate_rule_version(version_id)

    @app.get("/api/snapshot")
    def snapshot(request: Request, as_of: str | None = None, user_id: str = ""):
        user = current_user(request)
        owner = user_id or user.id
        if owner != user.id and not user.admin:
            raise AuthError("只能查看自己的账本", 403)
        return request.app.state.books.service_for(owner).snapshot(parse_day(as_of) if as_of else None)

    @app.get("/api/symbols/{code}")
    def symbol(request: Request, code: str, source: str = ""):
        current_user(request)
        raw, name = bind_symbol(request, code, "", source)
        return {"code": raw, "name": name}

    @app.get("/api/activity")
    def activity(request: Request):
        user = current_user(request)
        if user.admin:
            rows = []
            for person in request.app.state.auth.list_users():
                for item in request.app.state.books.service_for(person.id).list_activity():
                    item["owner_id"] = person.id
                    item["owner_name"] = person.username
                    rows.append(item)
            rows.sort(key=lambda item: item["at"], reverse=True)
            return {"admin": True, "items": rows[:400]}
        items = request.app.state.books.service_for(user.id).list_activity()
        for item in items:
            item["owner_id"] = user.id
            item["owner_name"] = user.username
        return {"admin": False, "items": items}

    @app.put("/api/account")
    def update_account(request: Request, body: AccountIn):
        user, book = open_book(request, body.owner_id)
        return book.update_account(body.model_dump(), actor=(user.id, user.username))

    @app.post("/api/instruments")
    def create_instrument(request: Request, body: InstrumentIn):
        return svc(request).create_instrument(body.model_dump())

    @app.post("/api/plans/preview")
    def preview_plan(request: Request, body: PlanIn):
        return svc(request).preview_plan(body.model_dump())

    @app.post("/api/positions")
    def record_position(request: Request, body: PositionIn):
        user, service = open_book(request, body.owner_id)
        data = body.model_dump()
        data["code"], data["name"] = bind_symbol(request, body.code, body.name, body.source)
        return service.record_position(data, actor=(user.id, user.username))

    @app.patch("/api/positions/fills/{fill_id}")
    def edit_fill(request: Request, fill_id: int, body: FillEdit):
        user, service = open_book(request, body.owner_id)
        return service.update_fill(fill_id, body.model_dump(), actor=(user.id, user.username))

    @app.post("/api/positions/fills/{fill_id}/withdraw")
    def withdraw_fill(request: Request, fill_id: int, owner_id: str = ""):
        user, service = open_book(request, owner_id)
        return service.withdraw_fill(fill_id, actor=(user.id, user.username))

    @app.post("/api/positions/{plan_id}/actions")
    def record_dividend(request: Request, plan_id: int, body: DividendIn):
        user, service = open_book(request, body.owner_id)
        return service.record_dividend(plan_id, body.model_dump(), actor=(user.id, user.username))

    @app.patch("/api/positions/actions/{action_id}")
    def edit_dividend(request: Request, action_id: int, body: DividendIn):
        user, service = open_book(request, body.owner_id)
        return service.update_dividend(action_id, body.model_dump(), actor=(user.id, user.username))

    @app.post("/api/positions/actions/{action_id}/withdraw")
    def withdraw_dividend(request: Request, action_id: int, owner_id: str = ""):
        user, service = open_book(request, owner_id)
        return service.withdraw_dividend(action_id, actor=(user.id, user.username))

    @app.post("/api/account/nav-report")
    def nav_report(request: Request, body: NavReportIn):
        user, service = open_book(request, body.owner_id)
        return service.set_nav_report(body.model_dump(), actor=(user.id, user.username))

    @app.get("/api/capital")
    def capital(request: Request, owner_id: str = ""):
        _user, service = open_book(request, owner_id)
        return service.capital_view()

    @app.post("/api/capital")
    def record_capital(request: Request, body: CapitalIn):
        user, service = open_book(request, body.owner_id)
        return service.record_capital(body.model_dump(), actor=(user.id, user.username))

    @app.patch("/api/capital/{flow_id}")
    def edit_capital(request: Request, flow_id: int, body: CapitalIn):
        user, service = open_book(request, body.owner_id)
        return service.update_capital(flow_id, body.model_dump(), actor=(user.id, user.username))

    @app.post("/api/capital/{flow_id}/withdraw")
    def withdraw_capital(request: Request, flow_id: int, owner_id: str = ""):
        user, service = open_book(request, owner_id)
        return service.withdraw_capital(flow_id, actor=(user.id, user.username))

    @app.post("/api/capital/history")
    def record_history(request: Request, body: HistoryIn):
        user, service = open_book(request, body.owner_id)
        data = body.model_dump()
        data["code"], data["name"] = bind_symbol(request, body.code, body.name, body.source)
        return service.record_history(data, actor=(user.id, user.username))

    @app.post("/api/capital/history-pnl")
    def record_history_pnl(request: Request, body: HistoryPnlIn):
        user, service = open_book(request, body.owner_id)
        return service.record_history_pnl(body.model_dump(), actor=(user.id, user.username))

    @app.post("/api/capital/history-pnl/{row_id}/withdraw")
    def withdraw_history_pnl(request: Request, row_id: int, owner_id: str = ""):
        user, service = open_book(request, owner_id)
        return service.withdraw_history_pnl(row_id, actor=(user.id, user.username))

    @app.post("/api/positions/alert")
    def set_stock_alert(request: Request, body: StockAlertIn):
        user, service = open_book(request, body.owner_id)
        return service.set_stock_alert(body.model_dump(), actor=(user.id, user.username))

    @app.post("/api/plans")
    def create_plan(request: Request, body: PlanIn):
        return svc(request).create_plan(body.model_dump())

    @app.post("/api/plans/{plan_id}/fills")
    def add_fill(request: Request, plan_id: int, body: FillIn):
        return svc(request).add_fill(plan_id, body.model_dump())

    @app.post("/api/plans/{plan_id}/marks")
    def add_mark(request: Request, plan_id: int, body: MarkIn):
        return svc(request).add_mark(plan_id, body.model_dump())

    @app.post("/api/plans/{plan_id}/flags")
    def set_flags(request: Request, plan_id: int, body: FlagIn):
        payload = body.model_dump(exclude_none=True)
        return svc(request).set_flags(plan_id, payload)

    @app.post("/api/plans/{plan_id}/abandon")
    def abandon(request: Request, plan_id: int):
        return svc(request).abandon(plan_id)

    @app.post("/api/plans/{plan_id}/veto")
    def veto(request: Request, plan_id: int, body: NoteIn):
        return svc(request).veto(plan_id, body.model_dump())

    @app.post("/api/plans/{plan_id}/reentry")
    def reentry(request: Request, plan_id: int, body: ReentryIn):
        return svc(request).approve_reentry(plan_id, body.model_dump())

    @app.post("/api/plans/{plan_id}/missed")
    def missed(request: Request, plan_id: int, body: MissedIn):
        return svc(request).set_missed(plan_id, body.model_dump())

    @app.post("/api/corporate-actions")
    def corporate(request: Request, body: CorporateIn):
        return svc(request).add_corporate_action(body.model_dump())

    @app.post("/api/reviews/weekly")
    def weekly(request: Request, body: WeeklyIn):
        return svc(request).add_weekly(body.model_dump())

    @app.get("/api/weekly")
    def weekly_list(request: Request, as_of: str | None = None, owner_id: str = ""):
        _user, service = open_book(request, owner_id)
        return service.list_weekly_conclusions(parse_day(as_of) if as_of else None)

    @app.get("/api/weekly/images/{image_id}")
    def weekly_image_get(request: Request, image_id: int, owner_id: str = ""):
        _user, service = open_book(request, owner_id)
        mime, data = service.weekly_image(image_id)
        return Response(content=data, media_type=mime, headers={"Cache-Control": "no-cache"})

    @app.delete("/api/weekly/images/{image_id}")
    def weekly_image_delete(request: Request, image_id: int, owner_id: str = ""):
        user, service = open_book(request, owner_id)
        return service.delete_weekly_image(image_id, actor=(user.id, user.username))

    @app.get("/api/weekly/{week_start}")
    def weekly_one(request: Request, week_start: str, owner_id: str = ""):
        _user, service = open_book(request, owner_id)
        return service.get_weekly_conclusion(week_start)

    @app.put("/api/weekly/{week_start}")
    def weekly_save(request: Request, week_start: str, body: WeeklyConclusionIn):
        user, service = open_book(request, body.owner_id)
        return service.save_weekly_conclusion(week_start, body.model_dump(), actor=(user.id, user.username))

    @app.post("/api/weekly/{week_start}/images")
    def weekly_image_add(request: Request, week_start: str, body: WeeklyImageIn):
        user, service = open_book(request, body.owner_id)
        return service.add_weekly_image(week_start, body.model_dump(), actor=(user.id, user.username))

    @app.delete("/api/weekly/{week_start}")
    def weekly_clear(request: Request, week_start: str, owner_id: str = ""):
        user, service = open_book(request, owner_id)
        return service.clear_weekly_conclusion(week_start, actor=(user.id, user.username))

    @app.post("/api/rule-notes")
    def rule_note(request: Request, body: NoteIn):
        return svc(request).add_rule_note(body.model_dump())

    @app.get("/")
    def index():
        page = DIST / "index.html"
        if page.exists():
            return FileResponse(page, headers={"Cache-Control": "no-cache"})
        return HTMLResponse("<p>前端还没构建。在 web 目录执行 npm install 和 npm run build。</p>")

    assets = DIST / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    return app


app = create_app()


def main() -> None:
    import uvicorn

    print("交易纪律台 http://127.0.0.1:8765")
    uvicorn.run(app, host="127.0.0.1", port=8765)


if __name__ == "__main__":
    main()
