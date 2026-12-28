import { Fragment, useEffect, useState, type ReactNode } from "react";
import type { Gate } from "../App";
import { api } from "../api";
import { ASSETS, localISO, money, pct, px, shares, unit } from "../format";
import type { CorpAction, Fill, Listing, Plan, RuleParams, Snapshot } from "../types";

const REFRESH = [3000, 5000, 15000, 30000, 60000, 0] as const;
const NAME_CACHE = "td-symbol-names";
const HISTORY_SHOW = "td-show-history";
const HISTORY_PERIOD = "td-history-period";
const HISTORY_FROM = "td-history-from";
const HISTORY_TO = "td-history-to";
const PERIODS = ["all", "30", "90", "year", "custom"] as const;
type HistoryPeriod = typeof PERIODS[number];

type Live = {
  price: number | null;
  value: number | null;
  pnl: number | null;
  histPnl: number | null;
  swing: number | null;
  dayPct: number | null;
  drawdown: number | null;
};

type Person = { id: string; username: string; admin: boolean };
type BookSnap = { person: Person; snap: Snapshot };
const ALL = "*";

export function PositionsPage({ gate }: { gate: Gate }) {
  const [owner, setOwner] = useState("");
  const [people, setPeople] = useState<Person[]>([]);
  const [foreign, setForeign] = useState<Snapshot | null>(null);
  const [foreigns, setForeigns] = useState<BookSnap[]>([]);
  const combined = owner === ALL;
  const snap = combined || !owner ? (combined ? null : gate.snap) : foreign;
  const plans = [...(snap?.plans || [])].filter(hasTrades).sort((a, b) => Number(b.view.shares > 0) - Number(a.view.shares > 0));
  const [selected, setSelected] = useState<number | "new" | `c:${string}` | null>(gate.draft ? "new" : "new");
  const [live, setLive] = useState<Record<string, number>>({});
  const [dayPct, setDayPct] = useState<Record<string, number | null>>({});
  const [refreshedAt, setRefreshedAt] = useState("");
  const [pulling, setPulling] = useState(false);
  const [refreshMs, setRefreshMs] = useState(storedRefresh);
  const [draftCode, setDraftCode] = useState("");
  const [showHistory, setShowHistory] = useState(storedShowHistory);
  const [historyPeriod, setHistoryPeriod] = useState<HistoryPeriod>(storedHistoryPeriod);
  const [historyFrom, setHistoryFrom] = useState(() => localStorage.getItem(HISTORY_FROM) || "");
  const [historyTo, setHistoryTo] = useState(() => localStorage.getItem(HISTORY_TO) || "");
  const plan = typeof selected === "number" ? plans.find((item) => item.id === selected) || null : null;

  useEffect(() => {
    if (gate.draft) setSelected("new");
  }, [gate.draft]);

  useEffect(() => {
    if (!gate.admin) return;
    api<Person[]>("/api/users").then(setPeople).catch((error) => gate.report(error));
  }, [gate.admin]);

  useEffect(() => {
    if (!owner) {
      setForeign(null);
      setForeigns([]);
      return;
    }
    let stopped = false;
    if (owner === ALL) {
      if (!people.length) return;
      Promise.all(people.map(async (person) => {
        const data = await api<Snapshot>(`/api/snapshot?as_of=${gate.asOf}&user_id=${encodeURIComponent(person.id)}`);
        return { person, snap: data };
      }))
        .then((rows) => { if (!stopped) setForeigns(rows); })
        .catch((error) => { if (!stopped) gate.report(error); });
    } else {
      setForeigns([]);
      api<Snapshot>(`/api/snapshot?as_of=${gate.asOf}&user_id=${encodeURIComponent(owner)}`)
        .then((data) => { if (!stopped) setForeign(data); })
        .catch((error) => { if (!stopped) gate.report(error); });
    }
    return () => { stopped = true; };
  }, [owner, people, gate.asOf, gate.snap]);

  const quotePlans = combined ? foreigns.flatMap((item) => item.snap.plans.filter(hasTrades)) : plans;
  const draftQuote = /^\d{6}$/.test(positionCode(draftCode)) ? positionCode(draftCode) : "";
  const heldCodes = [...new Set([
    ...quotePlans.filter((item) => /^\d{6}$/.test(item.code)).map((item) => item.code),
    draftQuote,
  ].filter(Boolean))].join(",");
  async function fetchQuotes() {
    const codes = heldCodes ? heldCodes.split(",").filter(Boolean) : [];
    if (!codes.length || !gate.quoteSource) throw new Error("没有可以按行情更新的股票");
    const quotes = await api<Listing[]>("/api/market/quotes", {
      method: "POST",
      body: JSON.stringify({ source: gate.quoteSource, codes }),
    });
    const next: Record<string, number> = {};
    const moves: Record<string, number | null> = {};
    quotes.forEach((item) => {
      if (item.price != null) next[item.code] = item.price;
      moves[item.code] = dayMove(item);
    });
    setLive(next);
    setDayPct(moves);
    setRefreshedAt(new Date().toLocaleTimeString("zh-CN", { hour12: false }));
  }
  useEffect(() => {
    const codes = heldCodes ? heldCodes.split(",").filter(Boolean) : [];
    if (!codes.length || !gate.quoteSource) return;
    let stopped = false;
    async function pull() {
      if (document.hidden || stopped) return;
      try {
        await fetchQuotes();
      } catch {
        /* 行情暂时没有时保留上一轮价格 */
      }
    }
    pull();
    if (!refreshMs) return () => { stopped = true; };
    const timer = window.setInterval(pull, refreshMs);
    const onVisible = () => { if (!document.hidden) pull(); };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      stopped = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [heldCodes, gate.quoteSource, refreshMs]);

  async function reload(day?: string) {
    if (!owner) {
      await gate.reload(day);
      return;
    }
    if (owner === ALL) {
      const rows = await Promise.all(people.map(async (person) => {
        const data = await api<Snapshot>(`/api/snapshot?as_of=${day || gate.asOf}&user_id=${encodeURIComponent(person.id)}`);
        return { person, snap: data };
      }));
      setForeigns(rows);
      return;
    }
    const data = await api<Snapshot>(`/api/snapshot?as_of=${day || gate.asOf}&user_id=${encodeURIComponent(owner)}`);
    setForeign(data);
  }

  function chooseRefresh(next: number) {
    localStorage.setItem("td-refresh-ms", String(next));
    setRefreshMs(next);
  }

  function chooseShowHistory(next: boolean) {
    localStorage.setItem(HISTORY_SHOW, next ? "1" : "0");
    setShowHistory(next);
  }

  function chooseHistoryPeriod(next: HistoryPeriod) {
    localStorage.setItem(HISTORY_PERIOD, next);
    setHistoryPeriod(next);
  }

  function chooseHistoryFrom(next: string) {
    localStorage.setItem(HISTORY_FROM, next);
    setHistoryFrom(next);
  }

  function chooseHistoryTo(next: string) {
    localStorage.setItem(HISTORY_TO, next);
    setHistoryTo(next);
  }

  const [reporting, setReporting] = useState(false);
  async function saveReport(reported: number, systemNav: number, clear = false, navFactor = 0) {
    setReporting(true);
    try {
      await api("/api/account/nav-report", {
        method: "POST",
        body: JSON.stringify({ reported_nav: reported, system_nav: systemNav, nav_factor: navFactor, clear, owner_id: owner }),
      });
      await reload();
      gate.report("");
    } catch (error) {
      gate.report(error);
    } finally {
      setReporting(false);
    }
  }

  async function updateNow() {
    setPulling(true);
    try {
      await fetchQuotes();
      gate.report("");
    } catch (error) {
      gate.report(error);
    } finally {
      setPulling(false);
    }
  }

  const sourceLabel = gate.quoteSources.find((item) => item.id === gate.quoteSource)?.label || "";
  const params = (combined ? gate.snap : snap)?.rule.params ?? gate.snap.rule.params;
  const open = plans.filter((item) => item.view.shares > 0);
  const closed = plans.filter((item) => item.view.shares <= 0);
  const period = historyWindow(historyPeriod, gate.asOf, historyFrom, historyTo);
  const showClosed = (item: Plan) => showHistory && inHistoryWindow(item, period);
  const listedPlans = plans.filter((item) => item.view.shares > 0 || showClosed(item));
  useEffect(() => {
    if (typeof selected !== "number") return;
    const current = plans.find((item) => item.id === selected);
    if (current && current.view.shares <= 0 && !showClosed(current)) setSelected("new");
  }, [selected, plans, showHistory, historyPeriod, historyFrom, historyTo, gate.asOf]);
  const merged = combined ? mergeBooks(foreigns, live, dayPct) : null;
  const bookPlans = combined ? foreigns.flatMap((item) => item.snap.plans.filter(hasTrades)) : plans;
  const rows = merged
    ? merged.rows.map((row) => ({ ...row, live: { ...row.live, histPnl: combinedHistoryPnl(row.plan.code, foreigns, live) } }))
    : open.map((item) => ({ plan: item, live: withHistory(item, plans, live, params.anchor_multiple, dayPct) }));
  const allClosedRows: Row[] = combined
    ? foreigns.flatMap((entry) => entry.snap.plans.filter((item) => hasTrades(item) && item.view.shares <= 0).map((item) => ({
      plan: item,
      live: withHistory(item, entry.snap.plans, live, entry.snap.rule.params.anchor_multiple, dayPct),
      owner: entry.person.username,
      ownerId: entry.person.id,
    })))
    : closed.map((item) => ({ plan: item, live: withHistory(item, plans, live, params.anchor_multiple, dayPct) }));
  const moveDay = latestTradingDay(gate.snap.account.closed_days);
  const closedRows = allClosedRows.filter((row) => showClosed(row.plan));
  const historyPnl = combined
    ? sumKnown([...new Set(bookPlans.map((item) => item.code))].map((code) => combinedHistoryPnl(code, foreigns, live)))
    : bookHistoryPnl(plans, live, params.anchor_multiple);
  const alerts = pnlAlerts(rows);
  const combinedCode = typeof selected === "string" && selected.startsWith("c:") ? selected.slice(2) : "";
  const combinedRow = merged?.rows.find((row) => row.plan.code === combinedCode) || null;
  const account = merged
    ? { ...gate.snap.account, cash: merged.cash, principal: merged.principal, units: merged.units, nav_factor: blendedFactor(foreigns, live, params.anchor_multiple), reported_nav: null, reported_system_nav: null, regime_cap: merged.regimeCap ?? 0 }
    : snap?.account ?? null;
  const bookFactor = account?.nav_factor && account.nav_factor > 0 ? account.nav_factor : 1;
  const activeCode = combinedRow?.plan.code || plan?.code || positionCode(draftCode);
  const showForm = !combined && !combinedRow && !(owner && !foreign && typeof selected === "number");

  return (
    <div className="positions">
      {alerts.length ? (
        <div className="action danger" role="alert">
          <strong>盈亏提示</strong>
          {alerts.map((text) => <div key={text}>{text}</div>)}
        </div>
      ) : null}
      <Cockpit
        rows={rows}
        parts={merged?.parts}
        account={account}
        params={params}
        refreshMs={refreshMs}
        refreshedAt={refreshedAt}
        source={sourceLabel}
        pulling={pulling}
        combined={combined}
        regimeNote={merged && merged.regimeCap == null ? "各账本上限不同" : undefined}
        bookCount={foreigns.length}
        admin={gate.admin}
        emptyHint={combined && !foreigns.length ? "正在汇总各账本…" : undefined}
        closed={closedRows}
        periodHint={period.start || period.end ? `当前显示 ${period.start || "最早"} 至 ${period.end || "现在"}。` : ""}
        moveDay={moveDay}
        realized={allClosedRows.reduce((sum, item) => sum + (item.plan.view.realized_pnl || 0), 0) + rows.reduce((sum, item) => sum + (item.plan.view.realized_pnl || 0), 0)}
        historyPnl={historyPnl}
        activeCode={activeCode}
        onRefresh={chooseRefresh}
        onUpdate={updateNow}
        onOpenCash={combined ? undefined : () => gate.go("cash")}
        onReport={combined ? undefined : (reported, systemNav, navFactor) => saveReport(reported, systemNav, false, navFactor || 0)}
        onClear={combined ? undefined : () => saveReport(0, 0, true)}
        reporting={reporting}
        onOpen={(id) => {
          const row = rows.find((item) => item.plan.id === id);
          if (combined && row) setSelected(`c:${row.plan.code}`);
          else setSelected(id);
        }}
        onOpenClosed={(row) => {
          if (combined && row.ownerId) {
            setOwner(row.ownerId);
            setSelected(row.plan.id);
            return;
          }
          setSelected(row.plan.id);
        }}
      />
      <div className={`book${showForm || combinedRow || (owner && !foreign && typeof selected === "number") ? "" : " solo"}`}>
      <section className="card picks">
        {gate.admin ? (
          <label>账本
            <select value={owner} onChange={(event) => { const next = event.target.value; setOwner(next); setSelected(next === ALL ? null : "new"); }}>
              <option value="">我的</option>
              <option value={ALL}>全部</option>
              {people.filter((item) => item.username).map((item) => (
                <option key={item.id} value={item.id}>{item.username}</option>
              ))}
            </select>
          </label>
        ) : null}
        <div className="filters">
          <label>历史持仓
            <select value={showHistory ? "1" : "0"} onChange={(event) => chooseShowHistory(event.target.value === "1")}>
              <option value="1">显示</option>
              <option value="0">不显示</option>
            </select>
          </label>
          <label>显示周期
            <select value={historyPeriod} disabled={!showHistory} onChange={(event) => chooseHistoryPeriod(event.target.value as HistoryPeriod)}>
              <option value="all">全部</option>
              <option value="30">近30天</option>
              <option value="90">近90天</option>
              <option value="year">今年</option>
              <option value="custom">自定义</option>
            </select>
          </label>
          {showHistory && historyPeriod === "custom" ? (
            <>
              <label>从<input type="date" value={historyFrom} onChange={(event) => chooseHistoryFrom(event.target.value)} /></label>
              <label>到<input type="date" value={historyTo} onChange={(event) => chooseHistoryTo(event.target.value)} /></label>
            </>
          ) : null}
        </div>
        <p className="hint">历史持仓是已经清仓的仓位。显示周期按建仓到清仓是否落在这段时间。当前还拿着的股票一直显示。资金盘里的历史盈亏仍按全部买卖计算。</p>
        <div className="pick-list">
        {combined ? null : <button className={`pick ${selected === "new" || selected == null ? "active" : ""}`} onClick={() => setSelected("new")}>记新仓位</button>}
        {merged ? <>
          {merged.rows.map((row) => {
          const item = row.plan;
          const stats = row.live;
          const key = `c:${item.code}` as const;
          return (
            <button key={key} className={`pick ${selected === key ? "active" : ""}`} onClick={() => setSelected(key)}>
              <span className="pick-head">
                <strong>{item.code}</strong>
                <span>{item.name}</span>
              </span>
              <span className="pick-facts">
                <span><span>谁持有</span><b>{row.holders?.map((holder) => holder.username).join("、")}</b></span>
                <span><span>股数</span><b>{shares(item.view.shares)}</b></span>
                <span><span>成本</span><b>{px(item.view.c)}</b></span>
                <span><span>现价</span><b>{px(stats.price)}</b></span>
                <span><span>最近交易日涨幅</span><b className={tone(stats.dayPct)}>{pct(stats.dayPct)}</b></span>
                <span><span>市值</span><b>{money(stats.value)}</b></span>
                <span><span>修正后市值</span><b>{money(adjustedValue(row, bookFactor))}</b></span>
                <span><span>涨跌幅</span><b className={tone(stats.swing)}>{pct(stats.swing)}</b></span>
                <span><span>持仓盈亏</span><b className={tone(stats.pnl)}>{money(stats.pnl)}</b></span>
                <span><span>历史盈亏</span><b className={tone(stats.histPnl)}>{money(stats.histPnl)}</b></span>
              </span>
            </button>
          );
        })}
          {closedRows.map((row) => (
            <button key={`${row.ownerId}-${row.plan.id}`} className="pick" onClick={() => { if (row.ownerId) { setOwner(row.ownerId); setSelected(row.plan.id); } }}>
              <span className="pick-head">
                <strong>{row.plan.code}</strong>
                <span>{row.plan.name}</span>
              </span>
              <span className="hint">{lotLabel(row.plan)}{row.owner ? ` · ${row.owner}` : ""}</span>
              <span className="pick-facts">
                <span><span>建仓</span><b>{openedOn(row.plan) || "—"}</b></span>
                <span><span>清仓</span><b>{closedOn(row.plan) || "—"}</b></span>
                <span><span>账本</span><b>{row.owner || "—"}</b></span>
                <span><span>最近交易日涨幅</span><b className={tone(row.live.dayPct)}>{pct(row.live.dayPct)}</b></span>
                <span><span>持仓盈亏</span><b>{money(0)}</b></span>
                <span><span>历史盈亏</span><b className={tone(row.live.histPnl)}>{money(row.live.histPnl)}</b></span>
              </span>
            </button>
          ))}
        </> : listedPlans.map((item) => {
          const stats = withHistory(item, plans, live, params.anchor_multiple, dayPct);
          return (
            <button key={item.id} className={`pick ${plan?.id === item.id ? "active" : ""}`} onClick={() => setSelected(item.id)}>
              <span className="pick-head">
                <strong>{item.code}</strong>
                <span>{item.name}</span>
              </span>
              <span className="hint">{lotLabel(item)}</span>
              <span className="pick-facts">
                <span><span>建仓</span><b>{openedOn(item) || "—"}</b></span>
                {item.view.shares <= 0 ? <span><span>清仓</span><b>{closedOn(item) || "—"}</b></span> : null}
                <span><span>股数</span><b>{shares(item.view.shares)}</b></span>
                <span><span>成本</span><b>{px(item.view.c)}</b></span>
                <span><span>现价</span><b>{px(stats.price)}</b></span>
                <span><span>最近交易日涨幅</span><b className={tone(stats.dayPct)}>{pct(stats.dayPct)}</b></span>
                <span><span>市值</span><b>{money(stats.value)}</b></span>
                <span><span>修正后市值</span><b>{money(scaled(stats.value, bookFactor))}</b></span>
                <span><span>涨跌幅</span><b className={tone(stats.swing)}>{pct(stats.swing)}</b></span>
                <span><span>持仓盈亏</span><b className={tone(item.view.shares > 0 ? stats.pnl : 0)}>{money(item.view.shares > 0 ? stats.pnl : 0)}</b></span>
                <span><span>历史盈亏</span><b className={tone(stats.histPnl)}>{money(stats.histPnl)}</b></span>
              </span>
            </button>
          );
        })}
        </div>
      </section>
      {combinedRow ? (
        <Holders row={combinedRow} onOpen={(ownerId, planId) => { setOwner(ownerId); setSelected(planId); }} />
      ) : owner && !foreign && typeof selected === "number" ? (
        <section className="card"><p className="hint">正在打开这个账本…</p></section>
      ) : showForm ? (
        <PositionForm
          key={`${owner}-${plan?.id ?? "new"}-${gate.draft?.code || ""}`}
          gate={gate}
          plan={selected === "new" || selected == null ? null : plan}
          owner={owner}
          reload={reload}
          quotePrice={plan ? live[plan.code] : undefined}
          refreshMs={refreshMs}
          refreshedAt={refreshedAt}
          source={sourceLabel}
          onRefresh={chooseRefresh}
          rows={rows}
          plans={plans}
          cash={account?.cash ?? 0}
          units={account?.units ?? account?.principal ?? 0}
          factor={account?.nav_factor && account.nav_factor > 0 ? account.nav_factor : 1}
          quotes={live}
          dayPct={dayPct}
          moveDay={moveDay}
          anchorMultiple={params.anchor_multiple}
          onDraftCode={setDraftCode}
        />
      ) : null}
      </div>
    </div>
  );
}

type Holder = {
  username: string;
  ownerId: string;
  planId: number;
  plan: Plan;
  live: Live;
  factor: number;
};
type Row = { plan: Plan; live: Live; holders?: Holder[]; owner?: string; ownerId?: string };
type SortKey = "value" | "adjValue" | "pnl" | "histPnl" | "swing" | "dayPct" | "shares" | "cost" | "price" | "costWeight" | "assetWeight";

function Cockpit({ rows, parts, account, params, refreshMs, refreshedAt, source, pulling, combined, regimeNote, bookCount, admin, emptyHint, closed, periodHint, moveDay, realized, historyPnl, activeCode, onRefresh, onUpdate, onOpenCash, onReport, onClear, reporting, onOpen, onOpenClosed }: {
  rows: Row[];
  parts?: Row[];
  closed?: Row[];
  periodHint?: string;
  moveDay?: string;
  realized?: number;
  historyPnl?: number | null;
  account: Snapshot["account"] | null;
  params: RuleParams;
  refreshMs: number;
  refreshedAt: string;
  source: string;
  pulling: boolean;
  combined?: boolean;
  regimeNote?: string;
  bookCount?: number;
  admin?: boolean;
  emptyHint?: string;
  activeCode?: string;
  onRefresh: (next: number) => void;
  onUpdate: () => void;
  onOpenCash?: () => void;
  onReport?: (reported: number, systemNav: number, navFactor?: number) => Promise<void>;
  onClear?: () => Promise<void>;
  reporting?: boolean;
  onOpen: (id: number) => void;
  onOpenClosed: (row: Row) => void;
}) {
  const [sortKey, setSortKey] = useState<SortKey>("value");
  const [sortDir, setSortDir] = useState<"desc" | "asc">("desc");
  const value = rows.reduce((sum, item) => sum + (item.live.value || 0), 0);
  const pnl = rows.reduce((sum, item) => sum + (item.live.pnl || 0), 0);
  const cost = costOf(rows);
  const pnlPct = rate(pnl, cost);
  const cash = account?.cash ?? 0;
  const units = account?.units ?? account?.principal ?? 0;
  const factor = account?.nav_factor && account.nav_factor > 0 ? account.nav_factor : 1;
  const assets = cash + value;
  const assetsShown = scaled(assets, factor) ?? assets;
  const navNow = unitNav(assets, units);
  const navShown = shownNav(assets, units, factor);
  const [reportText, setReportText] = useState("");
  const [factorText, setFactorText] = useState("");
  const [adjustMode, setAdjustMode] = useState<"report" | "factor">("report");
  const base = assets > 0 ? assets : 0;
  const baseLabel = "占总资产";
  const sorted = [...rows].sort((a, b) => compareRow(a, b, sortKey, sortDir, base, base, factor));
  const grouped = parts ?? rows;
  const types = groupRows(grouped, (plan) => plan.asset_type, (plan) => plan.asset_label, (plan) => params.asset_caps[plan.asset_type] ?? plan.asset_cap);
  const industries = groupRows(grouped, (plan) => plan.industry, (plan) => plan.industry, () => params.industry_cap);
  const themes = groupRows(grouped, (plan) => plan.theme, (plan) => plan.theme, () => params.industry_cap);
  const high = grouped.filter((item) => item.plan.high_vol);
  function toggle(key: SortKey) {
    if (sortKey === key) setSortDir((dir) => dir === "desc" ? "asc" : "desc");
    else {
      setSortKey(key);
      setSortDir("desc");
    }
  }

  return (
    <section className="card">
      <div className="top">
        <h2>总仓位</h2>
        <div className="refresh-bar">
          <RefreshControl refreshMs={refreshMs} onRefresh={onRefresh} />
          <button className="btn secondary" type="button" disabled={pulling} onClick={onUpdate}>{pulling ? "更新中…" : "立即更新"}</button>
        </div>
      </div>
      <h3>资金盘</h3>
      <p className="hint">
        {combined
          ? (bookCount
            ? `这是 ${bookCount} 个账本的现金和持仓加在一起。同一只股票按股数加总，成本按持股加权。修正后总资产按各账本自己的系数折算后再相加。分类上限用的是你自己的规则。`
            : "正在汇总各账本…")
          : admin
            ? "系统总资产是现金加持仓市值。修正后总资产等于系统总资产乘修正系数，修正后净值等于修正后总资产除以实收资本。个股修正后市值用同一个系数。左上角选「全部」，看所有人加在一起。"
            : "系统总资产是现金加持仓市值。修正后总资产等于系统总资产乘修正系数，修正后净值等于修正后总资产除以实收资本。个股修正后市值用同一个系数。期初现金按 1.0000 折成份额，之后出资和撤资按当时单位净值折算。"}
      </p>
      <div className="summary">
        <div><div className="hint">总资产</div><div className="stat">{money(assets)}</div><div className="hint">现金 + 持仓市值</div></div>
        <div><div className="hint">修正后总资产</div><div className="stat">{money(assetsShown)}</div><div className="hint">总资产 × 修正系数</div></div>
        <div><div className="hint">系统单位净值</div><div className="stat">{unit(navNow)}</div><div className="hint">{units > 0 ? `总资产 / 实收资本 ${money(units)}` : "行情和现金算出"}</div></div>
        <div><div className="hint">修正后净值</div><div className="stat">{unit(navShown)}</div><div className="hint">{units > 0 ? "修正后总资产 / 实收资本" : "还没有实收资本"}</div></div>
        <div><div className="hint">修正系数</div><div className="stat">{coef(factor)}</div><div className="hint">{account?.reported_nav != null ? `对齐时系统 ${unit(account.reported_system_nav)}，报告 ${unit(account.reported_nav)}` : combined ? "各账本按资产加权" : "还没按托管报告修正"}</div></div>
        <div>
          <div className="hint">现金</div>
          <div className="stat">{money(cash)}</div>
          {onOpenCash ? <button className="btn secondary" type="button" onClick={onOpenCash}>管理现金</button> : <div className="hint">各账本相加</div>}
        </div>
        <div><div className="hint">持仓市值</div><div className="stat">{money(value)}</div><div className="hint">{rows.length} 只</div></div>
        <div><div className="hint">仓位</div><div className="stat">{pct(base > 0 ? value / base : null)}</div><div className="hint">{regimeNote || `上限 ${pct(account?.regime_cap)}`}</div></div>
        <div><div className="hint">持仓盈亏</div><div className={`stat ${tone(pnl)}`}>{money(pnl)}</div><div className="hint">当前持仓相对成本</div></div>
        <div><div className="hint">历史盈亏</div><div className={`stat ${tone(historyPnl ?? null)}`}>{money(historyPnl ?? null)}</div><div className="hint">各股票全部买卖，含已清仓</div></div>
        <div><div className="hint">已实现盈亏</div><div className={`stat ${tone(realized || 0)}`}>{money(realized || 0)}</div><div className="hint">含已清仓和部分卖出</div></div>
        <div><div className="hint">盈亏比例</div><div className={`stat ${tone(pnlPct)}`}>{pct(pnlPct)}</div><div className="hint">相对持仓成本 {money(cost)}</div></div>
      </div>
      {onReport ? (
        <form className="nav-adjust" onSubmit={(event) => {
          event.preventDefault();
          if (navNow == null) return;
          if (adjustMode === "factor") {
            const nextFactor = Number(factorText);
            if (!(nextFactor > 0)) return;
            onReport(0, navNow, nextFactor).then(() => { setReportText(""); setFactorText(""); });
            return;
          }
          const reported = Number(reportText);
          if (!(reported > 0)) return;
          onReport(reported, navNow).then(() => { setReportText(""); setFactorText(""); });
        }}>
          <label>报告净值
            <input aria-label="报告净值" value={reportText} inputMode="decimal" placeholder="例如 0.78" onChange={(event) => {
              const text = event.target.value;
              setAdjustMode("report");
              setReportText(text);
              const next = Number(text);
              setFactorText(navNow != null && next > 0 ? trimFactor(next / navNow) : "");
            }} />
          </label>
          <label>修正系数
            <input aria-label="修正系数" value={factorText} inputMode="decimal" placeholder={coef(factor)} onChange={(event) => {
              const text = event.target.value;
              setAdjustMode("factor");
              setFactorText(text);
              const next = Number(text);
              setReportText(navNow != null && next > 0 ? trimFactor(navNow * next) : "");
            }} />
          </label>
          <button className="btn" type="submit" disabled={reporting || navNow == null || !((adjustMode === "factor" ? Number(factorText) : Number(reportText)) > 0)}>按这个修正</button>
          {onClear && factor !== 1 ? <button className="btn secondary" type="button" disabled={reporting} onClick={() => onClear?.().then(() => { setReportText(""); setFactorText(""); })}>清除修正</button> : null}
          <p className="hint">报告净值和修正系数填一个，另一个跟着变。系数 = 报告净值 / 此刻的系统单位净值。直接改系数时，报告净值按系统净值乘上这个系数。之后每天先重算系统总资产和系统净值，再乘系数，得到修正后总资产和修正后净值。个股修正后市值用同一个系数，账上现金不改。</p>
        </form>
      ) : factor !== 1 ? <p className="hint">全部账本的修正系数按各账本资产加权。要改某一本，先切到那本账。</p> : null}
      <Fold title="分类仓位">
        <GroupTable title="股票类型" rows={types} base={base} baseLabel={baseLabel} />
        <GroupTable title="行业" rows={industries} base={base} baseLabel={baseLabel} />
        <GroupTable title="主题" rows={themes} base={base} baseLabel={baseLabel} />
        {high.length ? (
          <p className="hint">
            高波动合计 {money(high.reduce((sum, item) => sum + (item.live.value || 0), 0))}
            ，{baseLabel} {pct(base > 0 ? high.reduce((sum, item) => sum + (item.live.value || 0), 0) / base : null)}
            ，上限 {pct(params.high_vol_group_cap)}。
          </p>
        ) : null}
        <p className="hint">{refreshText(refreshMs, source, refreshedAt)}{combined ? "点进某一只，看各人分别持有多少。" : "点进某一只看成交。"}最近交易日涨幅按 {moveDay || "最近交易日"}，交易日里跟当天，休市后跟刚结束的交易日。涨跌幅是现价相对买入成本。成本占比和占总资产按系统总资产。修正后市值是这只市值乘修正系数。单位成本按剩余股数移动加权：卖出只结转当时的单位成本，不把卖出金额从成本里扣掉；清仓后再买入按新成交重算。</p>
        <div className="table-wrap">
          <table className="board">
            <thead>
              <tr>
                <th>股票</th>
                <SortHead label="股数" k="shares" sortKey={sortKey} sortDir={sortDir} onSort={toggle} />
                <SortHead label="成本" k="cost" sortKey={sortKey} sortDir={sortDir} onSort={toggle} />
                <SortHead label="现价" k="price" sortKey={sortKey} sortDir={sortDir} onSort={toggle} />
                <SortHead label="最近交易日涨幅" k="dayPct" sortKey={sortKey} sortDir={sortDir} onSort={toggle} />
                <SortHead label="涨跌幅" k="swing" sortKey={sortKey} sortDir={sortDir} onSort={toggle} />
                <SortHead label="持仓盈亏" k="pnl" sortKey={sortKey} sortDir={sortDir} onSort={toggle} />
                <SortHead label="历史盈亏" k="histPnl" sortKey={sortKey} sortDir={sortDir} onSort={toggle} />
                <SortHead label="持有市值" k="value" sortKey={sortKey} sortDir={sortDir} onSort={toggle} />
                <SortHead label="修正后市值" k="adjValue" sortKey={sortKey} sortDir={sortDir} onSort={toggle} />
                <SortHead label="成本占比" k="costWeight" sortKey={sortKey} sortDir={sortDir} onSort={toggle} />
                <SortHead label="占总资产" k="assetWeight" sortKey={sortKey} sortDir={sortDir} onSort={toggle} />
              </tr>
            </thead>
            <tbody>
              {sorted.map(({ plan, live: stats, holders }) => (
                <tr key={plan.id} className={`${activeCode && plan.code === activeCode ? "active" : ""}${alerted(plan, stats) ? " alerted" : ""}`} onClick={() => onOpen(plan.id)}>
                  <td>{plan.name}<div className="hint">{lotLabel(plan)} · {plan.asset_label}{holders?.length ? ` · ${holders.map((holder) => holder.username).join("、")}` : ""}</div></td>
                  <td className="num">{shares(plan.view.shares)}</td>
                  <td className="num">{px(plan.view.c)}</td>
                  <td className="num">{px(stats.price)}</td>
                  <td className={`num ${tone(stats.dayPct)}`}>{pct(stats.dayPct)}</td>
                  <td className={`num ${tone(stats.swing)}`}>{pct(stats.swing)}</td>
                  <td className={`num ${tone(stats.pnl)}`}>{money(stats.pnl)}</td>
                  <td className={`num ${tone(stats.histPnl)}`}>{money(stats.histPnl)}</td>
                  <td className="num">{money(stats.value)}</td>
                  <td className="num">{money(adjustedValue({ plan, live: stats, holders }, factor))}</td>
                  <td className="num">{pct(costWeight(plan, base))}</td>
                  <td className="num">{pct(base > 0 && stats.value != null ? stats.value / base : null)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {rows.length === 0 ? <p className="hint">{emptyHint || "还没有持仓。"}</p> : null}
      </Fold>
      {closed && closed.length ? (
        <div className="table-wrap">
          <h3>已清仓</h3>
          <p className="hint">已经卖掉的仓位。建仓和清仓按这笔自己的成交日期。{periodHint || ""}</p>
          <table className="board">
            <thead>
              <tr>
                <th>仓位</th>
                {combined ? <th>账本</th> : null}
                <th>建仓</th>
                <th>清仓</th>
                <th className="num">最近交易日涨幅</th>
                <th className="num">持仓盈亏</th>
                <th className="num">历史盈亏</th>
              </tr>
            </thead>
            <tbody>
              {closed.map((row) => (
                <tr key={`${row.ownerId || ""}-${row.plan.id}`} onClick={() => onOpenClosed(row)}>
                  <td>{row.plan.name}<div className="hint">{lotLabel(row.plan)}</div></td>
                  {combined ? <td>{row.owner || "—"}</td> : null}
                  <td>{openedOn(row.plan) || "—"}</td>
                  <td>{closedOn(row.plan) || "—"}</td>
                  <td className={`num ${tone(row.live.dayPct)}`}>{pct(row.live.dayPct)}</td>
                  <td className="num">{money(0)}</td>
                  <td className={`num ${tone(row.live.histPnl)}`}>{money(row.live.histPnl)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      {rows.some((row) => row.live.price != null && row.plan.view.shares > 0) ? (
        <Fold title="模拟" open={false}>
          <PriceSim rows={rows} cash={cash} units={units} factor={factor} anchor={params.anchor_multiple} />
        </Fold>
      ) : null}
    </section>
  );
}

type Shock = { mode: "abs" | "pct" | "px"; text: string };

function parsedShock(text: string) {
  const raw = text.trim().replace(/%$/, "");
  if (raw === "" || raw === "-" || raw === "." || raw === "-.") return null;
  const value = Number(raw);
  return Number.isFinite(value) ? value : null;
}

function shockInput(value: number) {
  return String(Math.round(value * 10000) / 10000);
}

function readShock(price: number | null, shock: Shock | undefined): { delta: number; next: number } | { error: string } | null {
  if (!shock || shock.text.trim() === "") return null;
  if (price == null || price <= 0) return { error: "没有现价" };
  const amount = parsedShock(shock.text);
  if (amount == null) return /^-?\d*\.?\d*%?$/.test(shock.text.trim()) ? null : { error: "请填数字" };
  const next = shock.mode === "px" ? amount : price + (shock.mode === "abs" ? amount : price * amount / 100);
  if (next <= 0) return { error: "模拟价不能小于或等于 0" };
  return { delta: next - price, next };
}

function shownAbs(price: number | null, shock: Shock | undefined) {
  if (!shock) return "";
  if (shock.mode === "abs") return shock.text;
  const hit = readShock(price, shock);
  if (!hit || "error" in hit) return "";
  return shockInput(hit.delta);
}

function shownPct(price: number | null, shock: Shock | undefined) {
  if (!shock) return "";
  if (shock.mode === "pct") return shock.text;
  const hit = readShock(price, shock);
  if (!hit || "error" in hit || price == null || price <= 0) return "";
  return shockInput(hit.delta / price * 100);
}

function shownPx(price: number | null, shock: Shock | undefined) {
  if (!shock) return "";
  if (shock.mode === "px") return shock.text;
  const hit = readShock(price, shock);
  if (!hit || "error" in hit) return "";
  return shockInput(hit.next);
}

type LotSim = { side: "buy" | "sell"; mode: "qty" | "weight" | "price"; qty: string; price: string; weight: string };

const EMPTY_LOT: LotSim = { side: "buy", mode: "qty", qty: "", price: "", weight: "" };

function readQty(text: string) {
  const raw = text.trim();
  if (raw === "" || raw === ".") return null;
  const value = Number(raw);
  return Number.isFinite(value) ? value : "bad";
}

function buyBase(row: Row) {
  const holders = (row.holders || []).filter((holder) => holder.plan.view.c != null && holder.plan.view.shares > 0);
  if (holders.length) {
    const held = holders.reduce((sum, holder) => sum + holder.plan.view.shares, 0);
    const amount = holders.reduce((sum, holder) => sum + (holder.plan.view.c || 0) * holder.plan.view.shares, 0);
    return { held, cost: held > 0 ? amount / held : null };
  }
  return { held: row.plan.view.shares, cost: row.plan.view.c };
}

function projectRow(row: Row, shock: Shock | undefined, lot: LotSim | undefined, anchor: number) {
  const hit = readShock(row.live.price, shock);
  const mark = hit && !("error" in hit) ? hit.next : row.live.price;
  const priced = mark == null || mark === row.live.price ? row : { ...row, live: liveOf(row.plan, mark, anchor) };
  if (!lot || lot.qty.trim() === "") return { row: priced, cashDelta: 0, error: "", traded: false };
  const qty = readQty(lot.qty);
  if (qty == null) return { row: priced, cashDelta: 0, error: "", traded: false };
  if (qty === "bad" || qty <= 0) return { row: priced, cashDelta: 0, error: "股数要大于 0", traded: false };
  const typed = lot.price.trim();
  let tradePrice: number | null;
  if (typed === "" || typed === ".") tradePrice = row.live.price;
  else {
    const parsed = parsedShock(typed);
    if (parsed == null) return { row: priced, cashDelta: 0, error: /^-?\d*\.?\d*$/.test(typed) ? "" : "请填数字", traded: false };
    tradePrice = parsed;
  }
  if (tradePrice == null || tradePrice <= 0) return { row: priced, cashDelta: 0, error: typed ? "成交价要大于 0" : "没有现价", traded: false };
  const held = row.plan.view.shares;
  if (lot.side === "sell" && qty > held + 0.001) return { row: priced, cashDelta: 0, error: "不能卖出超过持仓的数量", traded: false };
  const base = buyBase(row);
  const unit = lot.side === "buy"
    ? ((base.cost ?? 0) * base.held + tradePrice * qty) / (base.held + qty)
    : row.plan.view.c;
  const sharesAfter = lot.side === "buy" ? held + qty : held - qty;
  const plan = { ...row.plan, view: { ...row.plan.view, shares: sharesAfter, c: unit } };
  const live = sharesAfter <= 0
    ? { price: mark, value: 0, pnl: 0, histPnl: null, swing: null, dayPct: null, drawdown: null }
    : liveOf(plan, mark ?? undefined, anchor);
  const amount = Math.round(tradePrice * qty * 100) / 100;
  return { row: { ...row, plan, live }, cashDelta: lot.side === "buy" ? -amount : amount, error: "", traded: true };
}

function sharesForBookWeight(assets: number, weight0: number, delta: number, mark: number, tradePrice: number) {
  if (assets <= 0 || mark <= 0 || tradePrice <= 0) return null;
  const target = weight0 + delta;
  if (target < -1e-9) return null;
  const denom = mark - target * (mark - tradePrice);
  if (Math.abs(denom) < 1e-9) return null;
  const qty = (delta * assets) / denom;
  if (!Number.isFinite(qty) || qty === 0) return null;
  return Math.abs(qty);
}

function tradePriceOf(row: Row, lot: LotSim): number | null | "bad" {
  if (lot.price.trim() === "" || lot.price.trim() === ".") return row.live.price;
  const parsed = parsedShock(lot.price);
  if (parsed == null) return /^-?\d*\.?\d*$/.test(lot.price.trim()) ? null : "bad";
  return parsed;
}

function effectiveLot(row: Row, open: Row[], cash: number, lot: LotSim | undefined): { lot: LotSim | undefined; error: string } {
  if (!lot) return { lot: undefined, error: "" };
  const price = tradePriceOf(row, lot);
  if (price === "bad") return { lot, error: "请填数字" };
  if (lot.mode !== "weight" || lot.weight.trim() === "") return { lot, error: "" };
  const points = parsedShock(lot.weight);
  if (points == null) return { lot, error: /^-?\d*\.?\d*%?$/.test(lot.weight.trim()) ? "" : "请填数字" };
  if (points === 0) return { lot: { ...lot, qty: "" }, error: "" };
  if (price == null || price <= 0 || row.live.price == null) return { lot, error: price === 0 ? "成交价要大于 0" : "没有现价" };
  const before = bookTotals(open, cash);
  const delta = (lot.side === "sell" ? -1 : 1) * Math.abs(points) / 100;
  const qty = sharesForBookWeight(before.assets, before.weight ?? 0, delta, row.live.price, price);
  if (qty == null) return { lot, error: "这样调不了总仓位" };
  return { lot: { ...lot, qty: String(qty) }, error: "" };
}

function bookAfterTrade(open: Row[], cash: number, row: Row, lot: LotSim | undefined, anchor: number) {
  const hit = projectRow(row, undefined, lot, anchor);
  if (!hit.traded || hit.error) return null;
  const nextRows = open.flatMap((item) => {
    if (item.plan.code !== row.plan.code) return [item];
    return hit.row.plan.view.shares > 0 ? [hit.row] : [];
  });
  return { before: bookTotals(open, cash), after: bookTotals(nextRows, cash + hit.cashDelta) };
}

function PriceSim({ rows, cash, units, factor, anchor }: { rows: Row[]; cash: number; units: number; factor: number; anchor: number }) {
  const [shocks, setShocks] = useState<Record<string, Shock>>({});
  const [lots, setLots] = useState<Record<string, LotSim>>({});
  const open = rows.filter((row) => row.plan.view.shares > 0);
  function write(code: string, mode: Shock["mode"], text: string) {
    setShocks((prev) => {
      const next = { ...prev };
      if (text.trim() === "") delete next[code];
      else next[code] = { mode, text };
      return next;
    });
  }
  function writeLot(code: string, patch: Partial<LotSim>) {
    setLots((prev) => {
      const current = prev[code] || EMPTY_LOT;
      const nextLot = { ...current, ...patch };
      const next = { ...prev };
      if (nextLot.qty.trim() === "" && nextLot.price.trim() === "" && nextLot.weight.trim() === "" && nextLot.side === "buy") delete next[code];
      else next[code] = nextLot;
      return next;
    });
  }
  const simulated = open.map((row) => {
    const hit = readShock(row.live.price, shocks[row.plan.code]);
    if (!hit || "error" in hit) return row;
    return { ...row, live: liveOf(row.plan, hit.next, anchor) };
  });
  const planned = open.map((row) => {
    const resolved = effectiveLot(row, open, cash, lots[row.plan.code]);
    const lot = resolved.error ? undefined : resolved.lot;
    const item = projectRow(row, shocks[row.plan.code], lot, anchor);
    const alone = resolved.error ? null : bookAfterTrade(open, cash, row, lot, anchor);
    return {
      resolved,
      item: resolved.error ? { ...item, error: resolved.error, traded: false, cashDelta: 0 } : item,
      alone,
    };
  });
  const projected = planned.map((entry) => entry.item);
  const projectedRows = projected.filter((item) => item.row.plan.view.shares > 0).map((item) => item.row);
  const cashAfter = cash + projected.reduce((sum, item) => sum + item.cashDelta, 0);
  const active = open.some((row) => shocks[row.plan.code]) || projected.some((item) => item.traded);
  const before = bookTotals(open, cash);
  const after = bookTotals(projectedRows, cashAfter);
  const afterCost = costOf(projectedRows);
  const afterAssets = after.assets;
  return (
    <div className="preview">
      <p className="hint">按现价假设涨跌，可以同时填多只。涨跌额、涨跌幅、模拟价填一个，另外两个跟着变。不写入账本，上面的资金盘仍是现状。</p>
      {active ? (
        <Compare title="总仓位" after="模拟后" lines={[
          ["现金", money(before.cash), money(after.cash), deltaOf(before.cash, after.cash, "money")],
          ["持仓成本", money(costOf(open)), money(afterCost), deltaOf(costOf(open), afterCost, "money")],
          ["持仓市值", money(before.value), money(after.value), deltaOf(before.value, after.value, "money")],
          ["总资产", money(before.assets), money(after.assets), deltaOf(before.assets, after.assets, "money")],
          ["修正后总资产", money(scaled(before.assets, factor)), money(scaled(after.assets, factor)), deltaOf(scaled(before.assets, factor), scaled(after.assets, factor), "money")],
          ["系统单位净值", unit(unitNav(before.assets, units)), unit(unitNav(after.assets, units)), deltaOf(unitNav(before.assets, units), unitNav(after.assets, units), "unit")],
          ["修正后净值", unit(shownNav(before.assets, units, factor)), unit(shownNav(after.assets, units, factor)), deltaOf(shownNav(before.assets, units, factor), shownNav(after.assets, units, factor), "unit")],
          ["修正系数", coef(factor), coef(factor), "0"],
          ["仓位", pct(before.weight), pct(after.weight), deltaOf(before.weight, after.weight, "pct")],
          ["浮动盈亏", money(before.pnl), money(after.pnl), deltaOf(before.pnl, after.pnl, "money"), tone(after.pnl - before.pnl)],
          ["盈亏比例", pct(before.pnlPct), pct(after.pnlPct), deltaOf(before.pnlPct, after.pnlPct, "pct"), tone(after.pnlPct == null || before.pnlPct == null ? null : after.pnlPct - before.pnlPct)],
        ]} />
      ) : null}
      <div className="table-wrap">
        <table className="shock-table">
          <colgroup>
            <col className="stock" />
            <col className="px" />
            <col className="px" />
            <col className="pct" />
            <col className="money" />
            <col className="entry" />
            <col className="entry" />
            <col className="entry" />
            <col className="money" />
            <col className="money" />
            <col className="money" />
            <col className="act" />
          </colgroup>
          <thead>
            <tr>
              <th>股票</th>
              <th className="num">成本</th>
              <th className="num">现价</th>
              <th className="num">目前涨跌幅</th>
              <th className="num">目前盈亏</th>
              <th className="num">涨跌额</th>
              <th className="num">涨跌幅 %</th>
              <th className="num">模拟价</th>
              <th className="num">模拟盈亏</th>
              <th className="num">盈亏变化</th>
              <th className="num">修正后市值</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {open.map((row) => {
              const price = row.live.price;
              const shock = shocks[row.plan.code];
              const hit = readShock(price, shock);
              const valid = hit && !("error" in hit) ? hit : null;
              const nextRow = simulated.find((item) => item.plan.code === row.plan.code);
              return (
                <tr key={row.plan.code}>
                  <td>{row.plan.name || row.plan.code}<div className="hint">{row.plan.code}</div></td>
                  <td className="num">{px(row.plan.view.c)}</td>
                  <td className="num">{px(price)}</td>
                  <td className={`num ${tone(row.live.swing)}`}>{pct(row.live.swing)}</td>
                  <td className={`num ${tone(row.live.pnl)}`}>{money(row.live.pnl)}</td>
                  <td className="num entry">
                    <input className="shock" aria-label={`${row.plan.code}涨跌额`} disabled={price == null} value={shownAbs(price, shock)} onChange={(event) => write(row.plan.code, "abs", event.target.value)} />
                  </td>
                  <td className="num entry">
                    <input className="shock" aria-label={`${row.plan.code}涨跌幅`} disabled={price == null} value={shownPct(price, shock)} onChange={(event) => write(row.plan.code, "pct", event.target.value)} />
                  </td>
                  <td className="num entry">
                    <input className="shock" aria-label={`${row.plan.code}模拟价`} disabled={price == null} value={shownPx(price, shock)} onChange={(event) => write(row.plan.code, "px", event.target.value)} />
                    {hit && "error" in hit ? <div className="hint">{hit.error}</div> : null}
                  </td>
                  <td className={`num ${tone(valid ? nextRow?.live.pnl : null)}`}>{valid ? money(nextRow?.live.pnl) : "—"}</td>
                  <td className={`num ${tone(valid && row.live.pnl != null && nextRow?.live.pnl != null ? nextRow.live.pnl - row.live.pnl : null)}`}>{valid ? deltaOf(row.live.pnl, nextRow?.live.pnl, "money") : "—"}</td>
                  <td className="num">{money(scaled(valid ? nextRow?.live.value : row.live.value, factor))}</td>
                  <td>{shock ? <button className="btn secondary" type="button" onClick={() => write(row.plan.code, "abs", "")}>清除</button> : null}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="hint">再模拟买卖，并看这笔对总盘子的影响。股数和加减仓位填一个，另一个跟着变。加减仓位填 1，就是按成交价再买进或卖出相当于现在资产净值 1% 的仓位。成交价空着就按现价。按现价成交时资产净值和单位净值不变，变的是现金和仓位。买入后的单位成本按剩余股数移动加权；卖出不改变单位成本。</p>
      <div className="table-wrap">
        <table className="shock-table lot-table">
          <colgroup>
            <col className="stock" />
            <col className="side" />
            <col className="entry" />
            <col className="entry" />
            <col className="entry" />
            <col className="px" />
            <col className="px" />
            <col className="money" />
            <col className="money" />
            <col className="pct" />
            <col className="pct" />
            <col className="act" />
          </colgroup>
          <thead>
            <tr>
              <th>股票</th>
              <th>方向</th>
              <th className="num">股数</th>
              <th className="num">成交价</th>
              <th className="num">加减仓位 %</th>
              <th className="num">模拟股数</th>
              <th className="num">模拟成本</th>
              <th className="num">持仓成本</th>
              <th className="num">修正后市值</th>
              <th className="num">成本占比</th>
              <th className="num">资产占比</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {open.map((row) => {
              const lot = lots[row.plan.code] || EMPTY_LOT;
              const plan = planned.find((entry) => entry.item.row.plan.code === row.plan.code);
              const item = plan?.item;
              const next = item?.row;
              const amount = next ? holdingCost(next.plan) : null;
              const shown = item && !item.error && item.traded ? next : null;
              const alone = plan?.alone;
              const assetDelta = alone ? alone.after.assets - alone.before.assets : 0;
              const adjBefore = alone ? scaled(alone.before.assets, factor) : null;
              const adjAfter = alone ? scaled(alone.after.assets, factor) : null;
              const navBefore = alone ? shownNav(alone.before.assets, units, factor) : null;
              const navAfter = alone ? shownNav(alone.after.assets, units, factor) : null;
              const navDelta = navBefore == null || navAfter == null ? null : navAfter - navBefore;
              const qtyShown = lot.mode === "weight" && plan?.resolved.lot?.qty ? shockInput(Number(plan.resolved.lot.qty)) : lot.qty;
              const weightShown = lot.mode === "weight"
                ? lot.weight
                : alone && alone.before.weight != null && alone.after.weight != null
                  ? shockInput(Math.abs(alone.after.weight - alone.before.weight) * 100)
                  : "";
              return (
                <Fragment key={row.plan.code}>
                  <tr>
                    <td>{row.plan.name || row.plan.code}<div className="hint">{row.plan.code}</div></td>
                    <td>
                      <select className="shock" aria-label={`${row.plan.code}方向`} value={lot.side} onChange={(event) => writeLot(row.plan.code, { side: event.target.value === "sell" ? "sell" : "buy" })}>
                        <option value="buy">买入</option>
                        <option value="sell">卖出</option>
                      </select>
                    </td>
                    <td className="num entry">
                      <input className="shock" aria-label={`${row.plan.code}模拟股数`} value={qtyShown} onChange={(event) => writeLot(row.plan.code, { mode: "qty", qty: event.target.value })} />
                      {item?.error ? <div className="hint">{item.error}</div> : null}
                    </td>
                    <td className="num entry">
                      <input className="shock" aria-label={`${row.plan.code}成交价`} placeholder={row.live.price == null ? "" : shockInput(row.live.price)} value={lot.price} onChange={(event) => writeLot(row.plan.code, { mode: lot.mode === "weight" ? "weight" : "price", price: event.target.value })} />
                    </td>
                    <td className="num entry">
                      <input className="shock" aria-label={`${row.plan.code}加减仓位`} value={weightShown} onChange={(event) => writeLot(row.plan.code, { mode: "weight", weight: event.target.value })} />
                    </td>
                    <td className="num">{shown ? shares(shown.plan.view.shares) : "—"}</td>
                    <td className="num">{shown ? px(shown.plan.view.c) : "—"}</td>
                    <td className="num">{shown ? money(amount) : "—"}</td>
                    <td className="num">{shown ? money(scaled(shown.live.value, factor)) : "—"}</td>
                    <td className="num">{shown ? pct(costWeight(shown.plan, afterAssets)) : "—"}</td>
                    <td className="num">{shown && shown.live.value != null && afterAssets > 0 ? pct(shown.live.value / afterAssets) : "—"}</td>
                    <td>{lots[row.plan.code] ? <button className="btn secondary" type="button" onClick={() => writeLot(row.plan.code, EMPTY_LOT)}>清除</button> : null}</td>
                  </tr>
                  {alone ? (
                    <tr key={`${row.plan.code}-impact`} className="impact">
                      <td colSpan={12}>这笔对总盘子：仓位 {pct(alone.before.weight)} → {pct(alone.after.weight)}（{deltaOf(alone.before.weight, alone.after.weight, "pct")}），修正后净值 {unit(navBefore)} → {unit(navAfter)}（{navDelta != null && Math.abs(navDelta) < 0.00005 ? "不变" : deltaOf(navBefore, navAfter, "unit")}），总资产 {Math.abs(assetDelta) < 0.005 ? "不变" : deltaOf(alone.before.assets, alone.after.assets, "money")}，修正后总资产 {adjBefore != null && adjAfter != null && Math.abs(adjAfter - adjBefore) < 0.005 ? "不变" : deltaOf(adjBefore, adjAfter, "money")}，现金 {deltaOf(alone.before.cash, alone.after.cash, "money")}</td>
                    </tr>
                  ) : null}
                </Fragment>
              );
            })}
          </tbody>
        </table>
      </div>
      {active ? <button className="btn secondary" type="button" onClick={() => { setShocks({}); setLots({}); }}>清空模拟</button> : null}
    </div>
  );
}

function SortHead({ label, k, sortKey, sortDir, onSort }: {
  label: string;
  k: SortKey;
  sortKey: SortKey;
  sortDir: "desc" | "asc";
  onSort: (key: SortKey) => void;
}) {
  const active = sortKey === k;
  return (
    <th className={`num sort${active ? " active" : ""}`} aria-sort={active ? (sortDir === "desc" ? "descending" : "ascending") : "none"}>
      <button type="button" className="sort-btn" onClick={() => onSort(k)}>
        {label}
        <span className="carets" aria-hidden="true">
          <i className={active && sortDir === "asc" ? "up on" : "up"} />
          <i className={active && sortDir === "desc" ? "down on" : "down"} />
        </span>
      </button>
    </th>
  );
}

function GroupTable({ title, rows, base, baseLabel }: {
  title: string;
  rows: Group[];
  base: number;
  baseLabel: string;
}) {
  if (!rows.length) return null;
  return (
    <div className="groups">
      <div className="hint">{title}</div>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>分类</th><th className="num">市值</th><th className="num">{baseLabel}</th><th className="num">上限</th>
              <th className="num">盈亏</th><th className="num">盈亏比例</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const weight = base > 0 ? row.value / base : null;
              const over = weight != null && row.cap > 0 && weight > row.cap;
              return (
                <tr key={row.key}>
                  <td>{row.label}</td>
                  <td className="num">{money(row.value)}</td>
                  <td className="num">
                    {pct(weight)}
                    {row.cap > 0 && weight != null ? <div className="bar"><span style={{ width: `${Math.min(100, (weight / row.cap) * 100)}%` }} /></div> : null}
                    {over ? <div className="hint">超过上限</div> : null}
                  </td>
                  <td className="num">{pct(row.cap)}</td>
                  <td className={`num ${tone(row.pnl)}`}>{money(row.pnl)}</td>
                  <td className={`num ${tone(rate(row.pnl, row.cost))}`}>{pct(rate(row.pnl, row.cost))}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

type Group = { key: string; label: string; value: number; pnl: number; cost: number; cap: number };

function groupRows(rows: Row[], keyOf: (plan: Plan) => string, labelOf: (plan: Plan) => string, capOf: (plan: Plan) => number): Group[] {
  const map = new Map<string, Group>();
  rows.forEach((row) => {
    const key = (keyOf(row.plan) || "").trim();
    if (!key) return;
    const item = map.get(key) || { key, label: labelOf(row.plan), value: 0, pnl: 0, cost: 0, cap: capOf(row.plan) || 0 };
    item.value += row.live.value || 0;
    item.pnl += row.live.pnl || 0;
    item.cost += row.plan.view.c == null ? 0 : row.plan.view.c * row.plan.view.shares;
    map.set(key, item);
  });
  return [...map.values()].sort((a, b) => b.value - a.value);
}

function holdingCost(plan: Plan) {
  if (plan.view.c == null) return null;
  return plan.view.c * plan.view.shares;
}

function costWeight(plan: Plan, total: number) {
  const amount = holdingCost(plan);
  return total > 0 && amount != null ? amount / total : null;
}

function costOf(rows: Row[]) {
  return rows.reduce((sum, item) => sum + (holdingCost(item.plan) || 0), 0);
}

function rate(pnl: number, cost: number) {
  return cost > 0 ? pnl / cost : null;
}

function compareRow(a: Row, b: Row, key: SortKey, dir: "desc" | "asc", bookValue: number, assets: number, factor = 1) {
  const left = sortValue(a, key, bookValue, assets, factor);
  const right = sortValue(b, key, bookValue, assets, factor);
  if (left == null && right == null) return 0;
  if (left == null) return 1;
  if (right == null) return -1;
  return dir === "desc" ? right - left : left - right;
}

function sortValue(row: Row, key: SortKey, bookValue = 0, assets = 0, factor = 1) {
  if (key === "shares") return row.plan.view.shares;
  if (key === "cost") return row.plan.view.c;
  if (key === "price") return row.live.price;
  if (key === "costWeight") return costWeight(row.plan, bookValue);
  if (key === "assetWeight") return assets > 0 && row.live.value != null ? row.live.value / assets : null;
  if (key === "adjValue") return adjustedValue(row, factor);
  if (key === "histPnl") return row.live.histPnl;
  return row.live[key];
}

function Fold({ title, open = true, children }: { title: string; open?: boolean; children: ReactNode }) {
  const [shown, setShown] = useState(open);
  return (
    <div className="fold">
      <button type="button" className="fold-btn" aria-expanded={shown} onClick={() => setShown((value) => !value)}>
        <span className={`fold-mark${shown ? " open" : ""}`} aria-hidden="true" />
        <span className="fold-title">{title}</span>
      </button>
      {shown ? children : null}
    </div>
  );
}

function positionCode(value: string) {
  const text = value.trim().toUpperCase();
  const digits = text.match(/\d{6}/);
  if (digits && (text === digits[0] || /^(SH|SZ|BJ)\d{6}$/.test(text) || /^\d{6}\.(SH|SZ|BJ)$/.test(text))) return digits[0];
  return text;
}

function sameCode(left: string, right: string) {
  return positionCode(left) === positionCode(right);
}

type StockSnap = { shares: number; cost: number | null; live: Live };
type BookTotals = { cash: number; value: number; assets: number; weight: number | null; pnl: number; pnlPct: number | null; count: number };

function unitNav(assets: number, principal: number) {
  return principal > 0 ? assets / principal : null;
}

function shownNav(assets: number, units: number, factor: number) {
  const raw = unitNav(assets, units);
  if (raw == null) return null;
  return raw * (factor > 0 ? factor : 1);
}

function scaled(value: number | null | undefined, factor: number) {
  if (value == null || Number.isNaN(value)) return null;
  return value * (factor > 0 ? factor : 1);
}

function adjustedValue(row: Row, factor: number) {
  if (row.holders?.length) return sumKnown(row.holders.map((holder) => scaled(holder.live.value, holder.factor)));
  return scaled(row.live.value, factor);
}

function coef(value: number | null | undefined) {
  if (value == null || Number.isNaN(value)) return "—";
  return value.toLocaleString("zh-CN", { minimumFractionDigits: 4, maximumFractionDigits: 6 });
}

function trimFactor(value: number) {
  return value.toFixed(6).replace(/\.?0+$/, "");
}

function blendedFactor(entries: BookSnap[], quotes: Record<string, number>, anchor: number) {
  let system = 0;
  let adjusted = 0;
  entries.forEach((entry) => {
    const market = entry.snap.plans.reduce((sum, plan) => {
      if (plan.view.shares <= 0) return sum;
      return sum + (liveOf(plan, quotes[plan.code], anchor).value || 0);
    }, 0);
    const assets = (entry.snap.account.cash || 0) + market;
    const factor = entry.snap.account.nav_factor > 0 ? entry.snap.account.nav_factor : 1;
    system += assets;
    adjusted += assets * factor;
  });
  return system > 0 ? adjusted / system : 1;
}

function bookTotals(rows: Row[], cash: number): BookTotals {
  const value = rows.reduce((sum, item) => sum + (item.live.value || 0), 0);
  const pnl = rows.reduce((sum, item) => sum + (item.live.pnl || 0), 0);
  const assets = cash + value;
  return { cash, value, assets, weight: assets > 0 ? value / assets : null, pnl, pnlPct: rate(pnl, costOf(rows)), count: rows.length };
}

function previewMove(
  rows: Row[],
  cash: number,
  input: { code: string; side: "buy" | "sell"; price: number; qty: number },
  quotes: Record<string, number>,
  anchor: number,
  current: Plan | null = null,
): { error: string } | { beforeStock: StockSnap; afterStock: StockSnap; beforeBook: BookTotals; afterBook: BookTotals } {
  const code = positionCode(input.code);
  if (!code) return { error: "先填股票代码" };
  const listed = (current && sameCode(current.code, code) ? rows.find((row) => row.plan.id === current.id) : null)
    || rows.find((row) => sameCode(row.plan.code, code) && row.plan.view.shares > 0)
    || rows.find((row) => sameCode(row.plan.code, code))
    || null;
  const selected = current && sameCode(current.code, code) ? current : listed?.plan || null;
  const base = input.side === "buy" && (!selected || selected.view.shares <= 0) ? null : selected;
  if (input.side === "sell" && (!base || input.qty > base.view.shares + 0.001)) return { error: "不能卖出超过持仓的数量" };
  const held = base?.view.shares ?? 0;
  const cost = base?.view.c ?? null;
  const heldAfter = input.side === "buy" ? held + input.qty : Math.max(0, held - input.qty);
  const costAfter = input.side === "buy"
    ? (held + input.qty > 0 ? ((cost ?? 0) * held + input.price * input.qty) / (held + input.qty) : input.price)
    : cost;
  const quote = quotes[code] ?? quotes[input.code.trim()];
  const mark = base ? (quote ?? listed?.live.price ?? base.view.last_price ?? undefined) : (quote ?? input.price);
  const beforeLive = listed?.live || (base ? liveOf(base, mark, anchor) : { price: null, value: null, pnl: null, histPnl: null, swing: null, dayPct: null, drawdown: null });
  const beforeStock = { shares: held, cost: held > 0 ? cost : null, live: held > 0 ? beforeLive : { price: beforeLive.price, value: 0, pnl: 0, histPnl: null, swing: null, dayPct: null, drawdown: null } };
  const afterPlan = {
    ...(base || { code, view: { h: null, r: null, last_price: null, c: null, shares: 0 } }),
    view: { ...(base?.view || { h: null, r: null, last_price: null, c: null, shares: 0 }), shares: heldAfter, c: costAfter },
  } as Plan;
  const afterLive = heldAfter <= 0
    ? { price: mark ?? null, value: 0, pnl: 0, histPnl: null, swing: null, dayPct: null, drawdown: null }
    : liveOf(afterPlan, mark, anchor);
  const replaced = rows.flatMap((row) => {
    if (!sameCode(row.plan.code, code)) return [row];
    if (heldAfter <= 0) return [];
    const next = { ...row.plan, view: { ...row.plan.view, shares: heldAfter, c: costAfter } };
    return [{ ...row, plan: next, live: liveOf(next, mark, anchor) }];
  });
  const withNew = listed || heldAfter <= 0 ? replaced : [...replaced, { plan: afterPlan, live: afterLive }];
  const amount = Math.round(input.price * input.qty * 100) / 100;
  const cashAfter = input.side === "buy" ? cash - amount : cash + amount;
  return {
    beforeStock,
    afterStock: { shares: heldAfter, cost: heldAfter <= 0 ? cost : costAfter, live: afterLive },
    beforeBook: bookTotals(rows, cash),
    afterBook: bookTotals(withNew, cashAfter),
  };
}

function deltaOf(before: number | null | undefined, after: number | null | undefined, kind: "money" | "px" | "pct" | "shares" | "unit") {
  if (before == null || after == null || Number.isNaN(before) || Number.isNaN(after)) return "—";
  const delta = after - before;
  const flat = kind === "shares" ? 0 : kind === "pct" ? 0.0000001 : kind === "unit" ? 0.00005 : 0.005;
  if (Math.abs(delta) <= flat) return "0";
  const sign = delta > 0 ? "+" : "";
  if (kind === "money") return sign + money(delta);
  if (kind === "px") return sign + px(delta);
  if (kind === "pct") return sign + pct(delta);
  if (kind === "unit") return sign + unit(delta);
  return sign + shares(delta);
}

function PreviewPanel({ preview, side, price, qty, name, units, factor }: {
  preview: ReturnType<typeof previewMove> | null;
  side: string;
  price: number;
  qty: number;
  name: string;
  units: number;
  factor: number;
}) {
  if (!preview) return <p className="hint">填好价格和数量后，这里对比现状和成交后。还不会写入账本。</p>;
  if ("error" in preview) return <p className="hint">{preview.error}</p>;
  const stock = preview.beforeStock;
  const next = preview.afterStock;
  const book = preview.beforeBook;
  const after = preview.afterBook;
  return (
    <div className="preview">
      <h3>模拟预览</h3>
      <p className="hint">{side} {name || "这只股票"} {shares(qty)} 股 @ {px(price)}，金额 {money(price * qty)}。上面的总仓位仍是现状。</p>
      <div className="preview-grid">
        <Compare title="这只股票" lines={[
          ["股数", shares(stock.shares), shares(next.shares), deltaOf(stock.shares, next.shares, "shares")],
          ["成本", px(stock.cost), px(next.cost), deltaOf(stock.cost, next.cost, "px")],
          ["现价", px(stock.live.price), px(next.live.price), deltaOf(stock.live.price, next.live.price, "px")],
          ["市值", money(stock.live.value), money(next.live.value), deltaOf(stock.live.value, next.live.value, "money"), tone(next.live.value == null || stock.live.value == null ? null : next.live.value - stock.live.value)],
          ["修正后市值", money(scaled(stock.live.value, factor)), money(scaled(next.live.value, factor)), deltaOf(scaled(stock.live.value, factor), scaled(next.live.value, factor), "money")],
          ["盈亏", money(stock.live.pnl), money(next.live.pnl), deltaOf(stock.live.pnl, next.live.pnl, "money"), tone(next.live.pnl == null || stock.live.pnl == null ? null : next.live.pnl - (stock.live.pnl || 0))],
          ["涨跌幅", pct(stock.live.swing), pct(next.live.swing), deltaOf(stock.live.swing, next.live.swing, "pct"), tone(next.live.swing)],
        ]} />
        <Compare title="总仓位" lines={[
          ["现金", money(book.cash), money(after.cash), deltaOf(book.cash, after.cash, "money")],
          ["持仓市值", money(book.value), money(after.value), deltaOf(book.value, after.value, "money")],
          ["总资产", money(book.assets), money(after.assets), deltaOf(book.assets, after.assets, "money")],
          ["修正后总资产", money(scaled(book.assets, factor)), money(scaled(after.assets, factor)), deltaOf(scaled(book.assets, factor), scaled(after.assets, factor), "money")],
          ["系统单位净值", unit(unitNav(book.assets, units)), unit(unitNav(after.assets, units)), deltaOf(unitNav(book.assets, units), unitNav(after.assets, units), "unit")],
          ["修正后净值", unit(shownNav(book.assets, units, factor)), unit(shownNav(after.assets, units, factor)), deltaOf(shownNav(book.assets, units, factor), shownNav(after.assets, units, factor), "unit")],
          ["修正系数", coef(factor), coef(factor), "0"],
          ["仓位", pct(book.weight), pct(after.weight), deltaOf(book.weight, after.weight, "pct")],
          ["浮动盈亏", money(book.pnl), money(after.pnl), deltaOf(book.pnl, after.pnl, "money"), tone(after.pnl - book.pnl)],
          ["盈亏比例", pct(book.pnlPct), pct(after.pnlPct), deltaOf(book.pnlPct, after.pnlPct, "pct"), tone(after.pnlPct)],
          ["持仓只数", String(book.count), String(after.count), deltaOf(book.count, after.count, "shares")],
        ]} />
      </div>
    </div>
  );
}

function Compare({ title, after, lines }: { title: string; after?: string; lines: [string, string, string, string, string?][] }) {
  return (
    <div>
      <div className="hint">{title}</div>
      <div className="table-wrap">
        <table className="compare">
          <thead><tr><th></th><th className="num">现状</th><th className="num">{after || "成交后"}</th><th className="num">变化</th></tr></thead>
          <tbody>
            {lines.map(([label, before, after, delta, color]) => (
              <tr key={label}>
                <td>{label}</td>
                <td className="num">{before}</td>
                <td className="num">{after}</td>
                <td className={`num ${color || ""}`}>{delta}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function PositionForm({ gate, plan, owner, reload, quotePrice, refreshMs, refreshedAt, source, onRefresh, rows, plans, cash, units, factor, quotes, dayPct, moveDay, anchorMultiple, onDraftCode }: {
  gate: Gate;
  plan: Plan | null;
  owner: string;
  reload: (day?: string) => Promise<void>;
  quotePrice?: number;
  refreshMs: number;
  refreshedAt: string;
  source: string;
  onRefresh: (next: number) => void;
  rows: Row[];
  plans: Plan[];
  cash: number;
  units: number;
  factor: number;
  quotes: Record<string, number>;
  dayPct: Record<string, number | null>;
  moveDay: string;
  anchorMultiple: number;
  onDraftCode: (code: string) => void;
}) {
  const [code, setCode] = useState(plan?.code || gate.draft?.code || "");
  const [asset, setAsset] = useState(plan?.asset_type || "large_cap");
  const [side, setSide] = useState("buy");
  const [day, setDay] = useState(gate.snap.account.last_trading_day || gate.asOf);
  const [price, setPrice] = useState("");
  const [qty, setQty] = useState("");
  const [saving, setSaving] = useState(false);
  const [edit, setEdit] = useState<Fill | null>(null);
  const symbol = useSymbol(plan ? "" : code, gate.quoteSource, gate.draft?.name || "");
  const name = plan?.name || symbol.name;
  const view = plan?.view;
  const stats = plan ? withHistory(plan, plans, quotes, gate.snap.rule.params.anchor_multiple, dayPct) : null;
  const params = gate.snap.rule.params;
  const pause = view?.c == null ? null : view.c * params.p0_pause;
  const cancel = view?.c == null ? null : view.c * params.p0_cancel;
  const bookAssets = cash + rows.reduce((sum, item) => sum + (item.live.value || 0), 0);
  const heldRow = rows.find((row) => sameCode(row.plan.code, positionCode(plan?.code || code)) && row.plan.view.shares > 0) || null;
  const canSell = Boolean((plan && plan.view.shares > 0) || heldRow);
  const dayOk = isTradingDay(day, gate.snap.account.closed_days);
  const [alertProfit, setAlertProfit] = useState(plan?.alert_profit_own ? String(Number(plan.alert_profit_own) * 100) : "");
  const [alertLoss, setAlertLoss] = useState(plan?.alert_loss_own ? String(Number(plan.alert_loss_own) * 100) : "");

  useEffect(() => {
    if (gate.draft && !plan) gate.setDraft(null);
  }, [gate.draft]);

  useEffect(() => {
    onDraftCode(plan?.code || code);
  }, [plan?.code, code]);

  const tradePrice = Number(price);
  const tradeQty = Number(qty);
  const preview = tradePrice > 0 && tradeQty > 0
    ? previewMove(rows, cash, { code: plan?.code || code, side: side === "sell" ? "sell" : "buy", price: tradePrice, qty: tradeQty }, quotes, anchorMultiple, plan)
    : null;

  async function send(action: "trade" | "price" | "type", extra: { price?: number; shares?: number; asset_type?: string } = {}) {
    setSaving(true);
    try {
      await api("/api/positions", {
        method: "POST",
        body: JSON.stringify({
          code: code.trim(),
          name,
          asset_type: extra.asset_type || asset,
          action,
          side,
          trade_date: day,
          price: extra.price,
          shares: extra.shares,
          source: gate.quoteSource,
          owner_id: owner,
          plan_id: plan?.id ?? heldRow?.plan.id ?? null,
        }),
      });
      gate.report("");
      await reload(day);
      if (action === "trade") {
        setPrice("");
        setQty("");
      }
    } catch (error) {
      gate.report(error);
    } finally {
      setSaving(false);
    }
  }

  async function saveEdit() {
    if (!edit) return;
    setSaving(true);
    try {
      await api(`/api/positions/fills/${edit.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          side: edit.side,
          trade_date: edit.trade_date,
          price: Number(edit.price),
          shares: Number(edit.shares),
          owner_id: owner,
        }),
      });
      setEdit(null);
      gate.report("");
      await reload(edit.trade_date);
    } catch (error) {
      gate.report(error);
    } finally {
      setSaving(false);
    }
  }

  async function withdraw(fill: Fill) {
    if (!window.confirm(`撤回 ${fill.trade_date} 的${fill.side === "buy" ? "买入" : "卖出"}？`)) return;
    setSaving(true);
    try {
      const query = owner ? `?owner_id=${encodeURIComponent(owner)}` : "";
      await api(`/api/positions/fills/${fill.id}/withdraw${query}`, { method: "POST" });
      gate.report("");
      await reload();
    } catch (error) {
      gate.report(error);
    } finally {
      setSaving(false);
    }
  }

  const ready = Boolean(plan) || symbol.state === "ready";

  return (
    <div className="section">
      {view && stats ? (
        <section className="card">
          <div className="symbol-bar">
            <h2 className="symbol-title"><strong>{plan?.code}</strong><span>{plan?.name}</span></h2>
            {plan ? <p className="hint">{lotLabel(plan)}</p> : null}
            <RefreshControl refreshMs={refreshMs} onRefresh={onRefresh} />
          </div>
          <div className="metrics">
            <div><div className="hint">股票类型</div><div className="stat">{plan?.asset_label}</div></div>
            <div><div className="hint">建仓</div><div className="stat">{plan ? openedOn(plan) || "—" : "—"}</div></div>
            {plan && plan.view.shares <= 0 ? <div><div className="hint">清仓</div><div className="stat">{closedOn(plan) || "—"}</div></div> : null}
            <div><div className="hint">持仓数量</div><div className="stat">{shares(view.shares)}</div></div>
            <div><div className="hint">建仓成本</div><div className="stat">{px(view.c)}</div></div>
            <div><div className="hint">现价</div><div className="stat">{px(stats.price)}</div></div>
            <div><div className="hint">最近交易日涨幅</div><div className={`stat ${tone(stats.dayPct)}`}>{pct(stats.dayPct)}</div><div className="hint">{moveDay}</div></div>
            <div><div className="hint">涨跌幅</div><div className={`stat ${tone(stats.swing)}`}>{pct(stats.swing)}</div></div>
            <div><div className="hint">持仓盈亏</div><div className={`stat ${tone(view.shares > 0 ? stats.pnl : 0)}`}>{money(view.shares > 0 ? stats.pnl : 0)}</div><div className="hint">现价相对剩余成本</div></div>
            <div><div className="hint">历史盈亏</div><div className={`stat ${tone(stats.histPnl)}`}>{money(stats.histPnl)}</div><div className="hint">这只股票全部买卖，含已清仓</div></div>
            <div><div className="hint">市值</div><div className="stat">{money(stats.value)}</div></div>
            <div><div className="hint">修正后市值</div><div className="stat">{money(scaled(stats.value, factor))}</div><div className="hint">市值 × 修正系数</div></div>
            <div><div className="hint">修正后总资产</div><div className="stat">{money(scaled(bookAssets, factor))}</div><div className="hint">总资产 × 修正系数</div></div>
            <div><div className="hint">修正后净值</div><div className="stat">{unit(shownNav(bookAssets, units, factor))}</div><div className="hint">修正后总资产 / 实收资本</div></div>
          </div>
          <p className="hint">
            {plan && /^\d{6}$/.test(plan.code) ? refreshText(refreshMs, source, refreshedAt) : "这只没有行情代码，现价用上次记下的价格。"}
            {plan && /^\d{6}$/.test(plan.code) && quotePrice == null && view.last_price != null ? "这轮还没取到，暂时用上次记下的价格。" : ""}
            容受波动：成本下跌到 {px(pause)} 仍可持有，到 {px(cancel)} 视为超出。最近交易日涨幅按 {moveDay}。涨跌幅是现价相对买入成本。
          </p>
        </section>
      ) : null}

      <section className="card stack">
        <h2>{plan ? "记一笔" : "新仓位"}</h2>
        <div className="grid">
          <label>代码
            <input value={code} disabled={plan != null} placeholder="6 位代码，例如 600519" onChange={(event) => setCode(event.target.value)} />
          </label>
          <div>
            <div className="hint">名称</div>
            <div className="stat">{name || (symbol.state === "loading" ? "正在匹配…" : symbol.state === "missing" ? "行情里没有这只" : "—")}</div>
          </div>
          <label>股票类型
            <select value={asset} onChange={(event) => {
              const next = event.target.value;
              setAsset(next);
              if (plan) send("type", { asset_type: next });
            }}>
              {ASSETS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </label>
          <label>日期<input type="date" value={day} onChange={(event) => setDay(event.target.value)} /></label>
          <label>方向
            <select value={side} onChange={(event) => setSide(event.target.value)}>
              <option value="buy">买入</option>
              <option value="sell" disabled={!canSell}>卖出</option>
            </select>
          </label>
          <label>价格<input value={price} onChange={(event) => setPrice(event.target.value)} /></label>
          <label>数量<input value={qty} onChange={(event) => setQty(event.target.value)} /></label>
        </div>
        {dayOk ? null : <p className="hint">该日不是沪深交易日，请改到交易日再记录。</p>}
        <PreviewPanel preview={preview} side={side === "sell" ? "卖出" : "买入"} price={tradePrice} qty={tradeQty} name={name || plan?.code || code} units={units} factor={factor} />
        <div className="row">
          <button className="btn secondary" type="button" onClick={async () => {
            if (!code.trim()) return;
            try {
              const quote = await api<{ price: string }>(`/api/quotes/${encodeURIComponent(code.trim())}?source=${encodeURIComponent(gate.quoteSource)}`);
              setPrice(quote.price);
              gate.report("");
            } catch (error) {
              gate.report(error);
            }
          }}>用行情填价格</button>
          <button className="btn" disabled={saving || !ready || !price || !qty || !dayOk || (side === "sell" && !canSell)} onClick={() => send("trade", { price: Number(price), shares: Number(qty) })}>记录成交</button>
          {plan ? <button className="btn secondary" disabled={saving || !price} onClick={() => send("price", { price: Number(price) })}>只更新现价</button> : null}
        </div>
        <p className="hint">名称由代码向行情匹配，代码是唯一键。单位成本按剩余股数移动加权，卖出只结转成本，不把卖出金额扣进成本。分红和送转按前复权调整除权日之前的成交，现价仍用行情。填好价格和数量后先看模拟，再记录成交。</p>
      </section>

      {plan ? (
        <section className="card">
          <h2>成交</h2>
          <div className="table-wrap">
            <table>
              <thead><tr><th>日期</th><th>方向</th><th className="num">价格</th><th className="num">数量</th><th className="num">金额</th><th></th></tr></thead>
              <tbody>
                {plan.fills.map((fill) => edit?.id === fill.id ? (
                  <tr key={fill.id}>
                    <td><input type="date" value={edit.trade_date} onChange={(event) => setEdit({ ...edit, trade_date: event.target.value })} /></td>
                    <td>
                      <select value={edit.side} onChange={(event) => setEdit({ ...edit, side: event.target.value })}>
                        <option value="buy">买入</option>
                        <option value="sell">卖出</option>
                      </select>
                    </td>
                    <td><input value={String(edit.price)} onChange={(event) => setEdit({ ...edit, price: Number(event.target.value) })} /></td>
                    <td><input value={String(edit.shares)} onChange={(event) => setEdit({ ...edit, shares: Number(event.target.value) })} /></td>
                    <td className="num">{money(Number(edit.price) * Number(edit.shares))}</td>
                    <td>
                      <button className="btn" type="button" disabled={saving} onClick={saveEdit}>保存</button>
                      <button className="btn secondary" type="button" onClick={() => setEdit(null)}>取消</button>
                    </td>
                  </tr>
                ) : (
                  <tr key={fill.id}>
                    <td>{fill.trade_date}</td>
                    <td className={fill.side === "buy" ? "rise" : "fall"}>{fill.side === "buy" ? "买入" : "卖出"}{fill.backfill ? " · 历史补记" : ""}</td>
                    <td className="num">{px(fill.price)}</td>
                    <td className="num">{shares(fill.shares)}</td>
                    <td className="num">{money(fill.amount)}</td>
                    <td>
                      <button className="btn secondary" type="button" onClick={() => setEdit({ ...fill })}>修改</button>
                      <button className="btn secondary" type="button" disabled={saving} onClick={() => withdraw(fill)}>撤回</button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {plan.fills.length === 0 ? <p className="hint">还没有成交。</p> : null}
        </section>
      ) : null}

      {plan ? (
        <section className="card stack">
          <h2>这只的盈亏提示</h2>
          <p className="hint">空着就用规则页的默认幅度。填 0 表示这只不提示。相对建仓成本。</p>
          <div className="grid">
            <label>盈利达到（%）
              <input value={alertProfit} onChange={(event) => setAlertProfit(event.target.value)} placeholder={params.pnl_alert_profit ? String(params.pnl_alert_profit * 100) : "默认"} />
            </label>
            <label>亏损达到（%）
              <input value={alertLoss} onChange={(event) => setAlertLoss(event.target.value)} placeholder={params.pnl_alert_loss ? String(params.pnl_alert_loss * 100) : "默认"} />
            </label>
          </div>
          <button className="btn secondary" type="button" disabled={saving} onClick={async () => {
            setSaving(true);
            try {
              await api("/api/positions/alert", {
                method: "POST",
                body: JSON.stringify({
                  code: plan.code,
                  alert_profit: alertProfit.trim() === "" ? "" : String(Number(alertProfit) / 100),
                  alert_loss: alertLoss.trim() === "" ? "" : String(Number(alertLoss) / 100),
                  owner_id: owner,
                }),
              });
              gate.report("");
              await reload();
            } catch (error) {
              gate.report(error);
            } finally {
              setSaving(false);
            }
          }}>保存提示</button>
        </section>
      ) : null}

      {plan && view ? (
        <DividendCard gate={gate} plan={plan} owner={owner} reload={reload} />
      ) : null}
    </div>
  );
}

function round4(value: number) {
  return Math.round(value * 10000) / 10000;
}

function plainNumber(value: number) {
  const text = String(round4(value));
  return text.includes(".") ? text.replace(/0+$/, "").replace(/\.$/, "") : text;
}

function schemeText(cashPer: number, bonusPer: number) {
  const parts = ["10"];
  if (cashPer > 0) parts.push(`派${plainNumber(cashPer * 10)}`);
  if (bonusPer > 0) parts.push(`送转${plainNumber(bonusPer * 10)}`);
  return parts.join("");
}

function projectedBook(fills: Fill[], actions: CorpAction[], asOf: string) {
  let original = 0;
  let costNum = 0;
  let sold = 0;
  for (const fill of fills) {
    if (fill.trade_date > asOf) continue;
    let priceFactor = 1;
    let shareFactor = 1;
    for (const action of actions) {
      if (action.action_date <= asOf && action.action_date > fill.trade_date) {
        priceFactor *= action.price_factor;
        shareFactor *= action.share_factor;
      }
    }
    const qty = fill.shares * shareFactor;
    if (fill.side === "buy") {
      original += qty;
      costNum += fill.price * priceFactor * qty;
    } else {
      sold += qty;
    }
  }
  return {
    shares: original - sold,
    cost: original > 0 ? costNum / original : null,
  };
}

function DividendCard({ gate, plan, owner, reload }: {
  gate: Gate;
  plan: Plan;
  owner: string;
  reload: (day?: string) => Promise<void>;
}) {
  const actions = plan.actions || [];
  const [editing, setEditing] = useState<CorpAction | null>(null);
  const [day, setDay] = useState(gate.asOf);
  const [prevClose, setPrevClose] = useState("");
  const [cashTen, setCashTen] = useState("");
  const [bonusTen, setBonusTen] = useState("");
  const [saving, setSaving] = useState(false);

  function fill(action: CorpAction | null) {
    setEditing(action);
    setDay(action?.action_date || gate.asOf);
    setPrevClose(action?.prev_close != null ? String(action.prev_close) : "");
    setCashTen(action && action.cash_per_share > 0 ? plainNumber(action.cash_per_share * 10) : "");
    setBonusTen(action && action.bonus_per_share > 0 ? plainNumber(action.bonus_per_share * 10) : "");
  }

  const prev = Number(prevClose);
  const cash = cashTen.trim() === "" ? 0 : Number(cashTen);
  const bonus = bonusTen.trim() === "" ? 0 : Number(bonusTen);
  const cashPer = Number.isFinite(cash) ? round4(cash / 10) : NaN;
  const bonusPer = Number.isFinite(bonus) ? round4(bonus / 10) : NaN;
  let previewError = "";
  if (prevClose.trim() !== "" || cashTen.trim() !== "" || bonusTen.trim() !== "") {
    if (!Number.isFinite(prev) || prev <= 0) previewError = "除权前收盘要大于 0";
    else if (!Number.isFinite(cash) || !Number.isFinite(bonus) || cash < 0 || bonus < 0) previewError = "派息和送转要填数字";
    else if (cashPer <= 0 && bonusPer <= 0) previewError = "要填写每10股派息或每10股送转";
    else if (cashPer >= prev) previewError = "每股派息不能大于或等于除权前收盘";
  }
  const draft: CorpAction | null = !previewError && prev > 0 && (cashPer > 0 || bonusPer > 0) ? {
    id: -1,
    action_date: day,
    kind: cashPer > 0 ? "dividend" : "bonus",
    prev_close: prev,
    cash_per_share: cashPer,
    bonus_per_share: bonusPer,
    price_factor: (prev - cashPer) / prev / (1 + bonusPer),
    share_factor: 1 + bonusPer,
    cash_amount: 0,
    entitled_shares: 0,
    note: schemeText(cashPer, bonusPer),
  } : null;
  const kept = actions.filter((action) => action.id !== editing?.id);
  const before = draft ? projectedBook(plan.fills, kept, day) : null;
  const after = draft ? projectedBook(plan.fills, [...kept, draft], day) : null;
  const entitled = before?.shares ?? 0;
  const arrived = draft ? entitled * draft.cash_per_share : 0;
  if (draft && entitled <= 0.0001) previewError = "除权日之前没有持仓";

  async function save() {
    if (!draft || previewError) {
      gate.report(new Error(previewError || "先填除权日、除权前收盘，以及派息或送转"));
      return;
    }
    setSaving(true);
    try {
      const payload = {
        action_date: day,
        prev_close: prev,
        cash_per_ten: cash,
        bonus_per_ten: bonus,
        owner_id: owner,
      };
      const path = editing ? `/api/positions/actions/${editing.id}` : `/api/positions/${plan.id}/actions`;
      await api(path, { method: editing ? "PATCH" : "POST", body: JSON.stringify(payload) });
      gate.report("");
      fill(null);
      await reload(day);
    } catch (error) {
      gate.report(error);
    } finally {
      setSaving(false);
    }
  }

  async function withdraw(action: CorpAction) {
    if (!window.confirm(`撤回 ${action.action_date} 的${action.note || "分红送转"}？`)) return;
    setSaving(true);
    try {
      const query = owner ? `?owner_id=${encodeURIComponent(owner)}` : "";
      await api(`/api/positions/actions/${action.id}/withdraw${query}`, { method: "POST" });
      if (editing?.id === action.id) fill(null);
      gate.report("");
      await reload();
    } catch (error) {
      gate.report(error);
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="card stack">
      <h2>分红送转</h2>
      <p className="hint">按公告填写每10股派息和送转，另一个可以留空。除权日之前的成交改成前复权，除权之后的成交和现价不动。现金分红记入现金，不算出资。</p>
      <div className="grid">
        <label>除权日<input type="date" value={day} onChange={(event) => setDay(event.target.value)} /></label>
        <label>除权前收盘<input value={prevClose} inputMode="decimal" onChange={(event) => setPrevClose(event.target.value)} /></label>
        <label>每10股派息<input value={cashTen} inputMode="decimal" placeholder="元，没有就空着" onChange={(event) => setCashTen(event.target.value)} /></label>
        <label>每10股送转<input value={bonusTen} inputMode="decimal" placeholder="股，没有就空着" onChange={(event) => setBonusTen(event.target.value)} /></label>
      </div>
      {previewError ? <p className="hint">{previewError}</p> : draft && before && after ? (
        <div className="preview">
          <p className="hint">{draft.note}，除权前收盘 {px(prev)}，除权参考价 {px((prev - cashPer) / (1 + bonusPer))}。登记持股 {shares(entitled)}，这笔到账 {money(arrived)}。还不会写入账本。</p>
          <Compare title="这只股票" after="除权后" lines={[
            ["股数", shares(before.shares), shares(after.shares), deltaOf(before.shares, after.shares, "shares")],
            ["成本", px(before.cost), px(after.cost), deltaOf(before.cost, after.cost, "px")],
            ["这笔到账", money(0), money(arrived), deltaOf(0, arrived, "money")],
          ]} />
        </div>
      ) : <p className="hint">填好除权前收盘和派息或送转后，这里对比除权前后。还不会写入账本。</p>}
      <div className="row">
        <button className="btn" type="button" disabled={saving} onClick={save}>{saving ? "保存中…" : editing ? "保存修改" : "记入分红送转"}</button>
        {editing ? <button className="btn secondary" type="button" onClick={() => fill(null)}>取消</button> : null}
      </div>
      {actions.length > 0 ? (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>除权日</th><th>方案</th><th className="num">除权前收盘</th><th className="num">登记股数</th><th className="num">到账现金</th><th></th>
              </tr>
            </thead>
            <tbody>
              {actions.map((action) => (
                <tr key={action.id}>
                  <td>{action.action_date}</td>
                  <td>{action.note || schemeText(action.cash_per_share, action.bonus_per_share)}</td>
                  <td className="num">{px(action.prev_close)}</td>
                  <td className="num">{shares(action.entitled_shares)}</td>
                  <td className="num">{money(action.cash_amount)}</td>
                  <td>
                    <button className="btn secondary" type="button" onClick={() => fill(action)}>修改</button>
                    <button className="btn secondary" type="button" disabled={saving} onClick={() => withdraw(action)}>撤回</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </section>
  );
}

function useSymbol(code: string, source: string, preset: string) {
  const [name, setName] = useState(preset);
  const [state, setState] = useState<"idle" | "loading" | "ready" | "missing">(preset ? "ready" : "idle");

  useEffect(() => {
    const raw = code.trim();
    if (!raw) {
      setName("");
      setState("idle");
      return;
    }
    if (!/^\d{6}(\.(SH|SZ|BJ))?$/i.test(raw) && !/^(SH|SZ|BJ)\d{6}$/i.test(raw)) {
      setName("");
      setState("missing");
      return;
    }
    const cached = readNames()[raw.toUpperCase()];
    if (cached) {
      setName(cached);
      setState("ready");
    } else {
      setState("loading");
    }
    let stopped = false;
    const timer = window.setTimeout(() => {
      api<{ code: string; name: string }>(`/api/symbols/${encodeURIComponent(raw)}?source=${encodeURIComponent(source)}`)
        .then((item) => {
          if (stopped) return;
          writeName(item.code, item.name);
          setName(item.name);
          setState("ready");
        })
        .catch(() => {
          if (stopped || cached) return;
          setName("");
          setState("missing");
        });
    }, 300);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [code, source]);

  return { name, state };
}

function liveOf(plan: Plan, quote: number | undefined, anchorMultiple: number): Live {
  const cost = plan.view.c;
  const held = plan.view.shares;
  const price = quote ?? plan.view.last_price;
  if (held <= 0) {
    return { price, value: 0, pnl: 0, histPnl: plan.view.realized_pnl, swing: null, dayPct: null, drawdown: null };
  }
  const high = price == null ? plan.view.h : Math.max(plan.view.h ?? price, price);
  let anchor = plan.view.r ?? cost;
  if (cost != null && high != null && high >= cost * anchorMultiple) anchor = high;
  const drawdown = price != null && anchor ? price / anchor - 1 : null;
  const value = price != null ? held * price : null;
  const pnl = price != null && cost != null ? (price - cost) * held : null;
  const swing = price != null && cost ? price / cost - 1 : null;
  return { price, value, pnl, histPnl: null, swing, dayPct: null, drawdown };
}

function lotLifetime(plan: Plan, holdingPnl: number | null) {
  const realized = plan.view.realized_pnl || 0;
  if (plan.view.shares <= 0) return plan.view.realized_pnl;
  if (holdingPnl == null) return plan.view.realized_pnl;
  return realized + holdingPnl;
}

function stockHistoryPnl(code: string, plans: Plan[], quote: number | undefined, anchor: number) {
  const lots = plans.filter((item) => sameCode(item.code, code) && item.fills.length > 0);
  if (!lots.length) return null;
  let total = 0;
  let known = false;
  lots.forEach((plan) => {
    const piece = lotLifetime(plan, liveOf(plan, quote, anchor).pnl);
    if (piece == null) return;
    total += piece;
    known = true;
  });
  const dividend = (lots[0].actions || []).reduce((sum, item) => sum + (item.cash_amount || 0), 0);
  return known ? total + dividend : null;
}

function withHistory(plan: Plan, plans: Plan[], quotes: Record<string, number>, anchor: number, moves: Record<string, number | null> = {}): Live {
  const stats = liveOf(plan, quotes[plan.code], anchor);
  return { ...stats, histPnl: stockHistoryPnl(plan.code, plans, quotes[plan.code], anchor), dayPct: moves[plan.code] ?? null };
}

function bookHistoryPnl(plans: Plan[], quotes: Record<string, number>, anchor: number) {
  return sumKnown([...new Set(plans.filter((item) => item.fills.length > 0).map((item) => item.code))].map((code) => stockHistoryPnl(code, plans, quotes[code], anchor)));
}

function combinedHistoryPnl(code: string, entries: BookSnap[], quotes: Record<string, number>) {
  return sumKnown(entries.map((entry) => stockHistoryPnl(code, entry.snap.plans, quotes[code], entry.snap.rule.params.anchor_multiple)));
}

function hasTrades(plan: Plan) {
  return (plan.fills || []).length > 0;
}

function openedOn(plan: Plan) {
  return plan.opened_on || plan.fills[0]?.trade_date || "";
}

function closedOn(plan: Plan) {
  if (plan.view.shares > 0) return "";
  const sells = plan.fills.filter((item) => item.side === "sell");
  return plan.closed_on || plan.view.flat_date || sells[sells.length - 1]?.trade_date || "";
}

function historyWindow(period: HistoryPeriod, asOf: string, from: string, to: string) {
  if (period === "all") return { start: "", end: "" };
  if (period === "custom") return { start: from, end: to };
  if (period === "year") return { start: `${asOf.slice(0, 4)}-01-01`, end: asOf };
  const days = period === "30" ? 29 : 89;
  return { start: shiftDay(asOf, -days), end: asOf };
}

function inHistoryWindow(plan: Plan, period: { start: string; end: string }) {
  if (!period.start && !period.end) return true;
  const opened = openedOn(plan);
  const closed = closedOn(plan) || opened;
  if (period.start && closed && closed < period.start) return false;
  if (period.end && opened && opened > period.end) return false;
  return true;
}

function shiftDay(day: string, delta: number) {
  const [year, month, date] = day.split("-").map(Number);
  const next = new Date(year, month - 1, date + delta);
  const mm = String(next.getMonth() + 1).padStart(2, "0");
  const dd = String(next.getDate()).padStart(2, "0");
  return `${next.getFullYear()}-${mm}-${dd}`;
}

function dayMove(item: Listing) {
  if (item.change_pct != null) return item.change_pct;
  if (item.price != null && item.prev_close) return item.price / item.prev_close - 1;
  return null;
}

function latestTradingDay(closed: string[] | undefined) {
  const today = localISO();
  if (isTradingDay(today, closed)) return today;
  let cursor = today;
  for (let step = 0; step < 20; step += 1) {
    cursor = shiftDay(cursor, -1);
    if (isTradingDay(cursor, closed)) return cursor;
  }
  return today;
}

function lotLabel(plan: Plan) {
  const opened = openedOn(plan) || "未建仓";
  const closed = closedOn(plan);
  return closed ? `${plan.code} · 建仓 ${opened} · 清仓 ${closed}` : `${plan.code} · 建仓 ${opened}`;
}

function alerted(plan: Plan, stats: Live) {
  if (stats.swing == null || plan.view.shares <= 0) return false;
  if ((plan.alert_profit || 0) > 0 && stats.swing >= plan.alert_profit) return true;
  if ((plan.alert_loss || 0) > 0 && stats.swing <= -plan.alert_loss) return true;
  return false;
}

function pnlAlerts(rows: Row[]) {
  return rows.flatMap((row) => {
    if (!alerted(row.plan, row.live) || row.live.swing == null) return [];
    const swing = row.live.swing;
    if ((row.plan.alert_profit || 0) > 0 && swing >= row.plan.alert_profit) {
      return [`${lotLabel(row.plan)} 相对成本盈利 ${pct(swing)}，达到 ${pct(row.plan.alert_profit)}`];
    }
    return [`${lotLabel(row.plan)} 相对成本亏损 ${pct(swing)}，达到 ${pct(row.plan.alert_loss)}`];
  });
}

function isTradingDay(day: string, closed: string[] | undefined) {
  const [year, month, date] = day.split("-").map(Number);
  if (!year || !month || !date) return false;
  const weekday = new Date(year, month - 1, date).getDay();
  return weekday !== 0 && weekday !== 6 && !(closed || []).includes(day);
}

function codeKey(code: string) {
  let value = 0;
  for (let index = 0; index < code.length; index += 1) value = Math.imul(value, 33) + code.charCodeAt(index);
  return -Math.abs(value || 1);
}

function sumKnown(values: (number | null)[]) {
  if (values.every((value) => value == null)) return null;
  return values.reduce((sum: number, value) => sum + (value || 0), 0);
}

function weightedDrawdown(holders: Holder[]) {
  let weight = 0;
  let sum = 0;
  holders.forEach((holder) => {
    if (holder.live.drawdown == null || holder.live.value == null || holder.live.value <= 0) return;
    weight += holder.live.value;
    sum += holder.live.drawdown * holder.live.value;
  });
  return weight > 0 ? sum / weight : null;
}

function mergeBooks(entries: BookSnap[], quotes: Record<string, number>, moves: Record<string, number | null> = {}) {
  const cash = entries.reduce((sum, item) => sum + (item.snap.account.cash || 0), 0);
  const caps = [...new Set(entries.map((item) => item.snap.account.regime_cap))];
  const regimeCap = caps.length === 1 ? caps[0] : null;
  const byCode = new Map<string, Holder[]>();
  const parts: Row[] = [];
  entries.forEach((entry) => {
    entry.snap.plans.forEach((plan) => {
      if (!hasTrades(plan) || plan.view.shares <= 0) return;
      const stats = withHistory(plan, entry.snap.plans, quotes, entry.snap.rule.params.anchor_multiple, moves);
      parts.push({ plan, live: stats });
      const holder: Holder = { username: entry.person.username, ownerId: entry.person.id, planId: plan.id, factor: entry.snap.account.nav_factor > 0 ? entry.snap.account.nav_factor : 1, plan, live: stats };
      byCode.set(plan.code, [...(byCode.get(plan.code) || []), holder]);
    });
  });
  const rows = [...byCode.entries()].map(([code, holders]) => {
    const lead = holders.reduce((best, holder) => holder.plan.view.shares > best.plan.view.shares ? holder : best);
    const known = holders.filter((holder) => holder.plan.view.c != null);
    const costShares = known.reduce((sum, holder) => sum + holder.plan.view.shares, 0);
    const costAmt = known.reduce((sum, holder) => sum + (holder.plan.view.c || 0) * holder.plan.view.shares, 0);
    const sharesHeld = holders.reduce((sum, holder) => sum + holder.plan.view.shares, 0);
    const cost = costShares > 0 ? costAmt / costShares : null;
    const price = quotes[code] ?? holders.find((holder) => holder.live.price != null)?.live.price ?? null;
    const pnl = sumKnown(holders.map((holder) => holder.live.pnl));
    return {
      holders,
      plan: {
        ...lead.plan,
        id: codeKey(code),
        name: holders.find((holder) => holder.plan.name)?.plan.name || lead.plan.name,
        high_vol: holders.some((holder) => holder.plan.high_vol),
        fills: [],
        view: { ...lead.plan.view, shares: sharesHeld, c: cost, original_shares: sharesHeld },
      },
      live: {
        price,
        value: sumKnown(holders.map((holder) => holder.live.value)),
        pnl,
        histPnl: sumKnown(holders.map((holder) => holder.live.histPnl)),
        swing: pnl == null ? null : rate(pnl, costAmt),
        dayPct: moves[code] ?? holders.find((holder) => holder.live.dayPct != null)?.live.dayPct ?? null,
        drawdown: weightedDrawdown(holders),
      },
    };
  });
  const principal = entries.reduce((sum, item) => sum + (item.snap.account.principal || 0), 0);
  const units = entries.reduce((sum, item) => sum + (item.snap.account.units || item.snap.account.principal || 0), 0);
  return { rows, parts, cash, principal, units, regimeCap };
}

function Holders({ row, onOpen }: { row: Row; onOpen: (ownerId: string, planId: number) => void }) {
  const holders = [...(row.holders || [])].sort((a, b) => (b.live.value || 0) - (a.live.value || 0));
  return (
    <section className="card">
      <div className="top">
        <h2>{row.plan.name || row.plan.code}</h2>
      </div>
      <p className="hint">{row.plan.code} 在各人账上的持仓。打开某人的账本，才能改他的成交。</p>
      <div className="table-wrap">
        <table className="board">
          <thead>
            <tr>
              <th>账本</th>
              <th className="num">股数</th>
              <th className="num">成本</th>
              <th className="num">现价</th>
              <th className="num">最近交易日涨幅</th>
              <th className="num">涨跌幅</th>
              <th className="num">持仓盈亏</th>
              <th className="num">历史盈亏</th>
              <th className="num">市值</th>
              <th className="num">修正后市值</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {holders.map((holder) => (
              <tr key={holder.ownerId}>
                <td>{holder.username}<div className="hint">{holder.plan.asset_label}</div></td>
                <td className="num">{shares(holder.plan.view.shares)}</td>
                <td className="num">{px(holder.plan.view.c)}</td>
                <td className="num">{px(holder.live.price)}</td>
                <td className={`num ${tone(holder.live.dayPct)}`}>{pct(holder.live.dayPct)}</td>
                <td className={`num ${tone(holder.live.swing)}`}>{pct(holder.live.swing)}</td>
                <td className={`num ${tone(holder.live.pnl)}`}>{money(holder.live.pnl)}</td>
                <td className={`num ${tone(holder.live.histPnl)}`}>{money(holder.live.histPnl)}</td>
                <td className="num">{money(holder.live.value)}</td>
                <td className="num">{money(scaled(holder.live.value, holder.factor))}</td>
                <td><button className="btn secondary" type="button" onClick={() => onOpen(holder.ownerId, holder.planId)}>打开</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function RefreshControl({ refreshMs, onRefresh }: { refreshMs: number; onRefresh: (next: number) => void }) {
  return (
    <label className="refresh">现价更新
      <select value={String(refreshMs)} onChange={(event) => onRefresh(Number(event.target.value))}>
        <option value="3000">每 3 秒</option>
        <option value="5000">每 5 秒</option>
        <option value="15000">每 15 秒</option>
        <option value="30000">每 30 秒</option>
        <option value="60000">每 60 秒</option>
        <option value="0">关闭</option>
      </select>
    </label>
  );
}

function refreshText(refreshMs: number, source: string, refreshedAt: string) {
  const clock = refreshedAt ? `上次 ${refreshedAt}。` : "";
  if (!refreshMs) return `自动更新已关闭。${clock}`;
  return `现价每 ${refreshMs / 1000} 秒向${source || "当前行情源"}更新。${clock}`;
}

function tone(value: number | null | undefined) {
  if (value == null || value === 0) return "";
  return value > 0 ? "rise" : "fall";
}

function storedRefresh() {
  const raw = localStorage.getItem("td-refresh-ms");
  const value = raw == null ? 3000 : Number(raw);
  return (REFRESH as readonly number[]).includes(value) ? value : 3000;
}

function storedShowHistory() {
  return localStorage.getItem(HISTORY_SHOW) !== "0";
}

function storedHistoryPeriod(): HistoryPeriod {
  const raw = localStorage.getItem(HISTORY_PERIOD) || "all";
  return (PERIODS as readonly string[]).includes(raw) ? raw as HistoryPeriod : "all";
}

function readNames(): Record<string, string> {
  try {
    return JSON.parse(localStorage.getItem(NAME_CACHE) || "{}");
  } catch {
    return {};
  }
}

function writeName(code: string, name: string) {
  const all = readNames();
  all[code] = name;
  localStorage.setItem(NAME_CACHE, JSON.stringify(all));
}
